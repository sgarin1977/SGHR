"""Strict JSON receipt for one paid activation, independent of live plan state."""
# CON_B014_PAID_ACTIVATION_WORKFLOW_V1
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
import re
from uuid import UUID

from database.repositories.platform_module_payments import instant
from services.platform_currency_catalog import require_platform_currency
from services.platform_entitlement_limits import validate_entitlement_quota
from services.platform_module_bank_transfer import (
    ModuleBankTransferResult, RecordedModulePayment,
)
from services.platform_module_entitlements import (
    MAX_VERSION, PlatformModuleEntitlementState,
)
from services.platform_paid_module_activation import (
    PaidModuleActivationResult, PaidModuleActivationOperationError,
    payment_expectation,
)
from services.platform_subscription_plans import SubscriptionPlanView, PERIODS


def invalid():
    return PaidModuleActivationOperationError("Paid activation receipt is invalid.")


def json_value(value):
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return instant(value).isoformat()
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise invalid()
        return str(value)
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise invalid()
        return {key: json_value(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [json_value(item) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    raise invalid()


def encode_activation_result(result):
    if not isinstance(result, PaidModuleActivationResult):
        raise invalid()
    return {"schema_version": 1, "result": json_value(asdict(result))}


def fields(cls, value):
    if type(value) is not dict or set(value) != set(cls.__dataclass_fields__):
        raise invalid()
    return dict(value)


def identifier(value):
    if type(value) is not str:
        raise invalid()
    parsed = UUID(value)
    if str(parsed) != value:
        raise invalid()
    return parsed


def timestamp(value):
    if type(value) is not str:
        raise invalid()
    return instant(datetime.fromisoformat(value))


def decimal_value(value):
    if type(value) is not str:
        raise invalid()
    parsed = Decimal(value)
    if not parsed.is_finite():
        raise invalid()
    return parsed


def decode_activation_result(payload, *, actor, request, now):
    try:
        if (
            type(payload) is not dict
            or set(payload) != {"schema_version", "result"}
            or type(payload["schema_version"]) is not int
            or payload["schema_version"] != 1
        ):
            raise invalid()
        root = fields(PaidModuleActivationResult, payload["result"])
        bank_fields = fields(ModuleBankTransferResult, root["payment_result"])
        payment_fields = fields(RecordedModulePayment, bank_fields["payment"])
        plan_fields = fields(SubscriptionPlanView, payment_fields["plan"])

        plan_fields["id"] = identifier(plan_fields["id"])
        plan_fields["price"] = decimal_value(plan_fields["price"])
        for name in ("created_at", "updated_at"):
            plan_fields[name] = timestamp(plan_fields[name])
        validate_entitlement_quota(
            quota_mode=plan_fields["quota_mode"],
            quota_limit=plan_fields["quota_limit"],
        )
        require_platform_currency(plan_fields["currency"])
        if (
            plan_fields["module_code"] != "CONSTRUCTION"
            or type(plan_fields["code"]) is not str
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", plan_fields["code"]) is None
            or type(plan_fields["name"]) is not str
            or not 1 <= len(plan_fields["name"]) <= 255
            or not plan_fields["name"].strip()
            or plan_fields["description"] is not None and (
                type(plan_fields["description"]) is not str
                or len(plan_fields["description"]) > 4000
            )
            or plan_fields["price"] < 0
            or type(plan_fields["billing_period"]) is not str
            or plan_fields["billing_period"] not in PERIODS
            or type(plan_fields["row_version"]) is not int
            or not 1 <= plan_fields["row_version"] <= MAX_VERSION
            or plan_fields["updated_at"] < plan_fields["created_at"]
        ):
            raise invalid()
        payment_fields["plan"] = SubscriptionPlanView(**plan_fields)
        for name in (
            "payment_id", "tenant_id", "module_id", "recorded_by_user_id",
        ):
            payment_fields[name] = identifier(payment_fields[name])
        for name in ("paid_at", "period_start", "period_end", "created_at"):
            if name == "period_end" and payment_fields[name] is None:
                continue
            payment_fields[name] = timestamp(payment_fields[name])
        payment_fields["amount"] = decimal_value(payment_fields["amount"])
        payment = RecordedModulePayment(**payment_fields)
        bank = ModuleBankTransferResult(
            payment, identifier(bank_fields["audit_event_id"]),
        )

        # Validate recorded financial facts against this actor and request.
        payment_expectation(bank, actor=actor, request=request.payment)
        observed = instant(now)
        if payment.created_at > observed:
            raise invalid()

        entitlement_fields = fields(
            PlatformModuleEntitlementState, root["entitlement"],
        )
        for name in (
            "id", "tenant_id", "module_id", "plan_id", "created_by_user_id",
        ):
            entitlement_fields[name] = identifier(entitlement_fields[name])
        for name in ("valid_from", "valid_until", "created_at", "updated_at"):
            if name == "valid_until" and entitlement_fields[name] is None:
                continue
            entitlement_fields[name] = timestamp(entitlement_fields[name])
        if (
            type(entitlement_fields["row_version"]) is not int
            or entitlement_fields["quota_override"] is not None
            and type(entitlement_fields["quota_override"]) is not int
        ):
            raise invalid()

        expected = {
            "id": entitlement_fields["id"],
            "tenant_id": payment.tenant_id,
            "module_id": payment.module_id,
            "module_code": "CONSTRUCTION",
            "plan_id": payment.plan.id,
            "status": "ACTIVE",
            "source_type": "PAID_OFFLINE",
            "valid_from": payment.period_start,
            "valid_until": payment.period_end,
            "quota_override": (
                payment.plan.quota_limit
                if payment.plan.quota_mode == "LIMITED" else None
            ),
            "post_expiry_policy": request.post_expiry_policy,
            "created_by_user_id": actor.user_id,
            "reason": payment.payment_reference,
            "notes": None,
            "row_version": 1,
            "created_at": entitlement_fields["created_at"],
            "updated_at": entitlement_fields["created_at"],
        }
        if (
            entitlement_fields != expected
            or not payment.created_at <= entitlement_fields["created_at"] <= observed
        ):
            raise invalid()

        access_audit_id = identifier(root["access_audit_event_id"])
        if access_audit_id == bank.audit_event_id:
            raise invalid()
        result = PaidModuleActivationResult(
            bank, PlatformModuleEntitlementState(**entitlement_fields),
            access_audit_id,
        )
        if encode_activation_result(result) != payload:
            raise invalid()
        return result
    except Exception:
        raise invalid() from None
