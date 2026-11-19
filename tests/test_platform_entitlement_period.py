"""Local period changes and payment preservation; no native race claim."""
# CON_B017_ENTITLEMENT_PERIOD_V1
import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from database.repositories.platform_entitlement_period import (
    PlatformEntitlementPeriodRepository,
)
from services.platform_entitlement_lifecycle import (
    GUARD_KEY,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
    EntitlementLifecycleUnavailable, EntitlementLifecycleValidationError,
)
from services.platform_entitlement_period import (
    EntitlementPeriodRequest, PlatformEntitlementPeriodService,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_bank_transfer import bank_case
from test_platform_paid_module_activation import paid_case, activate
from test_platform_entitlement_lifecycle import (
    lifecycle_case, seed, stored, audits,
)


class LocalPeriodRepository(PlatformEntitlementPeriodRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


def period_service(c, *, grace=0, clock=None):
    return PlatformEntitlementPeriodService(
        session=c.session, repository=c.period_repository,
        admin_policy=c.policy, events=c.events,
        now_provider=clock or (lambda: NOW),
        grace_period_seconds=grace,
    )


@pytest.fixture
def period_case(lifecycle_case):
    c = lifecycle_case
    c.period_repository = LocalPeriodRepository(c.session)
    for name in ("table", "tenants", "modules", "suites", "suite_modules"):
        setattr(c.period_repository, name, getattr(c.lifecycle_repository, name))
    c.period_service = period_service(c)
    return c


async def change(c, before, end, *, service=None, **changes):
    request = EntitlementPeriodRequest(**{
        "tenant_id": before["tenant_id"],
        "entitlement_id": before["id"],
        "expected_row_version": before["row_version"],
        "valid_until": end,
        "reason": "Explicit administrator period change",
        **changes,
    })
    return await (service or c.period_service).change_period(
        actor=c.actor, request=request, trace_id="period-test",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("days,action", [(60, "EXTEND"), (15, "SHORTEN")])
@pytest.mark.parametrize("quota", [25, None])
async def test_period_changes_preserve_all_other_business_fields(period_case, days, action, quota):
    c = period_case
    before = seed(c, quota_override=quota)
    end = NOW + timedelta(days=days)
    transaction = c.sync.get_transaction()
    result = await change(c, before, end)
    assert result.changed is True
    assert stored(c, before["id"]) == {
        **before, "valid_until": end, "row_version": 2, "updated_at": NOW,
    }
    assert stored(c, c.free_id) == c.initial
    assert c.sync.get_transaction() is transaction
    event = audits(c)
    assert len(event) == 1
    assert event[0]["id"] == result.audit_event_id
    assert event[0]["payload"]["action"] == action
    assert event[0]["payload"]["previous_valid_until"] == before["valid_until"].isoformat()
    assert event[0]["payload"]["valid_until"] == end.isoformat()
    assert event[0]["payload"]["quota_override"] == quota
    await c.session.rollback()
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_explicit_open_ended_extension_and_finite_shortening(period_case):
    c = period_case
    before = seed(c)
    extended = await change(c, before, None)
    assert extended.entitlement.valid_until is None
    assert audits(c)[0]["payload"]["action"] == "EXTEND"
    c.sync.commit()
    c.sync.begin()
    current = asdict(extended.entitlement)
    shortened = await change(c, current, NOW + timedelta(days=10))
    assert shortened.entitlement.id == before["id"]
    assert shortened.entitlement.quota_override == before["quota_override"]
    assert audits(c)[-1]["payload"]["action"] == "SHORTEN"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SUSPENDED", "EXPIRED", "GRACE_PERIOD"])
async def test_extension_respects_suspension_and_restores_a_valid_period(period_case, status):
    c = period_case
    before = seed(
        c, status=status,
        valid_from=NOW - timedelta(days=2),
        valid_until=NOW - timedelta(seconds=1),
    )
    result = await change(c, before, NOW + timedelta(days=30))
    assert result.entitlement.status == ("SUSPENDED" if status == "SUSPENDED" else "ACTIVE")
    assert result.entitlement.id == before["id"]
    assert result.entitlement.quota_override == before["quota_override"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,grace,target", [
    ("ACTIVE", 0, "EXPIRED"),
    ("ACTIVE", 60, "GRACE_PERIOD"),
    ("SUSPENDED", 0, "SUSPENDED"),
    ("SUSPENDED", 60, "SUSPENDED"),
])
async def test_shortening_to_current_boundary_uses_existing_time_rules(
    period_case, status, grace, target,
):
    c = period_case
    before = seed(c, status=status, valid_from=NOW - timedelta(days=2))
    result = await change(c, before, NOW, service=period_service(c, grace=grace))
    assert result.entitlement.status == target
    assert result.entitlement.valid_from == before["valid_from"]
    assert result.entitlement.quota_override == before["quota_override"]


@pytest.mark.asyncio
async def test_free_pool_keeps_same_identity_and_ten_units(period_case):
    c = period_case
    result = await change(c, c.initial, NOW + timedelta(days=30))
    assert result.entitlement.id == c.free_id
    assert result.entitlement.source_type == "FREE"
    assert result.entitlement.status == "FREE"
    assert result.entitlement.quota_override == 10
    assert len(c.sync.execute(select(c.entitlements)).all()) == 1


@pytest.mark.asyncio
async def test_current_noop_with_timezone_offset_and_stale_noop(period_case):
    c = period_case
    before = seed(c, row_version=3)
    same = before["valid_until"].astimezone(timezone(timedelta(hours=2)))
    result = await change(c, before, same)
    assert result.changed is False and result.audit_event_id is None
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    with pytest.raises(EntitlementLifecycleConflict):
        await change(c, before, same, expected_row_version=2)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_cancelled_right_cannot_be_extended_or_restored(period_case):
    c = period_case
    before = seed(c, status="CANCELLED")
    with pytest.raises(EntitlementLifecycleConflict):
        await change(c, before, NOW + timedelta(days=60))
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_paid_extension_preserves_original_payment_fact(period_case, paid_case):
    assert period_case is paid_case
    c = period_case
    activated = await activate(c)
    c.sync.commit()
    c.sync.begin()
    before = asdict(activated.entitlement)
    original_payment = dict(c.sync.execute(select(c.payment_table)).mappings().one())
    result = await change(c, before, NOW + timedelta(days=60))
    assert result.entitlement.id == before["id"]
    assert result.entitlement.plan_id == before["plan_id"]
    assert result.entitlement.quota_override == before["quota_override"]
    assert dict(c.sync.execute(select(c.payment_table)).mappings().one()) == original_payment
    assert len(audits(c)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_existing_platform_superadmin_authority_is_required(period_case, role):
    c = period_case
    before = seed(c)
    c.fresh = replace(c.fresh, roles=(role,))
    with pytest.raises(SubscriptionAdminDenied):
        await change(c, before, NOW + timedelta(days=60))
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_authority_is_rechecked_after_lock_wait(period_case):
    c = period_case
    before = seed(c)
    original = c.period_repository.get_for_update

    async def revoked(**kwargs):
        row = await original(**kwargs)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return row

    c.period_repository.get_for_update = revoked
    with pytest.raises(SubscriptionAdminDenied):
        await change(c, before, NOW + timedelta(days=60))
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "authority_after_audit"])
async def test_period_and_audit_roll_back_together(period_case, failure):
    c = period_case
    before = seed(c)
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
        await change(c, before, NOW + timedelta(days=60))
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_conditional_version_change_is_not_overwritten(period_case):
    c = period_case
    before = seed(c)
    original = c.period_repository.change_period

    async def raced(**kwargs):
        c.sync.execute(update(c.entitlements).where(
            c.entitlements.c.id == before["id"],
        ).values(row_version=2))
        return await original(**kwargs)

    c.period_repository.change_period = raced
    with pytest.raises(EntitlementLifecycleConflict):
        await change(c, before, NOW + timedelta(days=60))
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [datetime(2026, 12, 1), "2026-12-01", True])
async def test_invalid_end_type_is_rejected_before_sql(period_case, end):
    c = period_case
    before = seed(c)
    executions = c.session.executions
    with pytest.raises(EntitlementLifecycleValidationError):
        await change(c, before, end)
    assert c.session.executions == executions


@pytest.mark.asyncio
async def test_end_must_follow_unchanged_start(period_case):
    c = period_case
    before = seed(c)
    with pytest.raises(EntitlementLifecycleValidationError):
        await change(c, before, before["valid_from"])
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["other_tenant", "missing"])
async def test_foreign_and_missing_rights_are_unavailable(period_case, selector):
    c = period_case
    before = seed(c)
    changes = (
        {"tenant_id": c.actor.tenant_id}
        if selector == "other_tenant" else {"entitlement_id": uuid4()}
    )
    with pytest.raises(EntitlementLifecycleUnavailable):
        await change(c, before, NOW + timedelta(days=60), **changes)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_late_expiry_boundary_aborts_instead_of_saving_wrong_status(period_case):
    c = period_case
    before = seed(c)
    clock = [NOW]
    selected_service = period_service(c, clock=lambda: clock[0])
    original = c.events.create_event

    async def boundary(**kwargs):
        result = await original(**kwargs)
        clock[0] = NOW + timedelta(seconds=1)
        return result

    c.events.create_event = AsyncMock(side_effect=boundary)
    with pytest.raises(EntitlementLifecycleConflict):
        await change(c, before, NOW + timedelta(seconds=1), service=selected_service)
    assert stored(c, before["id"]) == before
    assert audits(c) == []
