"""Authorized Platform subscription-plan reads; no purchase or quota mutation."""
import base64
import json
import re
from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr,
    field_validator, model_validator,
)

from api.auth import get_current_actor, require_authenticated_user_rate_limit
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from services.api_identity import ApiIdentityAccessError
from services.construction.construction_subscription_read_policy import (
    SUBSCRIPTION_READ_PERMISSION,
    build_construction_subscription_plan_catalog,
)
from services.platform_subscription_plans import (
    MAX_VERSION,
    PlanCatalogDenied,
    PlanCatalogNotFound,
    PlanCatalogOperationError,
    PlanCatalogValidationError,
    SubscriptionPlanPage,
    SubscriptionPlanView,
)

MAX_CURSOR_LENGTH = 512
CURSOR_KIND = "platform.subscription_plans.list"
CURSOR_FIELDS = {"v", "kind", "tenant_id", "user_id", "module_code", "id"}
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


def _uuid(value):
    if type(value) is not str:
        raise ValueError("Canonical UUID required.")
    result = UUID(value)
    if str(result) != value:
        raise ValueError("Canonical UUID required.")
    return result


def _cursor_record(identifier, *, actor, module_code):
    if (
        not isinstance(actor.user_id, UUID)
        or not isinstance(actor.tenant_id, UUID)
        or not isinstance(identifier, UUID)
        or type(module_code) is not str
        or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", module_code) is None
    ):
        raise ValueError("Canonical cursor context required.")
    return {
        "v": 1, "kind": CURSOR_KIND,
        "tenant_id": str(actor.tenant_id), "user_id": str(actor.user_id),
        "module_code": module_code, "id": str(identifier),
    }


def encode_cursor(identifier, *, actor, module_code):
    if identifier is None:
        return None
    try:
        value = _base64(_json(_cursor_record(
            identifier, actor=actor, module_code=module_code,
        )))
        if len(value) > MAX_CURSOR_LENGTH:
            raise ValueError("Cursor too long.")
        return value
    except Exception:
        raise PlanCatalogOperationError("Plan continuation is invalid.") from None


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
            not isinstance(record, dict) or set(record) != CURSOR_FIELDS
            or type(record["v"]) is not int or record["v"] != 1
        ):
            raise ValueError("Invalid cursor record.")
        identifier = _uuid(record["id"])
        if record != _cursor_record(identifier, actor=actor, module_code=module_code):
            raise ValueError("Cursor context differs.")
        if _json(record) != raw:
            raise ValueError("Noncanonical cursor record.")
        return identifier
    except Exception:
        raise PlanCatalogValidationError("Plan cursor is invalid.") from None


class SubscriptionPlanData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    module_code: StrictStr = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    code: StrictStr = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    name: StrictStr = Field(min_length=1, max_length=255)
    description: StrictStr | None = Field(max_length=4000)
    price: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    billing_period: Literal["month", "quarter", "year", "one_time"]
    quota_mode: Literal["LIMITED", "UNLIMITED"]
    quota_limit: StrictInt | None = Field(ge=0, le=MAX_VERSION)
    row_version: StrictInt = Field(ge=1, le=MAX_VERSION)
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @field_validator("price", mode="before")
    @classmethod
    def exact_price(cls, value):
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError("Exact finite Decimal required.")
        return value

    @model_validator(mode="after")
    def consistent_state(self):
        if (
            not self.name.strip()
            or self.updated_at < self.created_at
            or self.quota_mode == "LIMITED" and self.quota_limit is None
            or self.quota_mode == "UNLIMITED" and self.quota_limit is not None
        ):
            raise ValueError("Plan response is inconsistent.")
        return self


class SubscriptionPlanPagination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: StrictStr | None = Field(max_length=MAX_CURSOR_LENGTH)


class SubscriptionPlanListMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pagination: SubscriptionPlanPagination


class SubscriptionPlanListEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[SubscriptionPlanData]
    meta: SubscriptionPlanListMeta
    request_id: StrictStr = Field(min_length=1)


class SubscriptionPlanEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: SubscriptionPlanData
    meta: dict
    request_id: StrictStr = Field(min_length=1)


async def get_subscription_plan_catalog(
    session=Depends(get_api_session),
):
    try:
        service = build_construction_subscription_plan_catalog(session)
        if not session.in_transaction():
            await session.begin()
        return service
    except ValueError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable",
            message="Subscription catalog is unavailable.",
        ) from None


def _query(request, allowed):
    if (
        set(request.query_params) - allowed
        or any(
            len(request.query_params.getlist(name)) != 1
            for name in request.query_params
        )
    ):
        raise PlanCatalogValidationError("Unsupported plan selectors.")


def _item(value, *, module_code, identifier=None):
    if (
        not isinstance(value, SubscriptionPlanView)
        or not isinstance(value.id, UUID)
        or value.module_code != module_code
        or identifier is not None and value.id != identifier
    ):
        raise PlanCatalogOperationError("Plan response context differs.")
    return SubscriptionPlanData.model_validate(asdict(value)).model_dump(mode="python")


def _page(value, *, actor, module_code, limit, after):
    if (
        not isinstance(value, SubscriptionPlanPage)
        or (value.user_id, value.tenant_id, value.module_code)
            != (actor.user_id, actor.tenant_id, module_code)
        or not isinstance(value.items, tuple) or len(value.items) > limit
    ):
        raise PlanCatalogOperationError("Plan page context differs.")
    data = []
    previous = after
    codes = set()
    for item in value.items:
        row = _item(item, module_code=module_code)
        if (
            previous is not None and item.id <= previous
            or item.code in codes
        ):
            raise PlanCatalogOperationError("Plan page order differs.")
        previous = item.id
        codes.add(item.code)
        data.append(row)
    if value.next_after_id is not None and (
        not data or len(data) != limit
        or value.next_after_id != value.items[-1].id
    ):
        raise PlanCatalogOperationError("Plan continuation differs.")
    cursor = encode_cursor(
        value.next_after_id, actor=actor, module_code=module_code,
    )
    return data, {"pagination": {"next_cursor": cursor}}


def _error(error):
    if isinstance(error, (PlanCatalogDenied, ApiIdentityAccessError)):
        return ApiHttpError(
            status_code=403, code="forbidden",
            message="Subscription catalog access is not permitted.",
        )
    if isinstance(error, PlanCatalogNotFound):
        return ApiHttpError(
            status_code=404, code="not_found",
            message="Subscription plan was not found.",
        )
    if isinstance(error, PlanCatalogValidationError):
        return ApiHttpError(
            status_code=422, code="validation_error",
            message="Subscription catalog request is invalid.",
        )
    return ApiHttpError(
        status_code=500, code="internal_error",
        message="Subscription catalog read failed.",
    )


def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


router = APIRouter(
    prefix="/platform/modules",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_authenticated_user_rate_limit()),
    ],
    responses={
        401: {"description": "Platform Bearer authentication required."},
        403: {"description": "Current membership and tenant subscription-read authority required."},
        404: {"description": "Active plan unavailable for the requested module."},
        422: {"description": "Invalid module, UUID, cursor, limit or query selectors."},
        429: {"description": "RATE_LIMIT_EXCEEDED"},
        500: {"description": "Sanitized catalog read failure."},
        503: {"description": "Subscription catalog unavailable."},
    },
)
READ_CONTRACT = {
    "x-required-platform-permission": SUBSCRIPTION_READ_PERMISSION,
    "x-idempotency-key-required": False,
}


@router.get(
    "/{module_code}/plans",
    response_model=SubscriptionPlanListEnvelope,
    openapi_extra=READ_CONTRACT,
    description=(
        "Active plans ordered by id ascending. Cursor is a page position; "
        "fresh server authorization is required for every request. "
        "Prices are exact decimal strings. This read does not acquire a subscription."
    ),
)
async def list_subscription_plans(
    request: Request, response: Response,
    module_code: ModuleCode,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=MAX_CURSOR_LENGTH),
    actor=Depends(get_current_actor),
    service=Depends(get_subscription_plan_catalog),
):
    try:
        _query(request, {"limit", "cursor"})
        after = decode_cursor(cursor, actor=actor, module_code=module_code)
        result = await service.list_for_actor(
            actor=actor, module_code=module_code, limit=limit, after_id=after,
        )
        data, meta = _page(
            result, actor=actor, module_code=module_code, limit=limit, after=after,
        )
    except Exception as error:
        raise _error(error) from None
    _private(response)
    return success_envelope(
        data=data, meta=meta, request_id=request.state.request_id,
    )


@router.get(
    "/{module_code}/plans/{plan_id}",
    response_model=SubscriptionPlanEnvelope,
    openapi_extra=READ_CONTRACT,
)
async def read_subscription_plan(
    request: Request, response: Response,
    module_code: ModuleCode, plan_id: UUID,
    actor=Depends(get_current_actor),
    service=Depends(get_subscription_plan_catalog),
):
    try:
        _query(request, set())
        result = await service.get_for_actor(
            actor=actor, module_code=module_code, plan_id=plan_id,
        )
        data = _item(result, module_code=module_code, identifier=plan_id)
    except Exception as error:
        raise _error(error) from None
    _private(response)
    return success_envelope(data=data, request_id=request.state.request_id)


def install_subscription_plan_openapi_precision(application):
    """Preserve exact BIGINT bounds through FastAPI schema conversion."""
    if getattr(application.state, "_subscription_plan_precision_installed", False):
        return
    original = application.openapi

    def precise_openapi():
        schema = original()
        properties = schema.get("components", {}).get("schemas", {}).get(
            "SubscriptionPlanData", {},
        ).get("properties", {})
        version = properties.get("row_version")
        if isinstance(version, dict):
            version["minimum"], version["maximum"] = 1, MAX_VERSION
        quota = properties.get("quota_limit", {})
        for branch in quota.get("anyOf", [quota]):
            if branch.get("type") == "integer":
                branch["minimum"], branch["maximum"] = 0, MAX_VERSION
        return schema

    application.openapi = precise_openapi
    application.state._subscription_plan_precision_installed = True
