"""Local provider-payment persistence; no native concurrency claim."""
# CON_B016_PROVIDER_PAYMENT_REPOSITORY_V1
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql

from database.repositories.platform_module_payments import (
    ModulePaymentStorageError,
)
from database.repositories.platform_provider_payments import (
    ACTIVATION_KEY, NOTIFICATION_KEY, PlatformProviderPaymentRepository,
)
from database.repositories.platform_subscription_admin import (
    SubscriptionAdminStorageError,
)
from test_platform_module_payment_repository import (
    NOW, payment_case, values,
)


class LocalProviderPayments(PlatformProviderPaymentRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        return self._transaction()


@pytest.fixture
def provider_case(payment_case):
    c = payment_case
    c.providers = LocalProviderPayments(c.session)
    c.providers.table = c.table
    return c


def pending(c, **changes):
    return values(c, **{
        "provider": "test-provider",
        "provider_payment_id": "external-payment-1",
        "payment_method": "provider_checkout",
        "status": "pending",
        "paid_at": None,
        "metadata": {
            "server_context": {
                "plan_id": str(uuid4()),
                "period_start": NOW.isoformat(),
            },
            "unrelated_existing_metadata": {"keep": True},
        },
        **changes,
    })


async def confirmed(c, row):
    return await c.providers.confirm(
        expected=row,
        paid_at=NOW,
        payment_method="test-card",
        notification_record={
            "provider_event_id": "event-1",
            "body_sha256": "a" * 64,
            "source_reference": "https://test.invalid/payment/1",
        },
        updated_at=NOW + timedelta(seconds=1),
    )


def stored(c, payment_id):
    return c.sync.execute(
        select(c.table).where(c.table.c.id == payment_id)
    ).mappings().one()


@pytest.mark.asyncio
async def test_pending_confirmation_and_activation_preserve_server_context(provider_case):
    c = provider_case
    transaction = c.sync.get_transaction()
    original = pending(c)
    created = await c.providers.insert_pending(values=original)
    assert dict(created) == original
    paid = await confirmed(c, created)
    assert paid["status"] == "paid"
    assert paid["payment_method"] == "test-card"
    for name in (
        "id", "tenant_id", "amount", "currency", "provider",
        "provider_payment_id", "invoice_id", "subscription_id", "user_id",
    ):
        assert paid[name] == original[name]
    for key, value in original["metadata"].items():
        assert paid["metadata"][key] == value

    receipt = {
        "schema_version": 1,
        "entitlement_id": str(uuid4()),
        "payment_audit_event_id": str(uuid4()),
        "access_audit_event_id": str(uuid4()),
    }
    completed = await c.providers.attach_activation(
        expected=paid, activation_record=receipt,
        updated_at=NOW + timedelta(seconds=2),
    )
    assert completed["metadata"][ACTIVATION_KEY] == receipt
    assert completed["metadata"][NOTIFICATION_KEY] == paid["metadata"][NOTIFICATION_KEY]
    assert c.sync.get_transaction() is transaction
    await c.session.rollback()
    assert c.sync.execute(select(c.table)).first() is None


@pytest.mark.asyncio
async def test_activation_record_survives_new_repository_instance(provider_case):
    c = provider_case
    row = await c.providers.insert_pending(values=pending(c))
    paid = await confirmed(c, row)
    receipt = {"schema_version": 1, "entitlement_id": str(uuid4())}
    await c.providers.attach_activation(
        expected=paid, activation_record=receipt,
        updated_at=NOW + timedelta(seconds=2),
    )
    c.sync.commit()
    c.sync.begin()
    other = LocalProviderPayments(c.session)
    other.table = c.table
    loaded = await other.get_for_notification(
        payment_id=row["id"], provider_code=row["provider"],
        provider_payment_id=row["provider_payment_id"],
    )
    assert loaded["metadata"][ACTIVATION_KEY] == receipt
    assert len(c.sync.execute(select(c.table)).all()) == 1


@pytest.mark.asyncio
async def test_external_identifier_is_not_assumed_globally_unique(provider_case):
    c = provider_case
    first = await c.providers.insert_pending(values=pending(c))
    second = await c.providers.insert_pending(values=pending(c, tenant_id=uuid4()))
    assert first["provider_payment_id"] == second["provider_payment_id"]
    loaded = await c.providers.get_for_notification(
        payment_id=second["id"], provider_code=second["provider"],
        provider_payment_id=second["provider_payment_id"],
    )
    assert loaded["id"] == second["id"]
    assert loaded["tenant_id"] == second["tenant_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["id", "provider", "external"])
async def test_exact_notification_binding_does_not_find_another_payment(provider_case, change):
    c = provider_case
    row = await c.providers.insert_pending(values=pending(c))
    selectors = {
        "payment_id": row["id"],
        "provider_code": row["provider"],
        "provider_payment_id": row["provider_payment_id"],
    }
    selectors[{
        "id": "payment_id", "provider": "provider_code",
        "external": "provider_payment_id",
    }[change]] = uuid4() if change == "id" else "another"
    assert await c.providers.get_for_notification(**selectors) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("amount", Decimal("999.00")),
    ("currency", "USD"),
    ("tenant_id", uuid4()),
    ("provider_payment_id", "changed-external-id"),
    ("metadata", {"changed": True}),
])
async def test_changed_expected_snapshot_cannot_overwrite_payment(provider_case, field, value):
    c = provider_case
    original = pending(c)
    row = await c.providers.insert_pending(values=original)
    forged = {**dict(row), field: value}
    with pytest.raises(ModulePaymentStorageError):
        await confirmed(c, forged)
    assert dict(stored(c, row["id"])) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "refunded", "disputed", "chargeback"])
async def test_late_terminal_status_is_not_overwritten(provider_case, status):
    c = provider_case
    row = await c.providers.insert_pending(values=pending(c))
    c.sync.execute(update(c.table).where(
        c.table.c.id == row["id"],
    ).values(status=status))
    with pytest.raises(ModulePaymentStorageError):
        await confirmed(c, row)
    assert stored(c, row["id"])["status"] == status


@pytest.mark.asyncio
async def test_second_confirmation_and_activation_do_not_replace_receipts(provider_case):
    c = provider_case
    row = await c.providers.insert_pending(values=pending(c))
    paid = await confirmed(c, row)
    with pytest.raises(ModulePaymentStorageError):
        await confirmed(c, row)
    with pytest.raises(ValueError):
        await confirmed(c, paid)

    receipt = {"entitlement_id": str(uuid4())}
    completed = await c.providers.attach_activation(
        expected=paid, activation_record=receipt,
        updated_at=NOW + timedelta(seconds=2),
    )
    with pytest.raises(ModulePaymentStorageError):
        await c.providers.attach_activation(
            expected=paid, activation_record={"entitlement_id": str(uuid4())},
            updated_at=NOW + timedelta(seconds=3),
        )
    with pytest.raises(ValueError):
        await c.providers.attach_activation(
            expected=completed, activation_record={"changed": True},
            updated_at=NOW + timedelta(seconds=3),
        )
    assert stored(c, row["id"])["metadata"][ACTIVATION_KEY] == receipt


@pytest.mark.asyncio
async def test_rollback_restores_preexisting_pending_payment(provider_case):
    c = provider_case
    original = pending(c)
    row = await c.providers.insert_pending(values=original)
    c.sync.commit()
    c.sync.begin()
    paid = await confirmed(c, row)
    await c.providers.attach_activation(
        expected=paid, activation_record={"entitlement_id": str(uuid4())},
        updated_at=NOW + timedelta(seconds=2),
    )
    await c.session.rollback()
    assert dict(stored(c, row["id"])) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"amount": Decimal("1.001")},
    {"amount": Decimal("NaN")},
    {"amount": 1.25},
    {"provider": None},
    {"provider": "Bad Provider"},
    {"provider_payment_id": ""},
    {"currency": "eur"},
    {"paid_at": NOW},
    {"status": "paid"},
    {"metadata": {"bad": Decimal("1")}},
    {"metadata": {NOTIFICATION_KEY: {"event": "already-confirmed"}}},
    {"metadata": {ACTIVATION_KEY: {"entitlement_id": "already-created"}}},
])
async def test_invalid_pending_context_fails_before_sql(provider_case, changes):
    c = provider_case
    before = c.session.executions
    with pytest.raises(ValueError):
        await c.providers.insert_pending(values=pending(c, **changes))
    assert c.session.executions == before


@pytest.mark.asyncio
async def test_repository_accepts_native_updated_at_trigger_result(provider_case):
    c = provider_case
    row = await c.providers.insert_pending(values=pending(c))
    execute = c.session.execute

    async def trigger_simulation(statement):
        result = await execute(statement)
        if getattr(statement, "is_update", False):
            # Consume RETURNING, then simulate DB-owned timestamp handling.
            mappings = [dict(value) for value in result.mappings().all()]
            c.sync.execute(update(c.table).where(
                c.table.c.id == row["id"],
            ).values(updated_at=NOW))
            for value in mappings:
                value["updated_at"] = NOW

            class Returned:
                def mappings(self):
                    return self
                def one_or_none(self):
                    assert len(mappings) <= 1
                    return mappings[0] if mappings else None
            return Returned()
        return result

    c.session.execute = trigger_simulation
    paid = await confirmed(c, row)
    assert paid["updated_at"] == NOW
    assert paid["status"] == "paid"


@pytest.mark.asyncio
async def test_production_repository_requires_reviewed_postgres_runtime(provider_case):
    c = provider_case
    repository = PlatformProviderPaymentRepository(c.session)
    before = c.session.executions
    with pytest.raises(SubscriptionAdminStorageError):
        await repository.insert_pending(values=pending(c))
    assert c.session.executions == before


def test_native_notification_lookup_uses_all_three_selectors_and_lock(provider_case):
    repository = PlatformProviderPaymentRepository(provider_case.session)
    statement = repository.notification_statement(
        payment_id=uuid4(), provider_code="test-provider",
        provider_payment_id="external-payment-1",
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "FROM public.payments" in sql
    assert "payments.id =" in sql
    assert "payments.provider =" in sql
    assert "payments.provider_payment_id =" in sql
    assert "FOR UPDATE" in sql
