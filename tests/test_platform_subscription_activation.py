"""Shared subscription activation and local simulated provider provenance.

The provider fixture represents an already verified internal event. It is not
a production provider adapter or a claim of webhook-signature verification.
"""
# CON_B015_SUBSCRIPTION_CORE_V1
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import insert, select, update

from services.platform_module_bank_transfer import request_values
from services.platform_paid_module_activation import PaidModuleActivationOperationError
from services.platform_subscription_activation import (
    GUARD_KEY, PlatformSubscriptionService, SubscriptionPaymentFact,
    SubscriptionActivationOperationError,
)
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_bank_transfer import bank_case, request as bank_request
from test_platform_paid_module_activation import paid_case, activate, counts


@pytest.mark.asyncio
async def test_bank_flow_uses_the_shared_subscription_service(paid_case):
    c = paid_case
    assert isinstance(c.paid_service.subscription, PlatformSubscriptionService)
    shared = c.paid_service.subscription
    shared.activate = AsyncMock(wraps=shared.activate)
    result = await activate(c)
    shared.activate.assert_awaited_once()
    assert result.entitlement.source_type == "PAID_OFFLINE"
    assert counts(c) == (1, 2, 2)


@pytest.mark.asyncio
async def test_bank_payment_is_revalidated_after_access_audit(paid_case):
    c = paid_case
    original = c.events.create_event

    async def refund_during_activation(**kwargs):
        audit = await original(**kwargs)
        if kwargs["event_type"] == "platform_module_access_activated":
            c.sync.execute(update(c.payment_table).values(status="refunded"))
        return audit

    c.events.create_event = AsyncMock(side_effect=refund_during_activation)
    with pytest.raises(PaidModuleActivationOperationError):
        await activate(c)
    assert counts(c) == (0, 1, 0)


class VerifiedProviderFixtureSource:
    """Explicit test-only source backed by local payment and audit rows."""
    source_type = "PAID_AUTOMATIC"
    audit_platform = "webhook"

    def __init__(self, c, selected, audit_id, payload, fact):
        self.session, self.c = c.session, c
        self.selected, self.audit_id, self.payload, self.fact = (
            selected, audit_id, payload, fact,
        )
        self.notification = object()
        self.phases = []

    async def revalidate_payment(
        self, *, actor, payment_result, source_request,
        transaction, frame, trace_id, phase,
    ):
        if (
            actor is not None
            or payment_result is not self.notification
            or source_request is not self.notification
            or self.session.get_transaction() is not transaction
        ):
            raise SubscriptionActivationOperationError("Unverified test notification.")
        c = self.c
        payment = c.sync.execute(
            select(c.payment_table).where(
                c.payment_table.c.id == self.selected["id"],
                c.payment_table.c.tenant_id == self.selected["tenant_id"],
            )
        ).mappings().one_or_none()
        audit = c.sync.execute(
            select(c.audits).where(
                c.audits.c.id == self.audit_id,
                c.audits.c.entity_id == self.selected["id"],
                c.audits.c.tenant_id == self.selected["tenant_id"],
            )
        ).mappings().one_or_none()
        if (
            payment is None or dict(payment) != self.selected
            or audit is None or audit["payload"] != self.payload
            or audit["event_type"] != "platform_module_payment_recorded"
            or audit["user_id"] is not None
            or audit["platform"] != "webhook"
        ):
            raise SubscriptionActivationOperationError("Test payment provenance differs.")
        self.phases.append(phase)
        return self.fact


async def provider_source(c):
    # A verified notification does not acquire a human super-admin identity.
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    c.sync.begin()

    selected, start, end, _ = request_values(bank_request(c), now=NOW)
    selected["payment_method"] = "test-online-method"
    selected["provider"] = "test-provider"
    selected["provider_payment_id"] = "test-external-payment"
    selected["metadata"] = {
        "verified_event_fixture": {
            "event_id": "test-event",
            "initiator_user_id": str(c.actor.user_id),
            "module_id": str(c.module),
            "plan_id": str(c.plan_id),
        }
    }
    c.sync.execute(insert(c.payment_table).values(**selected))
    payload = {
        "payment_id": str(selected["id"]),
        "provider": selected["provider"],
        "provider_payment_id": selected["provider_payment_id"],
        "amount": str(selected["amount"]),
        "currency": selected["currency"],
    }
    audit = await c.events.create_event(
        event_type="platform_module_payment_recorded",
        tenant_id=c.target, user_id=None,
        entity_type="payment", entity_id=selected["id"],
        payload=payload, platform="webhook", trace_id="provider-fixture",
    )
    fact = SubscriptionPaymentFact(
        payment_id=selected["id"],
        payment_audit_event_id=audit.id,
        tenant_id=c.target, module_id=c.module, plan_id=c.plan_id,
        plan_row_version=3,
        quota_mode=c.plan_values["quota_mode"],
        quota_limit=c.plan_values["quota_limit"],
        valid_from=start, valid_until=end,
        post_expiry_policy="REQUIRE_SUBSCRIPTION",
        created_by_user_id=c.actor.user_id,
        audit_user_id=None,
        reason="Confirmed provider payment",
        payment_created_at=NOW,
        transaction=c.session.get_transaction(),
    )
    return VerifiedProviderFixtureSource(c, selected, audit.id, payload, fact)


def shared_service(c, source):
    return PlatformSubscriptionService(
        session=c.session, repository=c.paid_repository, events=c.events,
        payment_source=source, now_provider=lambda: NOW,
    )


async def provider_activate(service, source, *, notification=None):
    token = source.notification if notification is None else notification
    return await service.activate(
        actor=None, payment_result=token,
        source_request=source.notification,
        trace_id="provider-fixture",
    )


@pytest.mark.asyncio
async def test_verified_provider_fixture_uses_same_engine_without_human_admin(paid_case):
    c = paid_case
    source = await provider_source(c)
    transaction = c.session.get_transaction()
    result = await provider_activate(shared_service(c, source), source)
    assert result.entitlement.source_type == "PAID_AUTOMATIC"
    assert result.entitlement.plan_id == c.plan_id
    assert result.entitlement.quota_override == 25
    assert c.session.get_transaction() is transaction
    assert source.phases == ["ADMISSION", "ADMISSION", "FINALIZE"]
    audit = c.sync.execute(
        select(c.audits).where(c.audits.c.id == result.audit_event_id)
    ).mappings().one()
    assert audit["user_id"] is None
    assert audit["platform"] == "webhook"
    assert audit["payload"]["payment_id"] == str(source.fact.payment_id)
    assert counts(c) == (1, 2, 2)
    await c.session.rollback()
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("notification", [
    {"confirmed": True}, {"status": "paid"}, "test-external-payment",
])
async def test_raw_notification_cannot_replace_source_verification(paid_case, notification):
    c = paid_case
    source = await provider_source(c)
    with pytest.raises(SubscriptionActivationOperationError):
        await provider_activate(shared_service(c, source), source, notification=notification)
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["transaction", "boolean_quota"])
async def test_invalid_verified_fact_fails_closed(paid_case, failure):
    c = paid_case
    source = await provider_source(c)
    source.fact = replace(source.fact, **(
        {"transaction": object()} if failure == "transaction"
        else {"quota_limit": True}
    ))
    with pytest.raises((SubscriptionActivationOperationError, ValueError)):
        await provider_activate(shared_service(c, source), source)
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
async def test_source_must_revalidate_after_access_audit(paid_case):
    c = paid_case
    source = await provider_source(c)
    original = source.revalidate_payment

    async def revoked(**kwargs):
        fact = await original(**kwargs)
        if kwargs["phase"] == "FINALIZE":
            raise SubscriptionActivationOperationError("Verified event was revoked.")
        return fact

    source.revalidate_payment = revoked
    with pytest.raises(SubscriptionActivationOperationError):
        await provider_activate(shared_service(c, source), source)
    assert counts(c) == (0, 1, 0)
    assert GUARD_KEY not in c.sync.info


@pytest.mark.parametrize("source", [None, NS(source_type="PAID_AUTOMATIC")])
def test_missing_source_is_not_an_authorization_default(paid_case, source):
    with pytest.raises(ValueError):
        shared_service(paid_case, source)

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
