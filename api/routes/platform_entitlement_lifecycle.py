"""Platform-superadmin entitlement lifecycle through the atomic workflow."""
# CON_B017_LIFECYCLE_HTTP_V1
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field,
    StrictBool, StrictInt, StrictStr, field_validator, model_validator,
)

from api.auth import (
    get_current_actor, require_super_admin_actor, require_admin_api_rate_limit,
)
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.settings import (
    ApiConfigurationError, ApiIdempotencySettings, ApiSubscriptionSettings,
)
from api.routes.platform_module_entitlements import (
    ModuleCode, PlatformModuleEntitlementData, MAX_VERSION,
)
from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.api_identity import ApiIdentityAccessError
from services.platform_entitlement_lifecycle import (
    EntitlementSuspendRequest, EntitlementResumeRequest, EntitlementRevokeRequest,
    EntitlementLifecycleResult, EntitlementLifecycleValidationError,
    EntitlementLifecycleUnavailable, EntitlementLifecycleConflict,
    build_entitlement_management_reader,
)
from services.platform_entitlement_period import EntitlementPeriodRequest
from services.platform_entitlement_lifecycle_workflow import (
    EntitlementLifecycleInProgress, EntitlementLifecycleWorkflowUnavailable,
    build_platform_entitlement_lifecycle_workflow,
    lifecycle_payload, encode_result,
)
from services.platform_module_entitlements import PlatformModuleEntitlementState
from services.platform_subscription_admin import SubscriptionAdminDenied


def private_headers():
    return {"Cache-Control": "private, no-store", "Pragma": "no-cache"}


def http_error(status, code, message):
    return ApiHttpError(
        status_code=status, code=code, message=message,
        headers=private_headers(),
    )


class EntitlementLifecycleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    expected_row_version: StrictInt = Field(ge=1, le=MAX_VERSION)
    reason: StrictStr = Field(min_length=1, max_length=4000)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value):
        if not value.strip():
            raise ValueError("A nonblank reason is required.")
        return value


class EntitlementPeriodBody(EntitlementLifecycleBody):
    valid_until: AwareDatetime | None

    @field_validator("valid_until", mode="before")
    @classmethod
    def explicit_date(cls, value):
        if value is not None and not isinstance(value, (str, datetime)):
            raise ValueError("An explicit date-time string or null is required.")
        return value


class EntitlementLifecycleMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changed: StrictBool
    audit_event_id: UUID | None

    @model_validator(mode="after")
    def consistent_change(self):
        if self.changed != (self.audit_event_id is not None):
            raise ValueError("Lifecycle audit correlation differs.")
        return self


class EntitlementLifecycleEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: PlatformModuleEntitlementData
    meta: EntitlementLifecycleMeta
    request_id: StrictStr = Field(min_length=1)


def optional_lifecycle_key(
    request: Request,
    value: Annotated[str | None, Header(
        alias="Idempotency-Key", min_length=1, max_length=255,
        description=(
            "Optional encrypted replay key. expected_row_version remains required. "
            "Without a key, a retry of an already applied old version conflicts."
        ),
    )] = None,
):
    values = request.headers.getlist("Idempotency-Key")
    if not values:
        return None
    if len(values) != 1 or type(value) is not str or not value.strip():
        raise http_error(422, "validation_error", "Idempotency key is invalid.")
    return value


async def get_entitlement_lifecycle_workflow(
    session=Depends(get_api_session),
    _actor=Depends(require_super_admin_actor),
    key=Depends(optional_lifecycle_key),
):
    try:
        settings = ApiSubscriptionSettings.from_env()
        encryption_key = (
            None if key is None
            else ApiIdempotencySettings.from_env().encryption_key
        )
        workflow = build_platform_entitlement_lifecycle_workflow(
            session,
            idempotency_encryption_key=encryption_key,
            grace_period_seconds=settings.grace_period_seconds,
        )
        if not session.in_transaction():
            await session.begin()
        return workflow
    except (ApiConfigurationError, ValueError):
        raise http_error(
            503, "service_unavailable", "Entitlement management is unavailable.",
        ) from None


def command_for(action, body, entitlement_id):
    values = {
        "tenant_id": body.tenant_id,
        "entitlement_id": entitlement_id,
        "expected_row_version": body.expected_row_version,
        "reason": body.reason,
    }
    if action == "PERIOD":
        return EntitlementPeriodRequest(**values, valid_until=body.valid_until)
    return {
        "SUSPEND": EntitlementSuspendRequest,
        "RESUME": EntitlementResumeRequest,
        "REVOKE": EntitlementRevokeRequest,
    }[action](**values)


def public_result(result, *, workflow, action, command, module_code):
    if (
        type(result) is not EntitlementLifecycleResult
        or type(result.entitlement) is not PlatformModuleEntitlementState
        or result.entitlement.module_code != module_code
    ):
        raise ValueError("Lifecycle response shape differs.")
    payload = lifecycle_payload(action, command)
    checked = workflow._decode(
        encode_result(result, payload),
        command=payload, module_id=result.entitlement.module_id,
    )
    values = asdict(checked.entitlement)
    data = PlatformModuleEntitlementData.model_validate({
        name: values[name] for name in PlatformModuleEntitlementData.model_fields
    }).model_dump(mode="python")
    meta = EntitlementLifecycleMeta(
        changed=checked.changed, audit_event_id=checked.audit_event_id,
    ).model_dump(mode="python")
    return data, meta


async def execute_lifecycle(
    *, action, module_code, entitlement_id, request, response,
    body, actor, workflow, key,
):
    if request.query_params:
        raise http_error(422, "validation_error", "Query selectors are not supported.")
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Module entitlement management is unavailable.")
    try:
        command = command_for(action, body, entitlement_id)
        result = await workflow.execute(
            actor=actor, action=action, request=command,
            idempotency_key=key, trace_id=request.state.request_id,
        )
        data, meta = public_result(
            result, workflow=workflow, action=action,
            command=command, module_code=module_code,
        )
    except (SubscriptionAdminDenied, ApiIdentityAccessError):
        raise http_error(
            403, "forbidden", "Entitlement management is not permitted.",
        ) from None
    except EntitlementLifecycleUnavailable:
        raise http_error(404, "not_found", "Entitlement is unavailable.") from None
    except ApiIdempotencyKeyReusedError:
        raise http_error(
            409, "IDEMPOTENCY_KEY_REUSED",
            "Idempotency key was reused with a different request.",
        ) from None
    except EntitlementLifecycleInProgress:
        raise http_error(
            409, "idempotency_in_progress", "Entitlement operation is processing.",
        ) from None
    except EntitlementLifecycleConflict:
        raise http_error(
            409, "ENTITLEMENT_CONFLICT",
            "The entitlement version or lifecycle state conflicts with the request.",
        ) from None
    except EntitlementLifecycleWorkflowUnavailable:
        raise http_error(
            503, "service_unavailable", "Entitlement management is unavailable.",
        ) from None
    except EntitlementLifecycleValidationError:
        raise http_error(422, "validation_error", "Entitlement request is invalid.") from None
    except Exception:
        raise http_error(500, "internal_error", "Entitlement operation failed.") from None

    response.headers.update(private_headers())
    return success_envelope(
        data=data, meta=meta, request_id=request.state.request_id,
    )


router = APIRouter(
    prefix="/platform/entitlements",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_super_admin_actor),
        Depends(require_admin_api_rate_limit()),
    ],
)
OPENAPI = {
    "x-required-platform-role": "super_admin",
    "x-idempotency-key-required": False,
    "x-optimistic-locking-field": "expected_row_version",
}
ERRORS = {
    401: {"description": "Platform Bearer authentication required."},
    403: {"description": "super_admin_role_required or forbidden."},
    404: {"description": "not_found: entitlement unavailable."},
    409: {"description": "ENTITLEMENT_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress."},
    422: {"description": "validation_error: invalid body, version, selectors or key."},
    429: {"description": "RATE_LIMIT_EXCEEDED"},
    500: {"description": "Sanitized lifecycle operation failure."},
    503: {"description": "service_unavailable: server configuration unavailable."},
}
DESCRIPTION = (
    "Manage one existing Construction entitlement using fresh canonical Platform "
    "super-admin authority. The organization and entitlement UUIDs are selectors. "
    "expected_row_version is required. An optional Idempotency-Key replays the "
    "original result without restoring later resource changes. Change, mandatory "
    "audit and an optional encrypted receipt share one final commit. "
    "Payment facts and consumed quota are preserved."
)


@router.post(
    "/{module_code}/{entitlement_id}/suspend",
    response_model=EntitlementLifecycleEnvelope,
    openapi_extra=OPENAPI, responses=ERRORS, description=DESCRIPTION,
)
async def suspend_entitlement(
    module_code: ModuleCode, entitlement_id: UUID,
    request: Request, response: Response, body: EntitlementLifecycleBody,
    actor=Depends(require_super_admin_actor),
    workflow=Depends(get_entitlement_lifecycle_workflow),
    key=Depends(optional_lifecycle_key),
):
    return await execute_lifecycle(
        action="SUSPEND", module_code=module_code, entitlement_id=entitlement_id,
        request=request, response=response, body=body,
        actor=actor, workflow=workflow, key=key,
    )


@router.post(
    "/{module_code}/{entitlement_id}/resume",
    response_model=EntitlementLifecycleEnvelope,
    openapi_extra=OPENAPI, responses=ERRORS, description=DESCRIPTION,
)
async def resume_entitlement(
    module_code: ModuleCode, entitlement_id: UUID,
    request: Request, response: Response, body: EntitlementLifecycleBody,
    actor=Depends(require_super_admin_actor),
    workflow=Depends(get_entitlement_lifecycle_workflow),
    key=Depends(optional_lifecycle_key),
):
    return await execute_lifecycle(
        action="RESUME", module_code=module_code, entitlement_id=entitlement_id,
        request=request, response=response, body=body,
        actor=actor, workflow=workflow, key=key,
    )


@router.post(
    "/{module_code}/{entitlement_id}/revoke",
    response_model=EntitlementLifecycleEnvelope,
    openapi_extra=OPENAPI, responses=ERRORS, description=DESCRIPTION,
)
async def revoke_entitlement(
    module_code: ModuleCode, entitlement_id: UUID,
    request: Request, response: Response, body: EntitlementLifecycleBody,
    actor=Depends(require_super_admin_actor),
    workflow=Depends(get_entitlement_lifecycle_workflow),
    key=Depends(optional_lifecycle_key),
):
    return await execute_lifecycle(
        action="REVOKE", module_code=module_code, entitlement_id=entitlement_id,
        request=request, response=response, body=body,
        actor=actor, workflow=workflow, key=key,
    )


@router.patch(
    "/{module_code}/{entitlement_id}/period",
    response_model=EntitlementLifecycleEnvelope,
    openapi_extra=OPENAPI, responses=ERRORS, description=DESCRIPTION,
)
async def change_entitlement_period(
    module_code: ModuleCode, entitlement_id: UUID,
    request: Request, response: Response, body: EntitlementPeriodBody,
    actor=Depends(require_super_admin_actor),
    workflow=Depends(get_entitlement_lifecycle_workflow),
    key=Depends(optional_lifecycle_key),
):
    return await execute_lifecycle(
        action="PERIOD", module_code=module_code, entitlement_id=entitlement_id,
        request=request, response=response, body=body,
        actor=actor, workflow=workflow, key=key,
    )


class EntitlementManagementCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: UUID | None


class EntitlementManagementMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    module_id: UUID
    module_code: Literal["CONSTRUCTION"]
    pagination: EntitlementManagementCursor


class EntitlementManagementEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[PlatformModuleEntitlementData]
    meta: EntitlementManagementMeta
    request_id: StrictStr


async def get_entitlement_management_reader(session=Depends(get_api_session)):
    if not session.in_transaction():
        await session.begin()
    return build_entitlement_management_reader(session)


@router.get(
    "/{module_code}/organizations/{tenant_id}/entitlements",
    response_model=EntitlementManagementEnvelope,
    openapi_extra={"x-required-platform-role": "super_admin"},
)
async def list_entitlements_for_management(
    module_code: ModuleCode, tenant_id: UUID, request: Request, response: Response,
    limit: int = Query(default=10, ge=1, le=20), cursor: UUID | None = Query(default=None),
    actor=Depends(require_super_admin_actor),
    reader=Depends(get_entitlement_management_reader),
):
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Entitlement management is unavailable.")
    if set(request.query_params) - {"limit", "cursor"} or any(
        len(request.query_params.getlist(name)) != 1 for name in request.query_params
    ):
        raise http_error(422, "validation_error", "Entitlement page query is invalid.")
    try:
        module_id, items, after_id = await reader.read(
            actor=actor, tenant_id=tenant_id, after_id=cursor, limit=limit,
        )
        fields = PlatformModuleEntitlementData.model_fields
        data = [
            PlatformModuleEntitlementData.model_validate({
                name: getattr(item, name) for name in fields
            }).model_dump(mode="python")
            for item in items
        ]
        payload = EntitlementManagementEnvelope.model_validate(success_envelope(
            data=data,
            meta={
                "tenant_id": tenant_id, "module_id": module_id, "module_code": module_code,
                "pagination": {"next_cursor": after_id},
            },
            request_id=request.state.request_id,
        ))
    except (SubscriptionAdminDenied, ApiIdentityAccessError):
        raise http_error(403, "forbidden", "Entitlement management is not permitted.") from None
    except EntitlementLifecycleUnavailable:
        raise http_error(404, "not_found", "Organization is unavailable.") from None
    except EntitlementLifecycleValidationError:
        raise http_error(422, "validation_error", "Entitlement page query is invalid.") from None
    except Exception:
        raise http_error(500, "internal_error", "Entitlement management read failed.") from None
    response.headers.update(private_headers())
    return payload.model_dump(mode="python")
