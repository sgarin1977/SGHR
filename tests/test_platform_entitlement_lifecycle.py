"""Local authorized suspension and rollback; no native lock claim."""
# CON_B017_ENTITLEMENT_SUSPEND_V1
import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.dialects import postgresql

from database.repositories.platform_entitlement_lifecycle import (
    PlatformEntitlementLifecycleRepository,
)
from services.platform_entitlement_lifecycle import (
    GUARD_KEY, EntitlementSuspendRequest,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
    EntitlementLifecycleUnavailable, EntitlementLifecycleValidationError,
    PlatformEntitlementLifecycleService,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW


class LocalLifecycleRepository(PlatformEntitlementLifecycleRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


@pytest.fixture
def lifecycle_case(access_case):
    c = access_case
    c.lifecycle_repository = LocalLifecycleRepository(c.session)
    for name in ("table", "tenants", "modules", "suites", "suite_modules"):
        setattr(c.lifecycle_repository, name, getattr(c.access_repository, name))
    c.lifecycle_service = PlatformEntitlementLifecycleService(
        session=c.session, repository=c.lifecycle_repository,
        admin_policy=c.policy, events=c.events, now_provider=lambda: NOW,
    )
    return c


def seed(c, **changes):
    values = {
        **c.initial,
        "id": uuid4(),
        "source_type": "MANUAL_FREE",
        "status": "ACTIVE",
        "quota_override": 25,
        "valid_until": NOW + timedelta(days=30),
        **changes,
    }
    c.sync.execute(insert(c.entitlements).values(**values))
    c.sync.commit()
    c.sync.begin()
    return values


def stored(c, identifier):
    return dict(c.sync.execute(select(c.entitlements).where(
        c.entitlements.c.id == identifier,
    )).mappings().one())


def audits(c):
    return c.sync.execute(select(c.audits)).mappings().all()


async def suspend(c, before, **changes):
    request = EntitlementSuspendRequest(**{
        "tenant_id": before["tenant_id"],
        "entitlement_id": before["id"],
        "expected_row_version": before["row_version"],
        "reason": "Explicit administrator suspension",
        **changes,
    })
    return await c.lifecycle_service.suspend(
        actor=c.actor, request=request, trace_id="suspension-test",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ACTIVE", "GRACE_PERIOD"])
async def test_suspend_changes_only_status_version_and_timestamp(lifecycle_case, status):
    c = lifecycle_case
    before = seed(c, status=status)
    transaction = c.sync.get_transaction()
    result = await suspend(c, before)
    assert result.changed is True
    assert stored(c, before["id"]) == {
        **before, "status": "SUSPENDED", "row_version": 2, "updated_at": NOW,
    }
    assert stored(c, c.free_id) == c.initial
    assert c.sync.get_transaction() is transaction
    event = audits(c)
    assert len(event) == 1
    assert event[0]["id"] == result.audit_event_id
    assert event[0]["user_id"] == c.actor.user_id
    assert event[0]["entity_id"] == before["id"]
    assert event[0]["event_type"] == "platform_module_access_suspended"
    assert event[0]["payload"]["previous_status"] == status
    assert event[0]["payload"]["row_version"] == 2
    assert event[0]["payload"]["reason"] == "Explicit administrator suspension"
    await c.session.rollback()
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    "MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL",
    "PAID_OFFLINE", "PAID_AUTOMATIC",
])
async def test_suspension_preserves_source_plan_and_quota(lifecycle_case, source):
    c = lifecycle_case
    before = seed(
        c, source_type=source,
        plan_id=uuid4() if source.startswith("PAID_") else None,
    )
    result = await suspend(c, before)
    assert result.entitlement.source_type == source
    assert result.entitlement.plan_id == before["plan_id"]
    assert result.entitlement.quota_override == before["quota_override"]
    assert result.entitlement.valid_until == before["valid_until"]
    assert result.entitlement.reason == before["reason"]


@pytest.mark.asyncio
async def test_existing_free_pool_can_be_suspended_without_new_allocation(lifecycle_case):
    c = lifecycle_case
    result = await suspend(c, c.initial)
    assert result.entitlement.id == c.free_id
    assert result.entitlement.quota_override == 10
    assert result.entitlement.source_type == "FREE"
    assert len(c.sync.execute(select(c.entitlements)).all()) == 1


@pytest.mark.asyncio
async def test_current_noop_has_no_audit_but_stale_noop_conflicts(lifecycle_case):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED", row_version=3)
    result = await suspend(c, before)
    assert result.changed is False and result.audit_event_id is None
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    with pytest.raises(EntitlementLifecycleConflict):
        await suspend(c, before, expected_row_version=2)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["EXPIRED", "CANCELLED"])
async def test_terminal_right_is_not_reactivated_or_suspended(lifecycle_case, status):
    c = lifecycle_case
    before = seed(c, status=status)
    with pytest.raises(EntitlementLifecycleConflict):
        await suspend(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_only_existing_platform_superadmin_policy_authorizes(lifecycle_case, role):
    c = lifecycle_case
    before = seed(c)
    c.fresh = replace(c.fresh, roles=(role,))
    with pytest.raises(SubscriptionAdminDenied):
        await suspend(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_authority_is_rechecked_after_entitlement_lock(lifecycle_case):
    c = lifecycle_case
    before = seed(c)
    original = c.lifecycle_repository.get_for_update

    async def revoked(**kwargs):
        row = await original(**kwargs)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return row

    c.lifecycle_repository.get_for_update = revoked
    with pytest.raises(SubscriptionAdminDenied):
        await suspend(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"expected_row_version": True},
    {"expected_row_version": 0},
    {"reason": ""},
    {"reason": " "},
    {"entitlement_id": "not-a-uuid"},
])
async def test_invalid_request_fails_before_sql(lifecycle_case, changes):
    c = lifecycle_case
    before = seed(c)
    executions = c.session.executions
    with pytest.raises(EntitlementLifecycleValidationError):
        await suspend(c, before, **changes)
    assert c.session.executions == executions
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["other_tenant", "missing"])
async def test_foreign_and_missing_entitlements_are_safely_unavailable(lifecycle_case, selector):
    c = lifecycle_case
    before = seed(c)
    changes = (
        {"tenant_id": c.actor.tenant_id}
        if selector == "other_tenant" else {"entitlement_id": uuid4()}
    )
    with pytest.raises(EntitlementLifecycleUnavailable):
        await suspend(c, before, **changes)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "authority_after_audit"])
async def test_change_and_real_audit_roll_back_together(lifecycle_case, failure):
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
        await suspend(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_version_counter_cannot_overflow(lifecycle_case):
    c = lifecycle_case
    before = seed(c, row_version=2**63 - 1)
    with pytest.raises(EntitlementLifecycleConflict):
        await suspend(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == []


def test_native_lookup_has_tenant_module_identity_and_row_lock(lifecycle_case):
    c = lifecycle_case
    repository = PlatformEntitlementLifecycleRepository(c.session)
    statement = repository.entitlement_for_update_statement(
        tenant_id=c.target, entitlement_id=uuid4(), module_id=c.module,
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "module_entitlements.tenant_id =" in sql
    assert "module_entitlements.id =" in sql
    assert "module_entitlements.module_id =" in sql
    assert "module_entitlements.module_code =" in sql
    assert "FOR UPDATE" in sql
