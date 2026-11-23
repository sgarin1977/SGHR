"""Platform bank-transfer confirmation and paid-period activation."""
# CON_B014_PAID_ACTIVATION_HTTP_V1
from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictStr, model_validator,
)

from api.auth import (
    get_current_actor, require_super_admin_actor, require_admin_api_rate_limit,
)
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.settings import ApiConfigurationError, ApiIdempotencySettings, ApiSubscriptionSettings
from api.routes.platform_module_entitlements import (
    ModuleCode, PlatformModuleEntitlementData,
)
from api.routes.platform_subscription_plans import (
    MAX_CURSOR_LENGTH, SubscriptionPlanListEnvelope, list_subscription_plans,
)
from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.api_identity import ApiIdentityAccessError
from services.platform_module_bank_transfer import (
    ModuleBankTransferRequest, ModuleBankTransferValidationError,
    ModuleBankTransferUnavailable,
)
from services.platform_paid_module_activation import PaidModuleActivationRequest, PaidModuleActivationConflict
from services.platform_paid_activation_receipt import (
    encode_activation_result, decode_activation_result,
)
from services.platform_paid_module_activation_workflow import (
    PaidModuleActivationInProgress, activation_payload,
    build_platform_paid_module_activation_workflow,
)
from services.platform_subscription_admin import (
    SubscriptionAdminDenied, build_bank_transfer_plan_catalog,
)


def private_headers():
    return {"Cache-Control": "private, no-store", "Pragma": "no-cache"}


def http_error(status, code, message):
    return ApiHttpError(
        status_code=status, code=code, message=message,
        headers=private_headers(),
    )


class PaidBankTransferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    plan_id: UUID
    amount: StrictStr = Field(
        min_length=1, max_length=64,
        pattern=r"^[0-9]+(?:\.[0-9]+)?$",
        description="Positive exact decimal string fitting numeric(12,2); JSON numbers are rejected.",
    )
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    paid_at: AwareDatetime
    period_start: AwareDatetime
    period_end: AwareDatetime | None
    payment_reference: StrictStr = Field(min_length=1, max_length=4000)
    post_expiry_policy: Literal[
        "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
    ]

    def to_request(self):
        return PaidModuleActivationRequest(
            payment=ModuleBankTransferRequest(
                tenant_id=self.tenant_id,
                plan_id=self.plan_id,
                amount=Decimal(self.amount),
                currency=self.currency,
                paid_at=self.paid_at,
                period_start=self.period_start,
                period_end=self.period_end,
                payment_reference=self.payment_reference,
            ),
            post_expiry_policy=self.post_expiry_policy,
        )

    @model_validator(mode="after")
    def valid_payment_facts(self):
        try:
            activation_payload(self.to_request(), as_of=self.paid_at)
        except ValueError:
            raise ValueError("Bank-transfer facts are invalid.") from None
        return self


class PaidModulePaymentData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    tenant_id: UUID
    module_id: UUID
    module_code: Literal["CONSTRUCTION"]
    plan_id: UUID
    amount: StrictStr = Field(pattern=r"^[0-9]{1,10}\.[0-9]{2}$")
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    payment_method: Literal["bank_transfer"]
    status: Literal["paid"]
    paid_at: AwareDatetime
    period_start: AwareDatetime
    period_end: AwareDatetime | None
    created_at: AwareDatetime


class PaidActivationData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment: PaidModulePaymentData
    entitlement: PlatformModuleEntitlementData


class PaidActivationMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_audit_event_id: UUID
    access_audit_event_id: UUID
    quota_mode: Literal["LIMITED", "UNLIMITED"]


class PaidActivationEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: PaidActivationData
    meta: PaidActivationMeta
    request_id: StrictStr = Field(min_length=1)

    @model_validator(mode="after")
    def consistent_result(self):
        payment, access = self.data.payment, self.data.entitlement
        if (
            (payment.tenant_id, payment.module_id, payment.module_code, payment.plan_id)
            != (access.tenant_id, access.module_id, access.module_code, access.plan_id)
            or (payment.period_start, payment.period_end)
            != (access.valid_from, access.valid_until)
            or access.status != "ACTIVE"
            or access.source_type != "PAID_OFFLINE"
            or access.row_version != 1
            or self.meta.quota_mode == "LIMITED" and access.quota_override is None
            or self.meta.quota_mode == "UNLIMITED" and access.quota_override is not None
            or self.meta.payment_audit_event_id == self.meta.access_audit_event_id
        ):
            raise ValueError("Paid activation response context differs.")
        return self


def required_paid_activation_key(
    request: Request,
    value: Annotated[str, Header(
        alias="Idempotency-Key", min_length=1, max_length=255,
        description="Required replay key for atomic payment and paid-period activation.",
    )],
):
    if len(request.headers.getlist("Idempotency-Key")) != 1 or not value.strip():
        raise http_error(422, "validation_error", "Idempotency key is invalid.")
    return value


async def get_paid_activation_workflow(
    session=Depends(get_api_session),
    _actor=Depends(require_super_admin_actor),
    _key=Depends(required_paid_activation_key),
):
    try:
        workflow = build_platform_paid_module_activation_workflow(
            session,
            idempotency_encryption_key=ApiIdempotencySettings.from_env().encryption_key,
            grace_period_seconds=ApiSubscriptionSettings.from_env().grace_period_seconds,
        )
        if not session.in_transaction():
            await session.begin()
        return workflow
    except (ApiConfigurationError, ValueError):
        raise http_error(
            503, "service_unavailable", "Paid activation is unavailable.",
        ) from None


def public_result(result, *, actor, command, workflow):
    checked = decode_activation_result(
        encode_activation_result(result),
        actor=actor, request=command, now=workflow._now(),
    )
    payment = checked.payment_result.payment
    fields = asdict(checked.entitlement)
    access = PlatformModuleEntitlementData.model_validate({
        name: fields[name] for name in PlatformModuleEntitlementData.model_fields
    })
    data = PaidActivationData(
        payment=PaidModulePaymentData(
            id=payment.payment_id,
            tenant_id=payment.tenant_id,
            module_id=payment.module_id,
            module_code="CONSTRUCTION",
            plan_id=payment.plan.id,
            amount=format(payment.amount, ".2f"),
            currency=payment.currency,
            payment_method="bank_transfer",
            status="paid",
            paid_at=payment.paid_at,
            period_start=payment.period_start,
            period_end=payment.period_end,
            created_at=payment.created_at,
        ),
        entitlement=access,
    )
    meta = PaidActivationMeta(
        payment_audit_event_id=checked.payment_result.audit_event_id,
        access_audit_event_id=checked.access_audit_event_id,
        quota_mode=payment.plan.quota_mode,
    )
    return data.model_dump(mode="python"), meta.model_dump(mode="python")


router = APIRouter(
    prefix="/platform/entitlements",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_super_admin_actor),
        Depends(require_admin_api_rate_limit()),
    ],
)


async def get_bank_transfer_plan_catalog(session=Depends(get_api_session)):
    try:
        catalog = build_bank_transfer_plan_catalog(session)
        if not session.in_transaction():
            await session.begin()
        return catalog
    except ValueError:
        raise http_error(503, "service_unavailable", "Payment plan catalog is unavailable.") from None


@router.get(
    "/{module_code}/bank-transfer/plans",
    response_model=SubscriptionPlanListEnvelope,
    openapi_extra={"x-required-platform-role": "super_admin"},
)
async def list_bank_transfer_plans(
    module_code: ModuleCode, request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=MAX_CURSOR_LENGTH),
    actor=Depends(require_super_admin_actor),
    service=Depends(get_bank_transfer_plan_catalog),
):
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Payment plan catalog is unavailable.")
    return await list_subscription_plans(
        request=request, response=response, module_code=module_code,
        limit=limit, cursor=cursor, actor=actor, service=service,
    )


@router.post(
    "/{module_code}/bank-transfer",
    status_code=201,
    response_model=PaidActivationEnvelope,
    openapi_extra={
        "x-required-platform-role": "super_admin",
        "x-idempotency-key-required": True,
    },
    description=(
        "Confirm a received bank transfer and create one explicitly dated paid period. "
        "Canonical Platform super-admin authority is checked by the workflow. "
        "Payment, paid entitlement, both audits and encrypted receipt share one commit. "
        "Replay returns the original snapshot without reactivating changed access. "
        "This operation does not renew an existing entitlement or select effective access."
    ),
    responses={
        401: {"description": "Platform Bearer authentication required."},
        403: {"description": "super_admin_role_required or forbidden."},
        404: {"description": "not_found: organization or active plan unavailable."},
        409: {"description": "ENTITLEMENT_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress."},
        422: {"description": "validation_error: invalid explicit payment facts or key."},
        429: {"description": "RATE_LIMIT_EXCEEDED"},
        500: {"description": "Sanitized paid activation failure."},
        503: {"description": "service_unavailable: workflow configuration unavailable."},
    },
)
async def activate_from_bank_transfer(
    module_code: ModuleCode,
    request: Request, response: Response,
    body: PaidBankTransferBody,
    actor=Depends(require_super_admin_actor),
    workflow=Depends(get_paid_activation_workflow),
    key=Depends(required_paid_activation_key),
):
    if request.query_params:
        raise http_error(422, "validation_error", "Query selectors are not supported.")
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Paid activation is unavailable.")
    command = body.to_request()
    try:
        result = await workflow.create(
            actor=actor, request=command, idempotency_key=key,
            trace_id=request.state.request_id,
        )
        data, meta = public_result(
            result, actor=actor, command=command, workflow=workflow,
        )
        payload = success_envelope(
            data=data, meta=meta, request_id=request.state.request_id,
        )
        validated = PaidActivationEnvelope.model_validate(payload)
    except (SubscriptionAdminDenied, ApiIdentityAccessError):
        raise http_error(403, "forbidden", "Paid activation is not permitted.") from None
    except ModuleBankTransferUnavailable:
        raise http_error(404, "not_found", "Payment target is unavailable.") from None
    except PaidModuleActivationConflict:
        raise http_error(
            409, "ENTITLEMENT_CONFLICT", "Another non-FREE entitlement overlaps this period.",
        ) from None
    except ApiIdempotencyKeyReusedError:
        raise http_error(
            409, "IDEMPOTENCY_KEY_REUSED",
            "Idempotency key was reused with a different request.",
        ) from None
    except PaidModuleActivationInProgress:
        raise http_error(
            409, "idempotency_in_progress", "Paid activation is processing.",
        ) from None
    except ModuleBankTransferValidationError:
        raise http_error(422, "validation_error", "Paid activation request is invalid.") from None
    except Exception:
        raise http_error(500, "internal_error", "Paid activation failed.") from None
    response.headers.update(private_headers())
    return validated.model_dump(mode="python")

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
