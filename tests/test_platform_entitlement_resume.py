"""Local resumption, time boundaries and rollback; no native race claim."""
# CON_B017_ENTITLEMENT_RESUME_V1
import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from services.platform_entitlement_lifecycle import (
    GUARD_KEY,
    EntitlementResumeRequest, EntitlementSuspendRequest,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
    EntitlementLifecycleUnavailable, EntitlementLifecycleValidationError,
    PlatformEntitlementLifecycleService,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_entitlement_lifecycle import (
    lifecycle_case, seed, stored, audits,
)


def resuming_service(c, *, grace=0, clock=None):
    return PlatformEntitlementLifecycleService(
        session=c.session, repository=c.lifecycle_repository,
        admin_policy=c.policy, events=c.events,
        now_provider=clock or (lambda: NOW),
        grace_period_seconds=grace,
    )


async def resume(c, before, *, service=None, **changes):
    request = EntitlementResumeRequest(**{
        "tenant_id": before["tenant_id"],
        "entitlement_id": before["id"],
        "expected_row_version": before["row_version"],
        "reason": "Explicit administrator resumption",
        **changes,
    })
    return await (service or c.lifecycle_service).resume(
        actor=c.actor, request=request, trace_id="resumption-test",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    "MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL",
    "PAID_OFFLINE", "PAID_AUTOMATIC",
])
@pytest.mark.parametrize("quota", [25, None])
async def test_resume_preserves_identity_period_source_plan_and_quota(
    lifecycle_case, source, quota,
):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED", source_type=source, quota_override=quota)
    transaction = c.sync.get_transaction()
    result = await resume(c, before)
    assert result.changed is True
    assert stored(c, before["id"]) == {
        **before, "status": "ACTIVE", "row_version": 2, "updated_at": NOW,
    }
    assert stored(c, c.free_id) == c.initial
    assert c.sync.get_transaction() is transaction
    event = audits(c)
    assert len(event) == 1
    assert event[0]["id"] == result.audit_event_id
    assert event[0]["event_type"] == "platform_module_access_resumed"
    assert event[0]["user_id"] == c.actor.user_id
    assert event[0]["entity_id"] == before["id"]
    assert event[0]["payload"]["action"] == "RESUME"
    assert event[0]["payload"]["previous_status"] == "SUSPENDED"
    assert event[0]["payload"]["status"] == "ACTIVE"
    assert event[0]["payload"]["grace_period_seconds"] == 0
    await c.session.rollback()
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_free_pool_resumes_as_free_without_reallocation(lifecycle_case):
    c = lifecycle_case
    before = {**c.initial, "status": "SUSPENDED", "row_version": 2}
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == c.free_id,
    ).values(status="SUSPENDED", row_version=2))
    c.sync.commit()
    c.sync.begin()
    result = await resume(c, before)
    assert result.entitlement.id == c.free_id
    assert result.entitlement.status == "FREE"
    assert result.entitlement.source_type == "FREE"
    assert result.entitlement.quota_override == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("offset,grace,target", [
    (None, 0, "ACTIVE"),
    (1, 0, "ACTIVE"),
    (0, 0, None),
    (0, 60, "GRACE_PERIOD"),
    (-1, 60, "GRACE_PERIOD"),
    (-59, 60, "GRACE_PERIOD"),
    (-60, 60, None),
])
async def test_existing_expiry_and_grace_boundaries_are_preserved(
    lifecycle_case, offset, grace, target,
):
    c = lifecycle_case
    before = seed(
        c, status="SUSPENDED",
        valid_from=NOW - timedelta(days=2),
        valid_until=None if offset is None else NOW + timedelta(seconds=offset),
    )
    selected_service = resuming_service(c, grace=grace)
    if target is None:
        with pytest.raises(EntitlementLifecycleConflict):
            await resume(c, before, service=selected_service)
        assert stored(c, before["id"]) == before
        assert audits(c) == []
    else:
        result = await resume(c, before, service=selected_service)
        assert result.entitlement.status == target
        assert result.entitlement.valid_until == before["valid_until"]
        assert result.entitlement.quota_override == before["quota_override"]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
async def test_expired_resumption_does_not_extend_period_or_select_free_pool(
    lifecycle_case, policy,
):
    c = lifecycle_case
    before = seed(
        c, status="SUSPENDED",
        valid_from=NOW - timedelta(days=2),
        valid_until=NOW - timedelta(seconds=1),
        post_expiry_policy=policy,
    )
    with pytest.raises(EntitlementLifecycleConflict):
        await resume(c, before)
    assert stored(c, before["id"]) == before
    assert stored(c, c.free_id) == c.initial
    assert audits(c) == []


@pytest.mark.asyncio
async def test_resumption_does_not_move_a_future_start_date(lifecycle_case):
    c = lifecycle_case
    before = seed(
        c, status="SUSPENDED",
        valid_from=NOW + timedelta(days=1),
        valid_until=NOW + timedelta(days=2),
    )
    result = await resume(c, before)
    assert result.entitlement.valid_from == before["valid_from"]
    assert result.entitlement.valid_until == before["valid_until"]


@pytest.mark.asyncio
async def test_current_resume_noop_and_stale_noop(lifecycle_case):
    c = lifecycle_case
    before = seed(c, status="ACTIVE", row_version=3)
    result = await resume(c, before)
    assert result.changed is False and result.audit_event_id is None
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    with pytest.raises(EntitlementLifecycleConflict):
        await resume(c, before, expected_row_version=2)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["EXPIRED", "CANCELLED"])
async def test_resume_cannot_restore_a_terminal_right(lifecycle_case, status):
    c = lifecycle_case
    before = seed(c, status=status)
    with pytest.raises(EntitlementLifecycleConflict):
        await resume(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_existing_platform_superadmin_authority_is_required(lifecycle_case, role):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED")
    c.fresh = replace(c.fresh, roles=(role,))
    with pytest.raises(SubscriptionAdminDenied):
        await resume(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_authority_is_rechecked_after_lock_wait(lifecycle_case):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED")
    original = c.lifecycle_repository.get_for_update

    async def revoked(**kwargs):
        row = await original(**kwargs)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return row

    c.lifecycle_repository.get_for_update = revoked
    with pytest.raises(SubscriptionAdminDenied):
        await resume(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "authority_after_audit"])
async def test_resumption_and_real_audit_roll_back_together(lifecycle_case, failure):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED")
    original = c.events.create_event

    async def fail(**kwargs):
        event = await original(**kwargs)
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "authority_after_audit":
            c.sync.execute(update(c.roles).values(status="revoked"))
            return event
        raise RuntimeError("private audit detail")

    c.events.create_event = AsyncMock(side_effect=fail)
    expected = {
        "audit": EntitlementLifecycleOperationError,
        "cancel": asyncio.CancelledError,
        "authority_after_audit": SubscriptionAdminDenied,
    }[failure]
    with pytest.raises(expected):
        await resume(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_expiry_reached_during_audit_cannot_complete_resumption(lifecycle_case):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED", valid_until=NOW + timedelta(seconds=1))
    clock = [NOW]
    selected_service = resuming_service(c, clock=lambda: clock[0])
    original = c.events.create_event

    async def boundary(**kwargs):
        result = await original(**kwargs)
        clock[0] = NOW + timedelta(seconds=1)
        return result

    c.events.create_event = AsyncMock(side_effect=boundary)
    with pytest.raises(EntitlementLifecycleConflict):
        await resume(c, before, service=selected_service)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_request_type_cannot_switch_the_requested_operation(lifecycle_case):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED")
    request = EntitlementSuspendRequest(
        before["tenant_id"], before["id"], before["row_version"], "Wrong DTO",
    )
    executions = c.session.executions
    with pytest.raises(EntitlementLifecycleValidationError):
        await c.lifecycle_service.resume(actor=c.actor, request=request)
    assert c.session.executions == executions


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["other_tenant", "missing"])
async def test_resume_keeps_exact_tenant_and_entitlement_scope(lifecycle_case, selector):
    from uuid import uuid4

    c = lifecycle_case
    before = seed(c, status="SUSPENDED")
    changes = (
        {"tenant_id": c.actor.tenant_id}
        if selector == "other_tenant" else {"entitlement_id": uuid4()}
    )
    with pytest.raises(EntitlementLifecycleUnavailable):
        await resume(c, before, **changes)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.parametrize("grace", [True, -1, 1.5, 10**100])
def test_grace_is_strict_server_configuration(lifecycle_case, grace):
    with pytest.raises(ValueError):
        resuming_service(lifecycle_case, grace=grace)
