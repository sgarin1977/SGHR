"""Provider payment persistence in the existing public.payments table.

This repository does not verify signatures or authorize checkout creation.
The calling service must supply trusted server context and a notification
issued by its configured verification gateway. It owns audit and commit.
"""
# CON_B016_PROVIDER_PAYMENT_REPOSITORY_V1
from collections.abc import Mapping
from decimal import Decimal
import json
import re
from uuid import UUID

from sqlalchemy import insert, select, update

from database.repositories.platform_module_payments import (
    FIELDS, MAX_AMOUNT, ModulePaymentStorageError,
    PlatformModulePaymentRepository, instant,
)

NOTIFICATION_KEY = "platform_provider_notification"
ACTIVATION_KEY = "platform_subscription_activation"
PROVIDER_CODE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


def exact_text(value, maximum):
    if (
        type(value) is not str or not value
        or value != value.strip() or len(value) > maximum
    ):
        raise ValueError("An explicit bounded payment identifier is required.")
    return value


def json_object(value):
    if type(value) is not dict:
        raise ValueError("An explicit JSON object is required.")
    try:
        copied = json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Payment metadata must contain valid JSON.") from None
    if copied != value:
        raise ValueError("Payment metadata must preserve its JSON values.")
    return copied


def provider_payment_values(values):
    if type(values) is not dict or set(values) != FIELDS:
        raise ValueError("All canonical payment fields must be explicit.")
    result = dict(values)
    if any(not isinstance(result[name], UUID) for name in ("id", "tenant_id")):
        raise ValueError("Canonical payment and organization identifiers required.")
    for name in ("invoice_id", "user_id", "subscription_id"):
        if result[name] is not None and not isinstance(result[name], UUID):
            raise ValueError("A nullable payment reference is invalid.")

    amount = result["amount"]
    if (
        not isinstance(amount, Decimal) or not amount.is_finite()
        or not Decimal("0") < amount <= MAX_AMOUNT
    ):
        raise ValueError("A positive exact amount fitting payment storage is required.")
    representation = amount.as_tuple()
    if representation.exponent < -2 and any(
        representation.digits[representation.exponent + 2:]
    ):
        raise ValueError("Payment amount exceeds the reviewed storage scale.")

    if (
        type(result["currency"]) is not str
        or re.fullmatch(r"[A-Z]{3}", result["currency"]) is None
        or type(result["provider"]) is not str
        or PROVIDER_CODE.fullmatch(result["provider"]) is None
        or result["status"] not in ("pending", "paid")
        or result["failed_at"] is not None
        or result["failure_reason"] is not None
    ):
        raise ValueError("Explicit provider payment fields are invalid.")
    exact_text(result["provider_payment_id"], 255)
    exact_text(result["payment_method"], 64)

    for name in ("created_at", "updated_at"):
        result[name] = instant(result[name])
    if result["updated_at"] < result["created_at"]:
        raise ValueError("Payment timestamps are inconsistent.")
    if result["status"] == "pending":
        if result["paid_at"] is not None:
            raise ValueError("A pending payment cannot have a paid timestamp.")
    else:
        result["paid_at"] = instant(result["paid_at"])
    result["metadata"] = json_object(result["metadata"])
    return result


class PlatformProviderPaymentRepository(PlatformModulePaymentRepository):
    """No upsert, implicit payment creation, signature bypass or commit."""

    async def insert_pending(self, *, values):
        selected = provider_payment_values(values)
        if (
            selected["status"] != "pending"
            or NOTIFICATION_KEY in selected["metadata"]
            or ACTIVATION_KEY in selected["metadata"]
        ):
            raise ValueError("A new unconfirmed server payment is required.")
        transaction = await self.require_runtime()
        row = (await self.session.execute(
            insert(self.table).values(**selected).returning(*self.table.c)
            .execution_options(autoflush=False)
        )).mappings().one()
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        if not isinstance(row, Mapping) or dict(row) != selected:
            raise ModulePaymentStorageError("Inserted provider payment differs.")
        return row

    def notification_statement(
        self, *, payment_id, provider_code, provider_payment_id,
    ):
        if not isinstance(payment_id, UUID):
            raise ValueError("A canonical server payment identifier is required.")
        if (
            type(provider_code) is not str
            or PROVIDER_CODE.fullmatch(provider_code) is None
        ):
            raise ValueError("An exact configured provider code is required.")
        exact_text(provider_payment_id, 255)
        t = self.table
        return select(*t.c).where(
            t.c.id == payment_id,
            t.c.provider == provider_code,
            t.c.provider_payment_id == provider_payment_id,
        ).with_for_update(of=t).execution_options(autoflush=False)

    async def get_for_notification(
        self, *, payment_id, provider_code, provider_payment_id,
    ):
        statement = self.notification_statement(
            payment_id=payment_id,
            provider_code=provider_code,
            provider_payment_id=provider_payment_id,
        )
        transaction = await self.require_runtime()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        return row

    async def _change(self, *, expected, selected):
        transaction = await self.require_runtime()
        current = await self.get_for_update(
            tenant_id=expected["tenant_id"], payment_id=expected["id"],
        )
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        if current is None or dict(current) != expected:
            raise ModulePaymentStorageError("Persisted payment context changed.")

        t = self.table
        # Lock plus conditional comparison prevents overwriting a different
        # state, including a change introduced by another port in this TX.
        conditions = [
            t.c[name].is_(None) if value is None else t.c[name] == value
            for name, value in expected.items()
        ]
        row = (await self.session.execute(
            update(t).where(*conditions).values(
                status=selected["status"],
                paid_at=selected["paid_at"],
                payment_method=selected["payment_method"],
                metadata=selected["metadata"],
                updated_at=selected["updated_at"],
            ).returning(*t.c).execution_options(autoflush=False)
        )).mappings().one_or_none()
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        if row is None:
            raise ModulePaymentStorageError("Conditional payment update failed.")
        actual = provider_payment_values(dict(row))
        # Native set_updated_at() owns this field on UPDATE.
        if any(
            actual[name] != selected[name]
            for name in FIELDS if name != "updated_at"
        ):
            raise ModulePaymentStorageError("Updated provider payment differs.")
        return row

    async def confirm(
        self, *, expected, paid_at, payment_method,
        notification_record, updated_at,
    ):
        if not isinstance(expected, Mapping):
            raise ValueError("An exact persisted payment snapshot is required.")
        previous = provider_payment_values(dict(expected))
        record = json_object(notification_record)
        if (
            previous["status"] != "pending" or not record
            or NOTIFICATION_KEY in previous["metadata"]
            or ACTIVATION_KEY in previous["metadata"]
        ):
            raise ValueError("An unconfirmed pending payment is required.")
        selected = provider_payment_values({
            **previous,
            "status": "paid",
            "paid_at": paid_at,
            "payment_method": payment_method,
            "updated_at": updated_at,
            "metadata": {
                **previous["metadata"],
                NOTIFICATION_KEY: record,
            },
        })
        if selected["updated_at"] < previous["updated_at"]:
            raise ValueError("Payment update time cannot move backwards.")
        return await self._change(expected=previous, selected=selected)

    async def attach_activation(
        self, *, expected, activation_record, updated_at,
    ):
        if not isinstance(expected, Mapping):
            raise ValueError("An exact persisted payment snapshot is required.")
        previous = provider_payment_values(dict(expected))
        record = json_object(activation_record)
        if (
            previous["status"] != "paid" or not record
            or type(previous["metadata"].get(NOTIFICATION_KEY)) is not dict
            or not previous["metadata"][NOTIFICATION_KEY]
            or ACTIVATION_KEY in previous["metadata"]
        ):
            raise ValueError("A confirmed payment without activation is required.")
        selected = provider_payment_values({
            **previous,
            "updated_at": updated_at,
            "metadata": {
                **previous["metadata"],
                ACTIVATION_KEY: record,
            },
        })
        if selected["updated_at"] < previous["updated_at"]:
            raise ValueError("Payment update time cannot move backwards.")
        return await self._change(expected=previous, selected=selected)
