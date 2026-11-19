"""Canonical public.payments projection for module bank transfers.

Matches the reviewed native table without changing the legacy Payment mapper.
This repository neither authorizes administrators nor commits transactions.
"""
# CON_B013_CANONICAL_PAYMENT_REPOSITORY_V1
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from uuid import UUID

from sqlalchemy import (
    Column, DateTime, MetaData, Numeric, String, Table, Text, Uuid,
    insert, select,
)
from sqlalchemy.dialects.postgresql import JSONB

from database.repositories.platform_subscription_admin import (
    PlatformSubscriptionAdminRepository,
)

# A projection of the existing physical table, not a new payment store.
PAYMENTS = Table(
    "payments", MetaData(),
    Column("id", Uuid, primary_key=True, nullable=False),
    Column("tenant_id", Uuid, nullable=False),
    Column("invoice_id", Uuid, nullable=True),
    Column("amount", Numeric(12, 2), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("payment_method", Text, nullable=False),
    Column("provider", Text, nullable=True),
    Column("provider_payment_id", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("paid_at", DateTime(timezone=True), nullable=True),
    Column("metadata", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("user_id", Uuid, nullable=True),
    Column("subscription_id", Uuid, nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("failed_at", DateTime(timezone=True), nullable=True),
    Column("failure_reason", Text, nullable=True),
    schema="public",
)
FIELDS = frozenset(PAYMENTS.c.keys())
MAX_AMOUNT = Decimal("9999999999.99")


class ModulePaymentStorageError(Exception):
    pass


def instant(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise ValueError("An explicit timezone-aware payment timestamp is required.")
    return value.astimezone(timezone.utc)


def bank_transfer_values(values):
    if type(values) is not dict or set(values) != FIELDS:
        raise ValueError("All canonical payment fields must be explicit.")
    result = dict(values)
    if any(not isinstance(result[name], UUID) for name in ("id", "tenant_id")):
        raise ValueError("Canonical payment and organization identifiers are required.")
    for name in ("invoice_id", "user_id", "subscription_id"):
        if result[name] is not None and not isinstance(result[name], UUID):
            raise ValueError("A nullable payment reference is invalid.")

    amount = result["amount"]
    if (
        not isinstance(amount, Decimal)
        or not amount.is_finite()
        or not Decimal("0") < amount <= MAX_AMOUNT
    ):
        raise ValueError("A positive exact amount fitting payment storage is required.")

    # Permit trailing zeroes, but never silently round a nonzero third decimal.
    representation = amount.as_tuple()
    if representation.exponent < -2 and any(
        representation.digits[representation.exponent + 2:]
    ):
        raise ValueError("Payment amount exceeds the reviewed storage scale.")

    if (
        type(result["currency"]) is not str
        or re.fullmatch(r"[A-Z]{3}", result["currency"]) is None
        or result["payment_method"] != "bank_transfer"
        or result["status"] != "paid"
        or result["provider"] is not None
        or result["provider_payment_id"] is not None
        or result["failed_at"] is not None
        or result["failure_reason"] is not None
    ):
        raise ValueError("Explicit received bank-transfer fields are required.")

    for name in ("paid_at", "created_at", "updated_at"):
        result[name] = instant(result[name])
    if result["updated_at"] < result["created_at"]:
        raise ValueError("Payment creation/update timestamps are inconsistent.")
    if type(result["metadata"]) is not dict:
        raise ValueError("Explicit payment metadata is required.")
    try:
        copied = json.loads(json.dumps(result["metadata"], allow_nan=False))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Payment metadata must contain valid JSON values.") from None
    if copied != result["metadata"]:
        raise ValueError("Payment metadata must preserve its JSON representation.")
    result["metadata"] = copied
    return result


class PlatformModulePaymentRepository:
    def __init__(self, session):
        self.session = session
        self.table = PAYMENTS

    def _transaction(self):
        transaction = self.session.get_transaction()
        if (
            transaction is None or transaction.is_active is not True
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
        ):
            raise ModulePaymentStorageError(
                "An active outer payment transaction is required."
            )
        return transaction

    async def require_runtime(self):
        transaction = self._transaction()
        await PlatformSubscriptionAdminRepository(self.session).require_runtime()
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        return transaction

    async def insert_bank_transfer(self, *, values):
        selected = bank_transfer_values(values)
        transaction = await self.require_runtime()
        row = (await self.session.execute(
            insert(self.table).values(**selected).returning(*self.table.c)
            .execution_options(autoflush=False)
        )).mappings().one()
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        if not isinstance(row, Mapping) or dict(row) != selected:
            raise ModulePaymentStorageError("Inserted payment context differs.")
        return row

    def payment_for_update_statement(self, *, tenant_id, payment_id):
        if any(not isinstance(value, UUID) for value in (tenant_id, payment_id)):
            raise ValueError("Canonical organization and payment identifiers required.")
        t = self.table
        return select(*t.c).where(
            t.c.tenant_id == tenant_id,
            t.c.id == payment_id,
        ).with_for_update(of=t).execution_options(autoflush=False)

    async def get_for_update(self, *, tenant_id, payment_id):
        statement = self.payment_for_update_statement(
            tenant_id=tenant_id, payment_id=payment_id,
        )
        transaction = await self.require_runtime()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        if self._transaction() is not transaction:
            raise ModulePaymentStorageError("Payment transaction changed.")
        return row
