"""Local signed-notification activation; no native acceptance claim."""
# CON_B016_PROVIDER_ACTIVATION_SERVICE_V1
import asyncio
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from database.repositories.platform_provider_subscription import (
    PlatformProviderSubscriptionRepository,
)
from services.platform_payment_notifications import (
    PaymentNotificationRejected, PlatformPaymentNotificationGateway,
)
from services.platform_provider_activation import (
    CHECKOUT_KEY, GUARD_KEY,
    ProviderActivationOperationError, PlatformProviderActivationService,
)
from database.repositories.platform_provider_payments import (
    ACTIVATION_KEY, NOTIFICATION_KEY,
)
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_bank_transfer import bank_case, count
from test_platform_provider_payment_repository import LocalProviderPayments, pending
from test_platform_payment_notifications import SignedTestProvider, body, verify


class LocalProviderSubscription(PlatformProviderSubscriptionRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


def service(c):
    return PlatformProviderActivationService(
        session=c.session, payments=c.provider_payments,
        repository=c.provider_repository, events=c.events,
        gateway=c.gateway, now_provider=lambda: NOW,
    )


@pytest.fixture
def notification_case(bank_case):
    c = bank_case
    c.provider_payments = LocalProviderPayments(c.session)
    c.provider_payments.table = c.payment_table
    c.provider_repository = LocalProviderSubscription(c.session)
    for name in ("table", "tenants", "modules", "suites", "suite_modules"):
        setattr(c.provider_repository, name, getattr(c.access_repository, name))
    c.provider_repository.audits = c.audits
    c.adapter = SignedTestProvider()
    c.gateway = PlatformPaymentNotificationGateway(
        providers=(c.adapter,), now_provider=lambda: NOW,
    )
    c.checkout = {
        "schema_version": 1,
        "module_code": "CONSTRUCTION",
        "module_id": str(c.module),
        "plan_id": str(c.plan_id),
        "plan_row_version": 3,
        "quota_mode": "LIMITED",
        "quota_limit": 25,
        "valid_from": NOW.isoformat(),
        "valid_until": (NOW + timedelta(days=30)).isoformat(),
        "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
        "created_by_user_id": str(c.actor.user_id),
        "reason": "Explicit server-created provider checkout",
    }
    c.tenant = c.target
    c.pending = pending(
        c, tenant_id=c.target,
        amount=Decimal("99.90"), created_at=NOW, updated_at=NOW,
        metadata={CHECKOUT_KEY: c.checkout, "preserved": {"value": True}},
    )
    # Fixture creates trusted server state directly; this is not a public
    # checkout endpoint or a bypass in the production service.
    c.sync.execute(c.payment_table.insert().values(**c.pending))
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    c.sync.begin()
    c.provider_service = service(c)
    return c


async def notification(c, **changes):
    raw = body(**{
        "server_payment_id": str(c.pending["id"]),
        "provider_payment_id": c.pending["provider_payment_id"],
        "amount": "99.90",
        "currency": "EUR",
        "paid_at": NOW.isoformat(),
        **changes,
    })
    return await verify(c, raw)


async def process(c, **changes):
    return await c.provider_service.process(
        notification=await notification(c, **changes),
        trace_id="verified-provider-test",
    )


def counts(c):
    return (
        count(c, c.payment_table),
        count(c, c.entitlements),
        count(c, c.audits),
    )


def payment(c):
    return c.sync.execute(select(c.payment_table)).mappings().one()


@pytest.mark.asyncio
async def test_signed_notification_uses_shared_engine_without_human_admin(notification_case):
    c = notification_case
    shared = c.provider_service.subscription
    shared.activate = AsyncMock(wraps=shared.activate)
    transaction = c.sync.get_transaction()
    result = await process(c)
    shared.activate.assert_awaited_once()
    assert counts(c) == (1, 2, 2)
    assert c.sync.get_transaction() is transaction
    assert result.replayed is False
    assert result.entitlement.source_type == "PAID_AUTOMATIC"
    assert result.entitlement.quota_override == 25
    assert result.entitlement.created_by_user_id == c.actor.user_id
    row = payment(c)
    assert row["metadata"][CHECKOUT_KEY] == c.checkout
    assert row["metadata"]["preserved"] == {"value": True}
    assert row["metadata"][NOTIFICATION_KEY]["source_reference"].startswith("https://")
    assert row["metadata"][ACTIVATION_KEY]["entitlement"]["id"] == str(result.entitlement.id)
    audits = c.sync.execute(select(c.audits)).mappings().all()
    assert all(item["user_id"] is None and item["platform"] == "webhook" for item in audits)
    assert {item["id"] for item in audits} == {
        result.payment_audit_event_id, result.access_audit_event_id,
    }
    assert all("source_reference" not in item["payload"] for item in audits)
    await c.session.rollback()
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"


@pytest.mark.asyncio
async def test_replay_uses_persisted_snapshot_after_plan_and_access_change(notification_case):
    c = notification_case
    first = await process(c)
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == first.entitlement.id,
    ).values(status="SUSPENDED", row_version=2))
    c.sync.execute(update(c.plan_table).values(
        row_version=99, quota_limit=7, price=Decimal("999.99"),
    ))
    c.sync.commit()
    c.sync.begin()
    c.provider_service = service(c)
    second = await process(c, event_id="another-delivery-event")
    assert second.replayed is True
    assert second.entitlement == first.entitlement
    assert second.payment_audit_event_id == first.payment_audit_event_id
    assert second.access_audit_event_id == first.access_audit_event_id
    assert counts(c) == (1, 2, 2)


@pytest.mark.asyncio
async def test_raw_json_cannot_replace_gateway_receipt(notification_case):
    c = notification_case
    before = c.session.executions
    with pytest.raises(PaymentNotificationRejected):
        await c.provider_service.process(notification={"confirmed": True})
    assert c.session.executions == before
    assert counts(c) == (1, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"amount": "100.00"},
    {"amount": "99.901"},
    {"currency": "USD"},
    {"server_payment_id": str(uuid4())},
    {"provider_payment_id": "another-payment"},
])
async def test_signed_but_mismatched_payment_cannot_activate(notification_case, changes):
    c = notification_case
    with pytest.raises(PaymentNotificationRejected):
        await process(c, **changes)
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"


@pytest.mark.asyncio
async def test_notification_selectors_do_not_override_server_terms(notification_case):
    c = notification_case
    result = await process(
        c, tenant_id=str(uuid4()), plan_id=str(uuid4()),
        quota_limit=999999, valid_until=None, created_by_user_id=str(uuid4()),
    )
    assert result.entitlement.tenant_id == c.target
    assert result.entitlement.plan_id == c.plan_id
    assert result.entitlement.quota_override == 25
    assert result.entitlement.valid_until == NOW + timedelta(days=30)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"quota_limit": True},
    {"plan_row_version": True},
    {"module_id": "not-a-uuid"},
    {"valid_until": None, "quota_mode": "UNLIMITED", "quota_limit": 25},
    {"created_by_user_id": None},
])
async def test_invalid_server_context_never_invents_defaults(notification_case, changes):
    c = notification_case
    metadata = {**c.pending["metadata"], CHECKOUT_KEY: {**c.checkout, **changes}}
    c.sync.execute(update(c.payment_table).values(metadata=metadata))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(ProviderActivationOperationError):
        await process(c)
    assert counts(c) == (1, 1, 0)


@pytest.mark.asyncio
async def test_missing_checkout_context_cannot_be_supplied_by_notification(notification_case):
    c = notification_case
    c.sync.execute(update(c.payment_table).values(metadata={}))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(ProviderActivationOperationError):
        await process(c, checkout=c.checkout)
    assert counts(c) == (1, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "payment_audit", "access_audit", "confirm", "attach", "cancel",
])
async def test_partial_changes_roll_back_to_preexisting_pending_payment(notification_case, failure):
    c = notification_case
    original_event = c.events.create_event

    async def faulty_event(**kwargs):
        result = await original_event(**kwargs)
        if (
            failure == "payment_audit"
            and kwargs["event_type"] == "platform_module_payment_recorded"
            or failure in ("access_audit", "cancel")
            and kwargs["event_type"] == "platform_module_access_activated"
        ):
            if failure == "cancel":
                raise asyncio.CancelledError()
            raise RuntimeError("private fault detail")
        return result

    c.events.create_event = AsyncMock(side_effect=faulty_event)
    if failure in ("confirm", "attach"):
        name = "confirm" if failure == "confirm" else "attach_activation"
        original_write = getattr(c.provider_payments, name)

        async def faulty_write(**kwargs):
            await original_write(**kwargs)
            raise RuntimeError("private storage fault")

        setattr(c.provider_payments, name, faulty_write)

    expected = asyncio.CancelledError if failure == "cancel" else ProviderActivationOperationError
    with pytest.raises(expected):
        await process(c)
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"
    assert payment(c)["metadata"] == c.pending["metadata"]
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["refund", "context"])
async def test_payment_is_revalidated_after_access_audit(notification_case, change):
    c = notification_case
    original = c.events.create_event

    async def changed(**kwargs):
        result = await original(**kwargs)
        if kwargs["event_type"] == "platform_module_access_activated":
            if change == "refund":
                values = {"status": "refunded"}
            else:
                row = payment(c)
                values = {"metadata": {
                    **row["metadata"],
                    CHECKOUT_KEY: {**c.checkout, "quota_limit": 999},
                }}
            c.sync.execute(update(c.payment_table).values(**values))
        return result

    c.events.create_event = AsyncMock(side_effect=changed)
    with pytest.raises(ProviderActivationOperationError):
        await process(c)
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"


@pytest.mark.asyncio
async def test_swallowed_early_commit_attempt_still_aborts(notification_case):
    c = notification_case
    original = c.events.create_event

    async def early_commit(**kwargs):
        result = await original(**kwargs)
        try:
            c.sync.commit()
        except ProviderActivationOperationError:
            pass
        return result

    c.events.create_event = AsyncMock(side_effect=early_commit)
    with pytest.raises(ProviderActivationOperationError):
        await process(c)
    assert counts(c) == (1, 1, 0)


@pytest.mark.asyncio
async def test_paid_payment_without_complete_receipt_does_not_activate_again(notification_case):
    c = notification_case
    await process(c)
    row = payment(c)
    metadata = dict(row["metadata"])
    metadata.pop(ACTIVATION_KEY)
    c.sync.execute(update(c.payment_table).values(metadata=metadata))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(ProviderActivationOperationError):
        await process(c)
    assert counts(c) == (1, 2, 2)


@pytest.mark.asyncio
async def test_corrupted_audit_rejects_replay_without_new_access(notification_case):
    c = notification_case
    first = await process(c)
    c.sync.execute(update(c.audits).where(
        c.audits.c.id == first.payment_audit_event_id,
    ).values(payload={"changed": True}))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(ProviderActivationOperationError):
        await process(c)
    assert counts(c) == (1, 2, 2)
