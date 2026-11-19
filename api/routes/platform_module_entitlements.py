"""Current-organization entitlement inspection; no access issuance or quota debit."""
import base64
import json
import re
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr,
    model_validator,
)

from api.auth import get_current_actor, require_authenticated_user_rate_limit
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.settings import ApiConfigurationError, ApiSubscriptionSettings
from services.platform_entitlement_expiry import assess_entitlement_expiry
from services.api_identity import ApiIdentityAccessError
from services.construction.construction_subscription_read_policy import (
    SUBSCRIPTION_READ_PERMISSION,
    build_construction_module_entitlement_reader,
)
from services.platform_module_entitlements import (
    MAX_VERSION,
    EntitlementReadDenied,
    EntitlementReadOperationError,
    EntitlementReadValidationError,
    PlatformModuleEntitlementPage,
    PlatformModuleEntitlementState,
    PlatformInitialFreeUsageRead,
    PlatformInitialFreeUsageCounter,
)

# CON_B009_ENTITLEMENT_USAGE_HTTP_IMPORTS_V1
from services.platform_entitlement_limits import (
    EntitlementLimitsAssessment, assess_entitlement_limits,
)
from services.platform_entitlement_usage import (
    EntitlementUsageNotFound, PlatformEntitlementUsageRead, PlatformEffectiveUsageRead,
)

MAX_CURSOR_LENGTH = 512
CURSOR_KIND = "platform.module_entitlements.list"
ModuleCode = Annotated[str, Path(
    min_length=1, max_length=64, pattern=r"^[A-Z][A-Z0-9_]{0,63}$",
)]


def _json(value):
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("ascii")


def _base64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _position(identifier, *, actor, module_code):
    if (
        any(not isinstance(value, UUID) for value in (
            identifier, actor.user_id, actor.tenant_id,
        ))
        or type(module_code) is not str
        or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", module_code) is None
    ):
        raise ValueError("Canonical cursor context required.")
    return {
        "v": 1, "kind": CURSOR_KIND, "id": str(identifier),
        "tenant_id": str(actor.tenant_id), "user_id": str(actor.user_id),
        "module_code": module_code,
    }


def encode_cursor(identifier, *, actor, module_code):
    if identifier is None:
        return None
    try:
        value = _base64(_json(_position(
            identifier, actor=actor, module_code=module_code,
        )))
        if len(value) > MAX_CURSOR_LENGTH:
            raise ValueError("Cursor too long.")
        return value
    except Exception:
        raise EntitlementReadOperationError("Entitlement continuation is invalid.") from None


def decode_cursor(value, *, actor, module_code):
    if value is None:
        return None
    try:
        if (
            type(value) is not str
            or not 1 <= len(value) <= MAX_CURSOR_LENGTH
            or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None
        ):
            raise ValueError("Invalid cursor encoding.")
        raw = base64.b64decode(
            (value + "=" * (-len(value) % 4)).encode("ascii"),
            altchars=b"-_", validate=True,
        )
        if _base64(raw) != value:
            raise ValueError("Noncanonical cursor.")
        record = json.loads(raw.decode("ascii"))
        if (
            not isinstance(record, dict)
            or set(record) != {"v", "kind", "id", "tenant_id", "user_id", "module_code"}
            or type(record["v"]) is not int or record["v"] != 1
            or type(record["id"]) is not str
        ):
            raise ValueError("Invalid cursor record.")
        identifier = UUID(record["id"])
        if (
            record != _position(identifier, actor=actor, module_code=module_code)
            or _json(record) != raw
        ):
            raise ValueError("Cursor context differs.")
        return identifier
    except Exception:
        raise EntitlementReadValidationError("Entitlement cursor is invalid.") from None


class PlatformModuleEntitlementData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    tenant_id: UUID
    module_id: UUID
    module_code: StrictStr = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    plan_id: UUID | None
    status: Literal[
        "FREE", "ACTIVE", "GRACE_PERIOD", "EXPIRED", "SUSPENDED", "CANCELLED",
    ]
    source_type: Literal[
        "FREE", "MANUAL_FREE", "BARTER", "PARTNER", "PROMO",
        "PAID_OFFLINE", "PAID_AUTOMATIC", "INTERNAL",
    ]
    valid_from: AwareDatetime
    valid_until: AwareDatetime | None
    quota_override: StrictInt | None = Field(
        ge=0, le=MAX_VERSION,
        description="Stored override. Null alone does not mean unlimited access.",
    )
    post_expiry_policy: Literal[
        "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
    ]
    row_version: StrictInt = Field(ge=1, le=MAX_VERSION)
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def consistent_period(self):
        if (
            self.valid_until is not None and self.valid_until <= self.valid_from
            or self.updated_at < self.created_at
        ):
            raise ValueError("Entitlement period is invalid.")
        return self


class PlatformEntitlementModuleContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    module_id: UUID
    module_code: StrictStr = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    module_enabled: StrictBool = Field(
        description="Current Suite/Core flag; not an entitlement or quota decision.",
    )
    observed_at: AwareDatetime


class PlatformEntitlementPagination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: StrictStr | None = Field(max_length=MAX_CURSOR_LENGTH)



# CON_B005_INITIAL_FREE_USAGE_HTTP_V1
class PlatformInitialFreeUsageData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entitlement_id: UUID
    row_version: StrictInt = Field(ge=1, le=MAX_VERSION)
    used: StrictInt = Field(ge=0, le=10)
    limit: Literal[10]
    remaining: StrictInt = Field(ge=0, le=10)
    # CON_B006_FREE_QUOTA_EXHAUSTION_V1
    exhausted: StrictBool = Field(
        description=(
            "The initial FREE pool has no remaining units. "
            "This does not determine other entitlements or domain permissions."
        ),
    )

    @model_validator(mode="after")
    def consistent_counter(self):
        if (
            self.remaining != self.limit - self.used
            or self.exhausted is not (self.remaining == 0)
        ):
            raise ValueError("Initial free-usage arithmetic differs.")
        return self


class PlatformEffectiveUsageData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: AwareDatetime
    state: Literal["FREE", "ACTIVE", "GRACE_PERIOD", "BLOCKED"]
    reason: StrictStr
    entitlement_id: UUID | None
    plan_id: UUID | None
    valid_until: AwareDatetime | None
    quota_mode: Literal["LIMITED", "UNLIMITED"] | None
    used: StrictInt | None = Field(ge=0)
    limit: StrictInt | None = Field(ge=0, le=MAX_VERSION)
    remaining: StrictInt | None = Field(ge=0, le=MAX_VERSION)


class PlatformEntitlementReadMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module: PlatformEntitlementModuleContext
    pagination: PlatformEntitlementPagination
    effective_usage: PlatformEffectiveUsageData = Field(
        description="Subscription quota for a new billable unit at the observation time.",
    )
    initial_free_usage: PlatformInitialFreeUsageData | None = Field(
        description=(
            'Organization-wide initial FREE-pool usage from module_usage. '
            'Null means no initial FREE pool. This counter is not an '
            'effective entitlement or permission to spend.'
        ),
    )


class PlatformEntitlementReadEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[PlatformModuleEntitlementData]
    meta: PlatformEntitlementReadMeta
    request_id: StrictStr = Field(min_length=1)


async def get_module_entitlement_reader(session=Depends(get_api_session)):
    try:
        reader = build_construction_module_entitlement_reader(session)
        if not session.in_transaction():
            await session.begin()
        return reader
    except ValueError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable",
            message="Module entitlement read is unavailable.",
        ) from None


def _public_page(value, *, actor, module_code, limit, after):
    if (
        not isinstance(value, PlatformModuleEntitlementPage)
        or (value.user_id, value.tenant_id, value.module_code)
            != (actor.user_id, actor.tenant_id, module_code)
        or not isinstance(value.module_id, UUID)
        or type(value.suite_enabled) is not bool
        or type(value.core_enabled) is not bool
        or not isinstance(value.items, tuple) or len(value.items) > limit
    ):
        raise EntitlementReadOperationError("Entitlement response context differs.")

    module = PlatformEntitlementModuleContext(
        tenant_id=value.tenant_id, module_id=value.module_id,
        module_code=value.module_code, module_enabled=value.module_enabled,
        observed_at=value.observed_at,
    )
    data = []
    previous = after
    fields = PlatformModuleEntitlementData.model_fields
    for state in value.items:
        if (
            not isinstance(state, PlatformModuleEntitlementState)
            or not isinstance(state.id, UUID)
            or (state.tenant_id, state.module_id, state.module_code)
                != (actor.tenant_id, value.module_id, module_code)
            or previous is not None and state.id <= previous
        ):
            raise EntitlementReadOperationError("Entitlement item context differs.")
        record = asdict(state)
        item = PlatformModuleEntitlementData.model_validate({
            name: record[name] for name in fields
        })
        # Retain Python types until FastAPI performs final response validation.
        data.append(item.model_dump(mode="python"))
        previous = state.id

    if value.next_after_id is not None and (
        not data or len(data) != limit
        or value.next_after_id != value.items[-1].id
    ):
        raise EntitlementReadOperationError("Entitlement continuation differs.")

    return data, {
        "module": module.model_dump(mode="python"),
        "pagination": {
            "next_cursor": encode_cursor(
                value.next_after_id, actor=actor, module_code=module_code,
            ),
        },
    }



def _public_initial_free_usage(value, *, actor, module_code, module_id):
    if (
        not isinstance(value, PlatformInitialFreeUsageRead)
        or (value.tenant_id, value.user_id, value.module_code, value.module_id)
            != (actor.tenant_id, actor.user_id, module_code, module_id)
        or not isinstance(value.module_id, UUID)
    ):
        raise EntitlementReadOperationError("Initial free-usage context differs.")
    counter = value.counter
    if counter is None:
        return None
    if (
        not isinstance(counter, PlatformInitialFreeUsageCounter)
        or not isinstance(counter.entitlement_id, UUID)
    ):
        raise EntitlementReadOperationError("Initial free-usage response differs.")
    return PlatformInitialFreeUsageData.model_validate(
        {**asdict(counter), "exhausted": counter.remaining == 0},
    ).model_dump(mode="python")


def _error(error):
    if isinstance(error, (EntitlementReadDenied, ApiIdentityAccessError)):
        return ApiHttpError(
            status_code=403, code="forbidden",
            message="Module entitlement read is not permitted.",
        )
    if isinstance(error, EntitlementUsageNotFound):
        return ApiHttpError(
            status_code=404, code="not_found",
            message="Entitlement is unavailable.",
        )
    if isinstance(error, EntitlementReadValidationError):
        return ApiHttpError(
            status_code=422, code="validation_error",
            message="Module entitlement request is invalid.",
        )
    return ApiHttpError(
        status_code=500, code="internal_error",
        message="Module entitlement read failed.",
    )


# CON_B010_EXPIRY_HTTP_CONFIG_V1
def get_subscription_settings():
    try:
        return ApiSubscriptionSettings.from_env()
    except ApiConfigurationError:
        raise ApiHttpError(
            status_code=503,
            code="service_unavailable",
            message="Subscription expiry configuration is unavailable.",
            headers={"Cache-Control": "private, no-store", "Pragma": "no-cache"},
        ) from None


router = APIRouter(
    prefix="/platform/entitlements",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_authenticated_user_rate_limit()),
    ],
    responses={
        401: {"description": "Platform Bearer authentication required."},
        403: {"description": "Current membership and tenant subscription-read authority required."},
        422: {"description": "Invalid module, limit, cursor or query selectors."},
        429: {"description": "RATE_LIMIT_EXCEEDED"},
        500: {"description": "Sanitized entitlement read failure."},
        503: {"description": "Module entitlement read unavailable."},
    },
)


@router.get(
    "/{module_code}",
    response_model=PlatformEntitlementReadEnvelope,
    openapi_extra={
        "x-required-platform-permission": SUBSCRIPTION_READ_PERMISSION,
        "x-idempotency-key-required": False,
    },
    description=(
        "Stored entitlements of the authenticated current organization, ordered "
        "by id ascending. An empty list creates no free allocation. "
        "Module enabled is the Suite/Core flag, not a subscription decision. "
        "Null quota_override alone does not mean unlimited access. "
        "Initial FREE usage is an organization-wide ledger aggregate, "
        "independent of entitlement pagination; absent pool returns null. "
        "No activation, quota debit or lifecycle mutation is performed."
    ),
)
async def read_module_entitlements(
    request: Request, response: Response,
    module_code: ModuleCode,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=MAX_CURSOR_LENGTH),
    actor=Depends(get_current_actor),
    reader=Depends(get_module_entitlement_reader),
    settings=Depends(get_subscription_settings),
):
    try:
        if (
            set(request.query_params) - {"limit", "cursor"}
            or any(len(request.query_params.getlist(name)) != 1
                   for name in request.query_params)
        ):
            raise EntitlementReadValidationError("Unsupported entitlement selectors.")
        after = decode_cursor(cursor, actor=actor, module_code=module_code)
        result = await reader.read_for_actor(
            actor=actor, module_code=module_code, after_id=after, limit=limit,
        )
        data, meta = _public_page(
            result, actor=actor, module_code=module_code, limit=limit, after=after,
        )
        usage = await reader.read_effective_usage_for_actor(
            actor=actor, page=result, grace_period_seconds=settings.grace_period_seconds,
        )
        if not isinstance(usage, PlatformEffectiveUsageRead) or usage.as_of != result.observed_at:
            raise EntitlementReadOperationError("Effective usage response context differs.")
        meta["initial_free_usage"] = _public_initial_free_usage(
            usage.initial_free_usage, actor=actor, module_code=module_code,
            module_id=result.module_id,
        )
        meta["effective_usage"] = PlatformEffectiveUsageData(
            as_of=usage.as_of, state=usage.state, reason=usage.reason,
            entitlement_id=usage.entitlement_id, plan_id=usage.plan_id,
            valid_until=usage.valid_until, quota_mode=usage.quota_mode,
            used=usage.used, limit=usage.limit, remaining=usage.remaining,
        ).model_dump(mode="python")
    except Exception as error:
        raise _error(error) from None
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(
        data=data, meta=meta, request_id=request.state.request_id,
    )


def install_module_entitlement_openapi_precision(application):
    if getattr(application.state, "_module_entitlement_precision_installed", False):
        return
    original = application.openapi

    def precise_openapi():
        schema = original()
        properties = schema.get("components", {}).get("schemas", {}).get(
            "PlatformModuleEntitlementData", {},
        ).get("properties", {})
        for name in (
            "PlatformModuleEntitlementData", "PlatformInitialFreeUsageData",
        ):
            version = schema.get("components", {}).get("schemas", {}).get(
                name, {},
            ).get("properties", {}).get("row_version")
            if isinstance(version, dict):
                version["minimum"], version["maximum"] = 1, MAX_VERSION
        # CON_B017_LIFECYCLE_HTTP_V1
        for model_name in ("EntitlementLifecycleBody", "EntitlementPeriodBody"):
            version = schema.get("components", {}).get("schemas", {}).get(
                model_name, {},
            ).get("properties", {}).get("expected_row_version")
            if isinstance(version, dict):
                version["minimum"], version["maximum"] = 1, MAX_VERSION
        # CON_B007_MANUAL_ACCESS_HTTP_V1
        for model_name, field_name in (
            ("PlatformModuleEntitlementData", "quota_override"),
            ("ManualModuleAccessBody", "quota_limit"),
            ("PlatformEntitlementUsageLimitsData", "quota_limit"),
            ("PlatformEntitlementUsageLimitsData", "remaining"),
            ("PlatformEffectiveUsageData", "limit"),
            ("PlatformEffectiveUsageData", "remaining"),
        ):
            quota = schema.get("components", {}).get("schemas", {}).get(
                model_name, {},
            ).get("properties", {}).get(field_name, {})
            for branch in quota.get("anyOf", [quota]):
                if branch.get("type") == "integer":
                    branch["minimum"], branch["maximum"] = 0, MAX_VERSION
        return schema

    application.openapi = precise_openapi
    application.state._module_entitlement_precision_installed = True


# CON_B009_ENTITLEMENT_USAGE_HTTP_V1
class PlatformEntitlementUsageLimitsData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: AwareDatetime
    period_started: StrictBool
    period_ended: StrictBool
    within_period: StrictBool
    quota_mode: Literal["LIMITED", "UNLIMITED"]
    quota_limit: StrictInt | None = Field(ge=0, le=MAX_VERSION)
    used_quantity: StrictInt = Field(ge=0)
    remaining: StrictInt | None = Field(ge=0, le=MAX_VERSION)
    quota_exhausted: StrictBool


class PlatformEntitlementExpiryData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: AwareDatetime
    valid_until: AwareDatetime | None
    grace_period_seconds: StrictInt = Field(ge=0)
    grace_until: AwareDatetime | None
    period_started: StrictBool
    period_ended: StrictBool
    within_grace: StrictBool
    post_expiry_applies: StrictBool
    post_expiry_policy: Literal[
        "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
    ]
    post_expiry_action: Literal[
        "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
    ] | None


class PlatformEntitlementUsageMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limits: PlatformEntitlementUsageLimitsData
    expiry: PlatformEntitlementExpiryData


class PlatformEntitlementUsageEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: PlatformModuleEntitlementData
    meta: PlatformEntitlementUsageMeta
    request_id: StrictStr = Field(min_length=1)

    @model_validator(mode="after")
    def consistent_limits(self):
        limits = self.meta.limits
        expected = assess_entitlement_limits(
            valid_from=self.data.valid_from,
            valid_until=self.data.valid_until,
            as_of=limits.as_of,
            quota_mode=limits.quota_mode,
            quota_limit=limits.quota_limit,
            used_quantity=limits.used_quantity,
        )
        if limits.model_dump(mode="python") != asdict(expected):
            raise ValueError("Entitlement usage arithmetic or period differs.")
        if self.data.quota_override is not None and (
            limits.quota_mode != "LIMITED"
            or limits.quota_limit != self.data.quota_override
        ):
            raise ValueError("Stored quota override differs.")
        expiry = self.meta.expiry
        expected_expiry = assess_entitlement_expiry(
            valid_from=self.data.valid_from,
            valid_until=self.data.valid_until,
            as_of=limits.as_of,
            post_expiry_policy=self.data.post_expiry_policy,
            grace_period_seconds=expiry.grace_period_seconds,
        )
        if expiry.model_dump(mode="python") != asdict(expected_expiry):
            raise ValueError("Entitlement expiry projection differs.")
        return self


def _public_entitlement_usage(
    value, *, actor, module_code, entitlement_id, grace_period_seconds,
):
    if (
        not isinstance(value, PlatformEntitlementUsageRead)
        or (value.tenant_id, value.user_id, value.module_code) != (
            actor.tenant_id, actor.user_id, module_code,
        )
        or not isinstance(value.module_id, UUID)
        or not isinstance(value.entitlement, PlatformModuleEntitlementState)
        or not isinstance(value.limits, EntitlementLimitsAssessment)
        or (
            value.entitlement.id,
            value.entitlement.tenant_id,
            value.entitlement.module_id,
            value.entitlement.module_code,
        ) != (
            entitlement_id, actor.tenant_id, value.module_id, module_code,
        )
    ):
        raise EntitlementReadOperationError("Entitlement usage response context differs.")
    fields = asdict(value.entitlement)
    data = PlatformModuleEntitlementData.model_validate({
        name: fields[name] for name in PlatformModuleEntitlementData.model_fields
    }).model_dump(mode="python")
    limits = PlatformEntitlementUsageLimitsData.model_validate(
        asdict(value.limits),
    ).model_dump(mode="python")
    expiry = PlatformEntitlementExpiryData.model_validate(asdict(
        value.assess_expiry(grace_period_seconds=grace_period_seconds),
    )).model_dump(mode="python")
    return data, {"limits": limits, "expiry": expiry}


@router.get(
    "/{module_code}/{entitlement_id}",
    response_model=PlatformEntitlementUsageEnvelope,
    openapi_extra={
        "x-required-platform-permission": SUBSCRIPTION_READ_PERMISSION,
        "x-idempotency-key-required": False,
    },
    description=(
        "Inspect one entitlement of the authenticated current organization "
        "and its organization-wide module_usage aggregate. "
        "The UUID selects a record, not an authorization context. "
        "Period/quota assessment is not effective-access selection or billing admission. "
        "Stored lifecycle status is returned separately. "
        "No access, usage, audit or idempotency record is created."
    ),
    responses={
        404: {"description": "not_found: missing and foreign entitlements are indistinguishable."},
    },
)
async def read_module_entitlement_usage(
    module_code: ModuleCode, entitlement_id: UUID,
    request: Request, response: Response,
    actor=Depends(get_current_actor),
    reader=Depends(get_module_entitlement_reader),
    settings=Depends(get_subscription_settings),
):
    try:
        if request.query_params:
            raise EntitlementReadValidationError("Entitlement usage accepts no query selectors.")
        result = await reader.read_usage_for_actor(
            actor=actor, module_code=module_code, entitlement_id=entitlement_id,
        )
        data, meta = _public_entitlement_usage(
            result, actor=actor, module_code=module_code, entitlement_id=entitlement_id,
            grace_period_seconds=settings.grace_period_seconds,
        )
        payload = success_envelope(
            data=data, meta=meta, request_id=request.state.request_id,
        )
        validated = PlatformEntitlementUsageEnvelope.model_validate(payload)
    except Exception as error:
        mapped = _error(error)
        mapped.headers.update({
            "Cache-Control": "private, no-store", "Pragma": "no-cache",
        })
        raise mapped from None
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return validated.model_dump(mode="python")
