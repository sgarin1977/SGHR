"""Local window/SQL contracts; no native race or runtime activation claim."""
# CON_B009_NON_FREE_WINDOW_GUARD_20261118_V1
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.dialects import postgresql

from database.repositories.platform_manual_module_access import (
    EntitlementWindowConflict,
    PlatformManualModuleAccessRepository,
)
from database.repositories.platform_subscription_admin import (
    SubscriptionAdminStorageError,
)
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW


def existing(c, **changes):
    values = {
        **c.initial,
        "id": uuid4(),
        "source_type": "MANUAL_FREE",
        "status": "ACTIVE",
        "quota_override": 25,
        "valid_from": NOW,
        "valid_until": NOW + timedelta(hours=2),
        "reason": "Existing explicit non-FREE context",
    }
    values.update(changes)
    c.sync.execute(insert(c.entitlements).values(**values))
    c.sync.commit()
    c.sync.begin()
    return values


async def guard(c, **changes):
    values = dict(
        tenant_id=c.target,
        module_id=c.module,
        valid_from=NOW,
        valid_until=NOW + timedelta(hours=1),
        as_of=NOW,
        grace_period_seconds=0,
    )
    values.update(changes)
    return await c.access_repository.assert_non_free_window_available(**values)


def state(c):
    return [
        dict(row) for row in c.sync.execute(
            select(c.entitlements).order_by(c.entitlements.c.id)
        ).mappings().all()
    ]


@pytest.mark.asyncio
async def test_initial_free_does_not_block_non_free_and_guard_only_reads(access_case):
    c = access_case
    before = state(c)
    transaction = c.sync.get_transaction()
    index = len(c.session.statements)

    assert await guard(c) is True

    assert c.sync.get_transaction() is transaction
    assert state(c) == before
    statements = c.session.statements[index:]
    assert len(statements) == 2
    assert all(statement.is_select for statement in statements)

    tenant_sql, entitlement_sql = [
        str(statement.compile(dialect=postgresql.dialect()))
        for statement in statements
    ]
    assert "FOR UPDATE" in tenant_sql
    assert "tenants" in tenant_sql
    assert "FOR UPDATE" in entitlement_sql
    assert "module_entitlements" in entitlement_sql
    assert "module_entitlements.tenant_id =" in entitlement_sql
    assert "module_entitlements.module_code =" in entitlement_sql
    assert "module_entitlements.source_type !=" in entitlement_sql

    # No commit or rollback is owned by this repository method.
    assert c.session.rollbacks == 0
    c.sync.rollback()
    assert state(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end,conflict", [
    (-3600, 3600, True),
    (0, 7200, True),
    (3600, 10800, True),
    (7200, 10800, False),
    (10800, 14400, False),
    (-7200, -3600, False),
])
async def test_half_open_windows_and_past_only_overlap(
    access_case, start, end, conflict,
):
    c = access_case
    existing(c)
    before = state(c)
    parameters = dict(
        valid_from=NOW + timedelta(seconds=start),
        valid_until=NOW + timedelta(seconds=end),
    )
    if conflict:
        with pytest.raises(EntitlementWindowConflict):
            await guard(c, **parameters)
    else:
        assert await guard(c, **parameters) is True
    assert state(c) == before


@pytest.mark.asyncio
async def test_future_non_free_period_is_reserved(access_case):
    c = access_case
    existing(
        c, valid_from=NOW + timedelta(days=2),
        valid_until=NOW + timedelta(days=3),
    )
    with pytest.raises(EntitlementWindowConflict):
        await guard(c, valid_until=None)
    assert await guard(
        c, valid_until=NOW + timedelta(days=2),
    ) is True


@pytest.mark.asyncio
async def test_open_ended_existing_period_blocks_later_activation(access_case):
    c = access_case
    existing(c, valid_until=None)
    with pytest.raises(EntitlementWindowConflict):
        await guard(
            c,
            valid_from=NOW + timedelta(days=100),
            valid_until=None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SUSPENDED", "CANCELLED", "EXPIRED"])
async def test_inactive_historical_records_do_not_reserve_a_window(access_case, status):
    c = access_case
    existing(c, status=status)
    assert await guard(c) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ACTIVE", "GRACE_PERIOD"])
async def test_grace_is_part_of_the_usable_non_free_window(access_case, status):
    c = access_case
    existing(
        c,
        status=status,
        valid_from=NOW - timedelta(days=1),
        valid_until=NOW - timedelta(seconds=10),
    )

    with pytest.raises(EntitlementWindowConflict):
        await guard(c, grace_period_seconds=60)

    assert await guard(
        c, grace_period_seconds=60,
        valid_from=NOW + timedelta(seconds=50),
    ) is True


@pytest.mark.asyncio
async def test_worker_delay_does_not_reserve_already_ended_access(access_case):
    c = access_case
    existing(
        c, status="ACTIVE",
        valid_from=NOW - timedelta(days=2),
        valid_until=NOW - timedelta(days=1),
    )
    assert await guard(c) is True


@pytest.mark.asyncio
async def test_self_exclusion_does_not_exclude_another_entitlement(access_case):
    c = access_case
    own = existing(c)
    assert await guard(c, exclude_id=own["id"]) is True

    existing(c)
    with pytest.raises(EntitlementWindowConflict):
        await guard(c, exclude_id=own["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"tenant": "other"},
    {"module_code": "OTHER"},
])
async def test_other_organization_or_module_does_not_block(access_case, changes):
    c = access_case
    changes = dict(changes)
    if changes.pop("tenant", None):
        changes["tenant_id"] = c.actor.tenant_id
    existing(c, **changes)
    assert await guard(c) is True


@pytest.mark.asyncio
async def test_wrong_physical_module_is_not_silently_ignored(access_case):
    c = access_case
    existing(c, module_id=uuid4())
    with pytest.raises(ValueError, match="context differs"):
        await guard(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"tenant_id": "not-a-uuid"},
    {"module_id": "not-a-uuid"},
    {"exclude_id": "not-a-uuid"},
    {"valid_from": NOW.replace(tzinfo=None)},
    {"valid_until": NOW},
    {"as_of": NOW.replace(tzinfo=None)},
    {"grace_period_seconds": True},
    {"grace_period_seconds": -1},
    {"grace_period_seconds": 10**100},
])
async def test_invalid_guard_parameters_fail_before_sql(access_case, changes):
    c = access_case
    before = c.session.executions
    with pytest.raises(ValueError):
        await guard(c, **changes)
    assert c.session.executions == before


@pytest.mark.asyncio
async def test_guard_rejects_transaction_change_during_parent_lock(access_case):
    c = access_case
    original = c.access_repository.lock_target

    async def changed(**values):
        result = await original(**values)
        c.sync.commit()
        c.sync.begin()
        return result

    c.access_repository.lock_target = AsyncMock(side_effect=changed)
    with pytest.raises(ValueError, match="transaction changed"):
        await guard(c)


@pytest.mark.asyncio
async def test_production_guard_has_no_sqlite_fallback(access_case):
    c = access_case
    repository = PlatformManualModuleAccessRepository(c.session)
    before = c.session.executions

    with pytest.raises(SubscriptionAdminStorageError):
        await repository.assert_non_free_window_available(
            tenant_id=c.target, module_id=c.module,
            valid_from=NOW, valid_until=None,
            as_of=NOW, grace_period_seconds=0,
        )
    assert c.session.executions == before
