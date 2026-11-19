"""Local entitlement revocation and preservation of payment history."""
# CON_B017_ENTITLEMENT_REVOKE_V1
import asyncio
from dataclasses import asdict, replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from services.platform_entitlement_lifecycle import (
    GUARD_KEY,
    EntitlementRevokeRequest, EntitlementResumeRequest, EntitlementSuspendRequest,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
    EntitlementLifecycleUnavailable, EntitlementLifecycleValidationError,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_bank_transfer import bank_case
from test_platform_paid_module_activation import paid_case, activate
from test_platform_entitlement_lifecycle import (
    lifecycle_case, seed, stored, audits,
)


async def revoke(c, before, **changes):
    request = EntitlementRevokeRequest(**{
        "tenant_id": before["tenant_id"],
        "entitlement_id": before["id"],
        "expected_row_version": before["row_version"],
        "reason": "Explicit administrator revocation",
        **changes,
    })
    return await c.lifecycle_service.revoke(
        actor=c.actor, request=request, trace_id="revocation-test",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    "ACTIVE", "GRACE_PERIOD", "SUSPENDED", "EXPIRED",
])
async def test_revoke_changes_only_status_version_and_timestamp(lifecycle_case, status):
    c = lifecycle_case
    before = seed(c, status=status)
    transaction = c.sync.get_transaction()
    result = await revoke(c, before)
    assert result.changed is True
    assert stored(c, before["id"]) == {
        **before, "status": "CANCELLED", "row_version": 2, "updated_at": NOW,
    }
    assert stored(c, c.free_id) == c.initial
    assert c.sync.get_transaction() is transaction
    event = audits(c)
    assert len(event) == 1
    assert event[0]["id"] == result.audit_event_id
    assert event[0]["event_type"] == "platform_module_access_revoked"
    assert event[0]["entity_id"] == before["id"]
    assert event[0]["tenant_id"] == before["tenant_id"]
    assert event[0]["user_id"] == c.actor.user_id
    assert event[0]["payload"]["action"] == "REVOKE"
    assert event[0]["payload"]["previous_status"] == status
    assert event[0]["payload"]["status"] == "CANCELLED"
    assert event[0]["payload"]["reason"] == "Explicit administrator revocation"
    await c.session.rollback()
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    "MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL",
    "PAID_OFFLINE", "PAID_AUTOMATIC",
])
async def test_revoke_preserves_source_plan_period_and_quota(lifecycle_case, source):
    c = lifecycle_case
    before = seed(
        c, source_type=source,
        plan_id=uuid4() if source.startswith("PAID_") else None,
    )
    result = await revoke(c, before)
    assert result.entitlement.source_type == source
    assert result.entitlement.plan_id == before["plan_id"]
    assert result.entitlement.valid_from == before["valid_from"]
    assert result.entitlement.valid_until == before["valid_until"]
    assert result.entitlement.quota_override == before["quota_override"]
    assert result.entitlement.reason == before["reason"]


@pytest.mark.asyncio
async def test_revoke_free_pool_keeps_the_same_single_allocation(lifecycle_case):
    c = lifecycle_case
    result = await revoke(c, c.initial)
    assert result.entitlement.id == c.free_id
    assert result.entitlement.source_type == "FREE"
    assert result.entitlement.quota_override == 10
    assert len(c.sync.execute(select(c.entitlements)).all()) == 1


@pytest.mark.asyncio
async def test_current_revoke_noop_and_stale_noop(lifecycle_case):
    c = lifecycle_case
    before = seed(c, status="CANCELLED", row_version=3)
    result = await revoke(c, before)
    assert result.changed is False
    assert result.audit_event_id is None
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    with pytest.raises(EntitlementLifecycleConflict):
        await revoke(c, before, expected_row_version=2)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resume", "suspend"])
async def test_revoked_right_cannot_be_restored_by_other_lifecycle_actions(
    lifecycle_case, operation,
):
    c = lifecycle_case
    before = seed(c)
    result = await revoke(c, before)
    cancelled = asdict(result.entitlement)
    c.sync.commit()
    c.sync.begin()
    request_type = (
        EntitlementResumeRequest if operation == "resume"
        else EntitlementSuspendRequest
    )
    request = request_type(
        cancelled["tenant_id"], cancelled["id"],
        cancelled["row_version"], "Attempted transition after revocation",
    )
    with pytest.raises(EntitlementLifecycleConflict):
        await getattr(c.lifecycle_service, operation)(
            actor=c.actor, request=request,
        )
    assert stored(c, before["id"]) == cancelled
    assert len(audits(c)) == 1


@pytest.mark.asyncio
async def test_paid_access_revocation_does_not_modify_or_refund_payment(
    lifecycle_case, paid_case,
):
    assert lifecycle_case is paid_case
    c = lifecycle_case
    activated = await activate(c)
    c.sync.commit()
    c.sync.begin()
    payment_before = dict(c.sync.execute(select(c.payment_table)).mappings().one())
    before = asdict(activated.entitlement)
    result = await revoke(c, before)
    payment_after = dict(c.sync.execute(select(c.payment_table)).mappings().one())
    assert result.entitlement.status == "CANCELLED"
    assert result.entitlement.id == activated.entitlement.id
    assert payment_after == payment_before
    assert payment_after["status"] == "paid"
    assert result.entitlement.quota_override == activated.entitlement.quota_override
    assert len(audits(c)) == 3


@pytest.mark.asyncio
async def test_expired_period_is_preserved_on_explicit_revocation(lifecycle_case):
    c = lifecycle_case
    before = seed(
        c, status="EXPIRED",
        valid_from=NOW - timedelta(days=2),
        valid_until=NOW - timedelta(seconds=1),
    )
    result = await revoke(c, before)
    assert result.entitlement.status == "CANCELLED"
    assert result.entitlement.valid_until == before["valid_until"]
    assert stored(c, c.free_id) == c.initial


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_existing_platform_superadmin_policy_is_required(lifecycle_case, role):
    c = lifecycle_case
    before = seed(c)
    c.fresh = replace(c.fresh, roles=(role,))
    with pytest.raises(SubscriptionAdminDenied):
        await revoke(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_authority_is_rechecked_after_entitlement_lock(lifecycle_case):
    c = lifecycle_case
    before = seed(c)
    original = c.lifecycle_repository.get_for_update

    async def revoked_authority(**kwargs):
        row = await original(**kwargs)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return row

    c.lifecycle_repository.get_for_update = revoked_authority
    with pytest.raises(SubscriptionAdminDenied):
        await revoke(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "authority_after_audit"])
async def test_revocation_and_real_audit_roll_back_together(lifecycle_case, failure):
    c = lifecycle_case
    before = seed(c)
    original = c.events.create_event

    async def fail(**kwargs):
        event = await original(**kwargs)
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "authority_after_audit":
            c.sync.execute(update(c.roles).values(status="revoked"))
            return event
        raise RuntimeError("private audit failure")

    c.events.create_event = AsyncMock(side_effect=fail)
    expected = {
        "audit": EntitlementLifecycleOperationError,
        "cancel": asyncio.CancelledError,
        "authority_after_audit": SubscriptionAdminDenied,
    }[failure]
    with pytest.raises(expected):
        await revoke(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_conditional_version_change_cannot_be_overwritten(lifecycle_case):
    c = lifecycle_case
    before = seed(c)
    original = c.lifecycle_repository.revoke

    async def raced(**kwargs):
        c.sync.execute(update(c.entitlements).where(
            c.entitlements.c.id == before["id"],
        ).values(row_version=before["row_version"] + 1))
        return await original(**kwargs)

    c.lifecycle_repository.revoke = raced
    with pytest.raises(EntitlementLifecycleConflict):
        await revoke(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["other_tenant", "missing"])
async def test_foreign_and_missing_entitlements_remain_unavailable(lifecycle_case, selector):
    c = lifecycle_case
    before = seed(c)
    changes = (
        {"tenant_id": c.actor.tenant_id}
        if selector == "other_tenant" else {"entitlement_id": uuid4()}
    )
    with pytest.raises(EntitlementLifecycleUnavailable):
        await revoke(c, before, **changes)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"expected_row_version": True}, {"reason": " "},
])
async def test_invalid_revocation_fails_before_sql(lifecycle_case, changes):
    c = lifecycle_case
    before = seed(c)
    executions = c.session.executions
    with pytest.raises(EntitlementLifecycleValidationError):
        await revoke(c, before, **changes)
    assert c.session.executions == executions


@pytest.mark.asyncio
async def test_version_counter_cannot_overflow(lifecycle_case):
    c = lifecycle_case
    before = seed(c, row_version=2**63 - 1)
    with pytest.raises(EntitlementLifecycleConflict):
        await revoke(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []
