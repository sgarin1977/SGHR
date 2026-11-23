"""Platform super-admin manual entitlement creation through the shared workflow."""
# CON_B007_MANUAL_ACCESS_HTTP_V1
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator,
)

from api.auth import get_current_actor, require_super_admin_actor, require_admin_api_rate_limit
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.settings import ApiConfigurationError, ApiIdempotencySettings, ApiSubscriptionSettings
from api.routes.platform_module_entitlements import (
    ModuleCode, PlatformModuleEntitlementData, MAX_VERSION,
)
from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.api_identity import ApiIdentityAccessError
from services.platform_manual_module_access import (
    ManualModuleAccessRequest, ManualModuleAccessResult, ManualModuleAccessConflict,
    ManualModuleAccessValidationError, ManualModuleAccessTargetUnavailable,
    _request_values, build_manual_access_targets_reader,
)
from services.platform_module_entitlements import PlatformModuleEntitlementState
from services.platform_manual_module_access_workflow import (
    ManualModuleAccessInProgress, manual_access_payload,
    build_platform_manual_module_access_workflow,
)
from services.platform_subscription_admin import SubscriptionAdminDenied


def private_headers():
    return {"Cache-Control": "private, no-store", "Pragma": "no-cache"}


def http_error(status, code, message):
    return ApiHttpError(
        status_code=status, code=code, message=message, headers=private_headers(),
    )


class ManualModuleAccessBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    source_type: Literal["MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL"]
    valid_from: AwareDatetime
    valid_until: AwareDatetime | None
    quota_mode: Literal["LIMITED", "UNLIMITED"]
    quota_limit: StrictInt | None = Field(ge=0, le=MAX_VERSION)
    post_expiry_policy: Literal[
        "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
    ]
    reason: StrictStr = Field(min_length=1, max_length=4000)
    notes: StrictStr | None = Field(default=None, max_length=4000)

    def to_request(self):
        return ManualModuleAccessRequest(**self.model_dump(mode="python"))

    @model_validator(mode="after")
    def consistent_selection(self):
        try:
            manual_access_payload(self.to_request())
        except ManualModuleAccessValidationError:
            raise ValueError("Manual access selection is invalid.") from None
        return self


class ManualModuleAccessMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    audit_event_id: UUID
    quota_mode: Literal["LIMITED", "UNLIMITED"]


class ManualModuleAccessEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: PlatformModuleEntitlementData
    meta: ManualModuleAccessMeta
    request_id: StrictStr = Field(min_length=1)


def required_manual_access_key(
    request: Request,
    value: Annotated[str, Header(
        alias="Idempotency-Key", min_length=1, max_length=255,
        description="Required encrypted replay key for manual access creation.",
    )],
):
    if len(request.headers.getlist("Idempotency-Key")) != 1 or not value.strip():
        raise http_error(422, "validation_error", "Idempotency key is invalid.")
    return value


async def get_manual_module_access_workflow(
    session=Depends(get_api_session),
    _actor=Depends(require_super_admin_actor),
    _key=Depends(required_manual_access_key),
):
    try:
        workflow = build_platform_manual_module_access_workflow(
            session,
            idempotency_encryption_key=ApiIdempotencySettings.from_env().encryption_key,
            grace_period_seconds=ApiSubscriptionSettings.from_env().grace_period_seconds,
        )
        if not session.in_transaction():
            await session.begin()
        return workflow
    except (ApiConfigurationError, ValueError):
        raise http_error(
            503, "service_unavailable", "Manual access creation is unavailable.",
        ) from None


def public_result(result, *, actor, command, module_code):
    if (
        not isinstance(result, ManualModuleAccessResult)
        or not isinstance(result.entitlement, PlatformModuleEntitlementState)
        or not isinstance(result.audit_event_id, UUID)
    ):
        raise ValueError("Manual access response shape differs.")
    state = result.entitlement
    expected = {
        **_request_values(command),
        "module_code": module_code,
        "plan_id": None,
        "status": "ACTIVE",
        "created_by_user_id": actor.user_id,
    }
    if (
        any(getattr(state, name) != value for name, value in expected.items())
        or type(state.row_version) is not int or state.row_version != 1
    ):
        raise ValueError("Manual access response context differs.")
    values = asdict(state)
    data = PlatformModuleEntitlementData.model_validate({
        name: values[name] for name in PlatformModuleEntitlementData.model_fields
    }).model_dump(mode="python")
    meta = ManualModuleAccessMeta(
        audit_event_id=result.audit_event_id, quota_mode=command.quota_mode,
    ).model_dump(mode="python")
    return data, meta


router = APIRouter(
    prefix="/platform/entitlements",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_super_admin_actor),
        Depends(require_admin_api_rate_limit()),
    ],
)


@router.post(
    "/{module_code}",
    status_code=201,
    response_model=ManualModuleAccessEnvelope,
    openapi_extra={
        "x-required-platform-role": "super_admin",
        "x-idempotency-key-required": True,
    },
    description=(
        "Create explicit manual non-payment access for the selected organization. "
        "Canonical Platform super-admin authority is rechecked by the workflow. "
        "Access, mandatory audit and encrypted receipt share one final commit. "
        "Replay returns the original result without restoring later access changes."
    ),
    responses={
        401: {"description": "Platform Bearer authentication required."},
        403: {"description": "super_admin_role_required or forbidden."},
        404: {"description": "not_found: organization unavailable."},
        409: {"description": "ENTITLEMENT_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress."},
        422: {"description": "validation_error: invalid explicit selection or key."},
        429: {"description": "RATE_LIMIT_EXCEEDED"},
        500: {"description": "Sanitized manual access failure."},
        503: {"description": "service_unavailable: workflow configuration unavailable."},
    },
)
async def grant_manual_module_access(
    module_code: ModuleCode,
    request: Request, response: Response,
    body: ManualModuleAccessBody,
    actor=Depends(require_super_admin_actor),
    workflow=Depends(get_manual_module_access_workflow),
    key=Depends(required_manual_access_key),
):
    if request.query_params:
        raise http_error(422, "validation_error", "Query selectors are not supported.")
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Manual module access is unavailable.")
    command = body.to_request()
    try:
        result = await workflow.create(
            actor=actor, request=command, idempotency_key=key,
            trace_id=request.state.request_id,
        )
        data, meta = public_result(
            result, actor=actor, command=command, module_code=module_code,
        )
    except (SubscriptionAdminDenied, ApiIdentityAccessError):
        raise http_error(403, "forbidden", "Manual access creation is not permitted.") from None
    except ManualModuleAccessTargetUnavailable:
        raise http_error(404, "not_found", "Organization is unavailable.") from None
    except ManualModuleAccessConflict:
        raise http_error(
            409, "ENTITLEMENT_CONFLICT", "Another non-FREE entitlement overlaps this period.",
        ) from None
    except ApiIdempotencyKeyReusedError:
        raise http_error(
            409, "IDEMPOTENCY_KEY_REUSED",
            "Idempotency key was reused with a different request.",
        ) from None
    except ManualModuleAccessInProgress:
        raise http_error(
            409, "idempotency_in_progress", "Manual access creation is processing.",
        ) from None
    except ManualModuleAccessValidationError:
        raise http_error(422, "validation_error", "Manual access request is invalid.") from None
    except Exception:
        raise http_error(500, "internal_error", "Manual access creation failed.") from None
    response.headers.update(private_headers())
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1


class ManualAccessOrganization(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    name: StrictStr
    status: Literal["active", "paused", "suspended"]


class ManualAccessOrganizationCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: UUID | None


class ManualAccessOrganizationsMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pagination: ManualAccessOrganizationCursor


class ManualAccessOrganizationsEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[ManualAccessOrganization]
    meta: ManualAccessOrganizationsMeta
    request_id: StrictStr


async def get_manual_access_targets_reader(session=Depends(get_api_session)):
    if not session.in_transaction():
        await session.begin()
    return build_manual_access_targets_reader(session)


@router.get(
    "/{module_code}/organizations",
    response_model=ManualAccessOrganizationsEnvelope,
    openapi_extra={"x-required-platform-role": "super_admin"},
)
async def list_manual_access_organizations(
    module_code: ModuleCode, request: Request, response: Response,
    limit: int = Query(default=10, ge=1, le=20),
    cursor: UUID | None = Query(default=None),
    actor=Depends(require_super_admin_actor),
    reader=Depends(get_manual_access_targets_reader),
):
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Manual module access is unavailable.")
    if set(request.query_params) - {"limit", "cursor"} or any(
        len(request.query_params.getlist(name)) != 1 for name in request.query_params
    ):
        raise http_error(422, "validation_error", "Organization query is invalid.")
    try:
        items, after = await reader.read(actor=actor, after_id=cursor, limit=limit)
    except (SubscriptionAdminDenied, ApiIdentityAccessError):
        raise http_error(403, "forbidden", "Organization selection is not permitted.") from None
    except ManualModuleAccessValidationError:
        raise http_error(422, "validation_error", "Organization query is invalid.") from None
    except Exception:
        raise http_error(500, "internal_error", "Organization selection failed.") from None
    response.headers.update(private_headers())
    return success_envelope(
        data=items, meta={"pagination": {"next_cursor": after}},
        request_id=request.state.request_id,
    )
