"""Local paid activation atomicity; no public or native acceptance claim."""
# CON_B014_PAID_MODULE_ACTIVATION_SERVICE_V1
import asyncio
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from database.repositories.platform_paid_module_access import (
    PlatformPaidModuleAccessRepository,
)
from services.platform_paid_module_activation import (
    GUARD_KEY,
    PaidModuleActivationRequest,
    PaidModuleActivationValidationError,
    PaidModuleActivationOperationError,
    PlatformPaidModuleActivationService,
    build_platform_paid_module_activation_service,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_bank_transfer import bank_case, request as bank_request, count


class LocalPaidRepository(PlatformPaidModuleAccessRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


@pytest.fixture
def paid_case(bank_case):
    c = bank_case
    repository = LocalPaidRepository(c.session)
    repository.table = c.entitlements
    repository.audits = c.audits
    c.paid_repository = repository
    c.paid_service = PlatformPaidModuleActivationService(
        session=c.session,
        bank_service=c.bank_service,
        repository=repository,
        events=c.events,
    )
    return c


async def activate(c, *, policy="REQUIRE_SUBSCRIPTION", **payment_changes):
    return await c.paid_service.record_and_activate(
        actor=c.actor,
        request=PaidModuleActivationRequest(
            bank_request(c, **payment_changes), policy,
        ),
        trace_id="paid-module-activation",
    )


def counts(c):
    return (
        count(c, c.payment_table),
        count(c, c.entitlements),
        count(c, c.audits),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, limit", [
    ("LIMITED", 25), ("LIMITED", 0),
    ("LIMITED", 2**63 - 1), ("UNLIMITED", None),
])
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
async def test_payment_and_paid_period_have_correlated_audits_without_commit(
    paid_case, mode, limit, policy,
):
    c = paid_case
    c.sync.execute(update(c.plan_table).values(quota_mode=mode, quota_limit=limit))
    c.sync.commit()
    c.sync.begin()
    transaction = c.sync.get_transaction()

    result = await activate(c, policy=policy)
    state = result.entitlement

    assert counts(c) == (1, 2, 2)
    assert c.sync.get_transaction() is transaction
    assert state.tenant_id == c.target
    assert state.module_id == c.module
    assert state.plan_id == c.plan_id
    assert state.source_type == "PAID_OFFLINE"
    assert state.status == "ACTIVE" and state.row_version == 1
    assert state.valid_from == NOW
    assert state.valid_until == bank_request(c).period_end
    assert state.quota_override == limit
    assert state.post_expiry_policy == policy

    events = c.sync.execute(select(c.audits)).mappings().all()
    access_audit = next(
        item for item in events if item["event_type"] == "platform_module_access_activated"
    )
    assert access_audit["id"] == result.access_audit_event_id
    assert access_audit["entity_id"] == state.id
    assert access_audit["payload"]["payment_id"] == str(
        result.payment_result.payment.payment_id
    )
    assert access_audit["payload"]["payment_audit_event_id"] == str(
        result.payment_result.audit_event_id
    )
    free = c.sync.execute(
        select(c.entitlements).where(c.entitlements.c.id == c.free_id)
    ).mappings().one()
    assert dict(free) == c.initial
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_open_ended_period_is_explicit_and_preserved(paid_case):
    result = await activate(paid_case, period_end=None)
    assert result.entitlement.valid_until is None
    assert result.payment_result.payment.period_end is None


@pytest.mark.asyncio
async def test_outer_transaction_can_rollback_payment_access_and_both_audits(paid_case):
    c = paid_case
    await activate(c)
    assert counts(c) == (1, 2, 2)
    await c.session.rollback()
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, "", "UNSPECIFIED", True])
async def test_explicit_post_expiry_policy_is_required_before_sql(paid_case, policy):
    c = paid_case
    before = c.session.executions
    with pytest.raises(PaidModuleActivationValidationError):
        await activate(c, policy=policy)
    assert c.session.executions == before
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["amount", "payment_id", "audit_id", "tenant"])
async def test_typed_result_cannot_replace_persisted_payment_provenance(paid_case, failure):
    c = paid_case
    original = c.bank_service.record

    async def forged(**kwargs):
        result = await original(**kwargs)
        if failure == "audit_id":
            return replace(result, audit_event_id=uuid4())
        change = (
            {"amount": Decimal("1.00")} if failure == "amount"
            else {"payment_id": uuid4()} if failure == "payment_id"
            else {"tenant_id": c.actor.tenant_id}
        )
        return replace(result, payment=replace(result.payment, **change))

    c.bank_service.record = AsyncMock(side_effect=forged)
    with pytest.raises(PaidModuleActivationOperationError):
        await activate(c)
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "revoke"])
async def test_activation_failure_rolls_back_payment_access_and_both_real_audits(
    paid_case, failure,
):
    c = paid_case
    original = c.events.create_event

    async def failing(**kwargs):
        audit = await original(**kwargs)
        if kwargs["event_type"] != "platform_module_access_activated":
            return audit
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "revoke":
            c.sync.execute(update(c.roles).values(status="revoked"))
            return audit
        raise RuntimeError("Private activation audit fault")

    c.events.create_event = AsyncMock(side_effect=failing)
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else SubscriptionAdminDenied if failure == "revoke"
        else PaidModuleActivationOperationError
    )
    with pytest.raises(expected):
        await activate(c)
    assert counts(c) == (0, 1, 0)
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_organization_owner_is_not_platform_payment_administrator(paid_case):
    c = paid_case
    c.fresh = replace(c.actor, roles=("OWNER",))
    with pytest.raises(SubscriptionAdminDenied):
        await activate(c)
    assert counts(c) == (0, 1, 0)


@pytest.mark.asyncio
async def test_intercepted_early_commit_invalidates_the_whole_activation(paid_case):
    c = paid_case
    original = c.paid_repository.insert_access

    async def premature(**kwargs):
        result = await original(**kwargs)
        try:
            c.sync.commit()
        except PaidModuleActivationOperationError:
            pass
        return result

    c.paid_repository.insert_access = premature
    with pytest.raises(PaidModuleActivationOperationError):
        await activate(c)
    assert counts(c) == (0, 1, 0)


def test_factory_shares_one_session_and_opens_no_connection(paid_case):
    c = paid_case
    before = c.session.executions
    service = build_platform_paid_module_activation_service(c.session)
    assert service.bank.session is c.session
    assert service.repository.session is c.session
    assert service.events.session is c.session
    assert service.bank.admin_policy.session is c.session
    assert c.session.executions == before
