"""Local canonical payment storage tests; no native acceptance claim."""
# CON_B013_CANONICAL_PAYMENT_REPOSITORY_V1
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from sqlalchemy import (
    Column, DateTime, JSON, MetaData, Numeric, Table, Text,
    create_engine, func, select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator

from database.repositories.platform_module_payments import (
    PAYMENTS, PlatformModulePaymentRepository,
)
from database.repositories.platform_subscription_admin import (
    SubscriptionAdminStorageError,
)
from test_platform_subscription_plans import ExactDecimal, LocalSession

NOW = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


class NullableUTC(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else value.astimezone(timezone.utc).isoformat()

    def process_result_value(self, value, dialect):
        return None if value is None else datetime.fromisoformat(value)


class PaymentSession(LocalSession):
    def get_bind(self):
        return self.sync.get_bind()


class LocalPaymentRepository(PlatformModulePaymentRepository):
    async def require_runtime(self):
        # Explicit local adapter; production never selects SQLite automatically.
        assert self.session.get_bind().dialect.name == "sqlite"
        return self._transaction()


@pytest.fixture
def payment_case():
    metadata = MetaData()
    columns = []
    for source in PAYMENTS.c:
        if isinstance(source.type, Numeric):
            kind = ExactDecimal()
        elif isinstance(source.type, DateTime):
            kind = NullableUTC()
        elif isinstance(source.type, JSON):
            kind = JSON()
        else:
            kind = source.type.copy()
        columns.append(Column(
            source.name, kind,
            primary_key=source.primary_key, nullable=source.nullable,
        ))
    table = Table("payments", metadata, *columns)
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    sync = Session(engine)
    session = PaymentSession(sync)
    repository = LocalPaymentRepository(session)
    repository.table = table
    c = NS(
        sync=sync, session=session, repository=repository,
        table=table, tenant=uuid4(),
    )
    sync.begin()
    yield c
    sync.close()
    engine.dispose()


def values(c, **changes):
    return {
        "id": uuid4(),
        "tenant_id": c.tenant,
        "invoice_id": None,
        "amount": Decimal("123.45"),
        "currency": "EUR",
        "payment_method": "bank_transfer",
        "provider": None,
        "provider_payment_id": None,
        "status": "paid",
        "paid_at": NOW - timedelta(days=1),
        "metadata": {"module_payment": {"schema_version": 1}},
        "created_at": NOW,
        "user_id": None,
        "subscription_id": None,
        "updated_at": NOW,
        "failed_at": None,
        "failure_reason": None,
        **changes,
    }


def count(c):
    return c.sync.scalar(select(func.count()).select_from(c.table))


def test_projection_matches_reviewed_canonical_table():
    assert PAYMENTS.fullname == "public.payments"
    assert list(PAYMENTS.c.keys()) == [
        "id", "tenant_id", "invoice_id", "amount", "currency",
        "payment_method", "provider", "provider_payment_id", "status",
        "paid_at", "metadata", "created_at", "user_id", "subscription_id",
        "updated_at", "failed_at", "failure_reason",
    ]
    assert PAYMENTS.c.invoice_id.nullable is True
    assert PAYMENTS.c.amount.type.precision == 12
    assert PAYMENTS.c.amount.type.scale == 2
    for name in ("paid_at", "created_at", "updated_at", "failed_at"):
        assert PAYMENTS.c[name].type.timezone is True
    assert all(column.default is None for column in PAYMENTS.c)


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [
    Decimal("0.01"), Decimal("123.45"),
    Decimal("123.4500"), Decimal("9999999999.99"),
])
async def test_exact_payment_without_invoice_stays_in_caller_transaction(
    payment_case, amount,
):
    c = payment_case
    selected = values(c, amount=amount)
    transaction = c.sync.get_transaction()
    result = await c.repository.insert_bank_transfer(values=selected)
    assert dict(result) == selected
    assert isinstance(result["amount"], Decimal)
    assert result["invoice_id"] is None
    assert result["user_id"] is None
    assert result["subscription_id"] is None
    assert c.sync.get_transaction() is transaction
    assert count(c) == 1
    await c.session.rollback()
    assert count(c) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [
    Decimal("0"), Decimal("-1"), Decimal("0.001"),
    Decimal("123.456"), Decimal("10000000000"),
    Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"),
    123.45, "123.45", True, None,
])
async def test_invalid_or_rounding_amount_is_rejected_before_sql(payment_case, amount):
    c = payment_case
    before = c.session.executions
    with pytest.raises(ValueError):
        await c.repository.insert_bank_transfer(values=values(c, amount=amount))
    assert c.session.executions == before
    assert count(c) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"currency": "eur"},
    {"currency": None},
    {"payment_method": "manual"},
    {"provider": "bank-name"},
    {"provider_payment_id": "external-reference"},
    {"status": "pending"},
    {"paid_at": None},
    {"paid_at": datetime(2026, 11, 17)},
    {"updated_at": NOW - timedelta(seconds=1)},
    {"metadata": {"invalid": Decimal("1.25")}},
])
async def test_explicit_transfer_fields_are_validated_before_sql(payment_case, changes):
    c = payment_case
    before = c.session.executions
    with pytest.raises(ValueError):
        await c.repository.insert_bank_transfer(values=values(c, **changes))
    assert c.session.executions == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing_currency", "extra_field"])
async def test_repository_does_not_supply_commercial_defaults(payment_case, change):
    c = payment_case
    selected = values(c)
    if change == "missing_currency":
        selected.pop("currency")
    else:
        selected["unknown_field"] = "not-persisted"
    with pytest.raises(ValueError):
        await c.repository.insert_bank_transfer(values=selected)
    assert c.session.executions == 0


@pytest.mark.asyncio
async def test_lookup_is_scoped_to_payment_and_organization(payment_case):
    c = payment_case
    selected = values(c)
    await c.repository.insert_bank_transfer(values=selected)
    assert dict(await c.repository.get_for_update(
        tenant_id=c.tenant, payment_id=selected["id"],
    )) == selected
    assert await c.repository.get_for_update(
        tenant_id=uuid4(), payment_id=selected["id"],
    ) is None
    assert await c.repository.get_for_update(
        tenant_id=c.tenant, payment_id=uuid4(),
    ) is None


@pytest.mark.asyncio
async def test_timestamp_offsets_are_preserved_as_utc_instants(payment_case):
    c = payment_case
    local = NOW.astimezone(timezone(timedelta(hours=2)))
    selected = values(c, paid_at=local, created_at=local, updated_at=local)
    result = await c.repository.insert_bank_transfer(values=selected)
    assert result["paid_at"] == NOW
    assert result["created_at"].utcoffset() == timedelta(0)
    assert result["updated_at"].utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_production_repository_rejects_sqlite_before_sql(payment_case):
    c = payment_case
    before = c.session.executions
    with pytest.raises(SubscriptionAdminStorageError):
        await PlatformModulePaymentRepository(c.session).insert_bank_transfer(
            values=values(c),
        )
    assert c.session.executions == before


def test_native_lookup_uses_existing_public_payments_and_row_lock(payment_case):
    repository = PlatformModulePaymentRepository(payment_case.session)
    statement = repository.payment_for_update_statement(
        tenant_id=payment_case.tenant, payment_id=uuid4(),
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "FROM public.payments" in sql
    assert "payments.tenant_id =" in sql
    assert "payments.id =" in sql
    assert "FOR UPDATE" in sql
