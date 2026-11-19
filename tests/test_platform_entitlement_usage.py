"""Local one-entitlement usage reads; no native or automatic-selection claims."""
# CON_B009_ENTITLEMENT_USAGE_READ_V1
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import BigInteger, Column, MetaData, Table, Text, Uuid, insert, select, update
from sqlalchemy.dialects import postgresql

from services.platform_entitlement_usage import EntitlementUsageNotFound
from services.platform_module_entitlements import (
    EntitlementReadDenied, EntitlementReadOperationError,
)
from services.construction.construction_subscription_read_policy import (
    build_construction_module_entitlement_reader,
)
from test_platform_module_entitlements import entitlement_case, record, seed, NOW
from test_platform_module_usage_repository import usage_case
from test_platform_initial_free_usage import counter_case, ledger_row
from test_platform_subscription_read_permissions import context, assignment


@pytest.fixture
def usage_read_case(counter_case):
    c = counter_case
    metadata = MetaData()
    plans = Table(
        "usage_read_plans", metadata,
        Column("id", Uuid, primary_key=True),
        Column("module_code", Text, nullable=False),
        Column("quota_mode", Text, nullable=False),
        Column("quota_limit", BigInteger),
    )
    metadata.create_all(c.sync.get_bind())
    c.sync.execute(insert(plans), [
        {"id": c.plan, "module_code": "CONSTRUCTION", "quota_mode": "LIMITED", "quota_limit": 6},
        {"id": c.other_plan, "module_code": "OTHER", "quota_mode": "LIMITED", "quota_limit": 7},
    ])
    c.sync.commit()
    c.sync.begin()
    c.full_plans = plans
    c.counter_repository.plan_table = plans
    c.counter_repository.lookup_entitlement_usage = AsyncMock(
        wraps=c.counter_repository.lookup_entitlement_usage,
    )
    return c


async def read(c, identifier=UUID(int=3)):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.counter_reader.read_usage_for_actor(
        actor=c.actor, module_code="CONSTRUCTION", entitlement_id=identifier,
    )


def add_rows(c, *values):
    if values:
        c.sync.execute(insert(c.usage_table), list(values))
    c.sync.commit()
    c.sync.begin()


@pytest.mark.asyncio
async def test_selected_usage_is_shared_across_actors_and_unit_types(usage_read_case):
    c = usage_read_case
    older = ledger_row(c, entitlement_id=UUID(int=3))
    older["counted_at"] = NOW - timedelta(days=3)
    add_rows(
        c, older,
        ledger_row(c, entitlement_id=UUID(int=3), actor=c.other_actor, audit=c.other_audit),
        ledger_row(c, entitlement_id=UUID(int=3), unit_type="CHANGE_ORDER"),
        ledger_row(c, entitlement_id=UUID(int=1)),
        ledger_row(c, entitlement_id=UUID(int=2), tenant_id=c.foreign_tenant, audit=c.foreign_audit),
    )
    before = c.sync.execute(select(c.usage_table)).all()
    transaction = c.sync.get_transaction()
    result = await read(c)
    assert result.entitlement.id == UUID(int=3)
    assert result.tenant_id == c.actor.tenant_id
    assert result.user_id == c.actor.user_id
    assert result.limits.quota_mode == "LIMITED"
    assert result.limits.quota_limit == 6
    assert result.limits.used_quantity == 3
    assert result.limits.remaining == 3
    assert result.limits.within_period is True
    assert c.sync.execute(select(c.usage_table)).all() == before
    assert c.sync.get_transaction() is transaction
    assert c.session.rollbacks == 0


@pytest.mark.asyncio
async def test_explicit_override_takes_precedence_over_plan_limit(usage_read_case):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(quota_override=2))
    c.sync.commit()
    add_rows(
        c, ledger_row(c, entitlement_id=UUID(int=3)),
        ledger_row(c, entitlement_id=UUID(int=3)),
    )
    result = await read(c)
    assert result.limits.quota_limit == 2
    assert result.limits.remaining == 0
    assert result.limits.quota_exhausted is True


@pytest.mark.asyncio
async def test_attached_unlimited_plan_preserves_actual_usage(usage_read_case):
    c = usage_read_case
    c.sync.execute(update(c.full_plans).where(c.full_plans.c.id == c.plan).values(
        quota_mode="UNLIMITED", quota_limit=None,
    ))
    c.sync.commit()
    add_rows(c, ledger_row(c, entitlement_id=UUID(int=3)))
    result = await read(c)
    assert result.limits.quota_mode == "UNLIMITED"
    assert result.limits.quota_limit is None and result.limits.remaining is None
    assert result.limits.used_quantity == 1
    assert result.limits.quota_exhausted is False


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL"])
async def test_non_plan_manual_unlimited_contract_is_preserved(usage_read_case, source):
    c = usage_read_case
    seed(c, record(c, 4, source_type=source, plan_id=None, quota_override=None))
    result = await read(c, UUID(int=4))
    assert result.limits.quota_mode == "UNLIMITED"
    assert result.limits.remaining is None


@pytest.mark.asyncio
async def test_unknown_planless_paid_quota_does_not_become_unlimited(usage_read_case):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(plan_id=None))
    c.sync.commit()
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["EXPIRED", "SUSPENDED", "CANCELLED"])
async def test_stored_lifecycle_and_historical_usage_remain_readable(usage_read_case, status):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        status=status, valid_until=NOW,
    ))
    c.sync.commit()
    add_rows(c, ledger_row(c, entitlement_id=UUID(int=3)))
    result = await read(c)
    assert result.entitlement.status == status
    assert result.limits.period_ended is True
    assert result.limits.within_period is False
    assert result.limits.used_quantity == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", [UUID(int=2), uuid4()])
async def test_foreign_and_missing_entitlements_are_identically_unavailable(usage_read_case, identifier):
    c = usage_read_case
    with pytest.raises(EntitlementUsageNotFound, match="^Entitlement is unavailable.$"):
        await read(c, identifier)


@pytest.mark.asyncio
async def test_admin_requires_current_explicit_read_permission(usage_read_case):
    c = usage_read_case
    c.access = context(c.actor, "ADMIN")
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    c.counter_repository.lookup_entitlement_usage.assert_not_awaited()
    c.assignments = (assignment(c.actor),)
    result = await read(c)
    assert result.entitlement.id == UUID(int=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission"])
async def test_current_authority_is_rechecked_after_lookup(usage_read_case, failure):
    c = usage_read_case
    original = c.counter_repository.lookup_entitlement_usage

    async def changed(**values):
        row = await original(**values)
        if failure == "membership":
            c.member = False
        else:
            c.access = context(c.actor, None)
        return row

    c.counter_repository.lookup_entitlement_usage = AsyncMock(side_effect=changed)
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, True, 1.0, Decimal("NaN"), Decimal("1.5")])
async def test_invalid_ledger_aggregate_fails_closed(usage_read_case, value):
    c = usage_read_case
    original = c.counter_repository.lookup_entitlement_usage

    async def changed(**values):
        row = dict(await original(**values))
        row["used_quantity"] = value
        return row

    c.counter_repository.lookup_entitlement_usage = AsyncMock(side_effect=changed)
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
async def test_postgresql_integral_numeric_sum_is_kept_exact(usage_read_case):
    c = usage_read_case
    original = c.counter_repository.lookup_entitlement_usage

    async def changed(**values):
        row = dict(await original(**values))
        row["used_quantity"] = Decimal("3")
        return row

    c.counter_repository.lookup_entitlement_usage = AsyncMock(side_effect=changed)
    result = await read(c)
    assert type(result.limits.used_quantity) is int
    assert result.limits.used_quantity == 3 and result.limits.remaining == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("plan_quota_mode", "AUTO"),
    ("plan_quota_limit", None),
    ("plan_quota_limit", True),
    ("plan_module_code", "OTHER"),
])
async def test_corrupt_attached_plan_does_not_silently_change_quota(usage_read_case, field, value):
    c = usage_read_case
    original = c.counter_repository.lookup_entitlement_usage

    async def changed(**values):
        row = dict(await original(**values))
        row[field] = value
        return row

    c.counter_repository.lookup_entitlement_usage = AsyncMock(side_effect=changed)
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
@pytest.mark.parametrize(("grace", "priority"), [(0, 2), (60, 1)])
async def test_effective_candidates_include_grace_and_only_current_tenant(
    usage_read_case, grace, priority,
):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        valid_until=NOW - timedelta(seconds=1),
    ))
    seed(
        c,
        record(c, 4, valid_from=NOW + timedelta(hours=1)),
        record(c, 5, status="EXPIRED", valid_from=NOW - timedelta(days=3),
               valid_until=NOW - timedelta(days=2)),
        record(c, 6, tenant_id=c.foreign_tenant),
    )
    add_rows(
        c,
        ledger_row(c, entitlement_id=UUID(int=1)),
        ledger_row(c, entitlement_id=UUID(int=3)),
        ledger_row(c, entitlement_id=UUID(int=2), tenant_id=c.foreign_tenant,
                   audit=c.foreign_audit),
    )
    transaction = c.sync.get_transaction()
    result = await c.counter_repository.lookup_effective_usage_candidates(
        tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
        as_of=NOW, grace_period_seconds=grace,
    )
    assert [(row["id"].int, row["billing_priority"], row["used_quantity"])
            for row in result] == [(1, 0, 1), (3, priority, 1), (5, 2, 0)]
    assert c.sync.get_transaction() is transaction


@pytest.mark.asyncio
async def test_effective_candidates_order_future_rights_by_earliest_start(usage_read_case):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        valid_from=NOW + timedelta(hours=5),
    ))
    seed(
        c,
        record(c, 4, valid_from=NOW + timedelta(hours=1)),
        record(c, 5, valid_from=NOW + timedelta(hours=2)),
    )
    result = await c.counter_repository.lookup_effective_usage_candidates(
        tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
        as_of=NOW, grace_period_seconds=0,
    )
    assert [(row["id"].int, row["billing_priority"])
            for row in result] == [(1, 0), (4, 3), (5, 3)]


@pytest.mark.asyncio
async def test_lookup_sql_scopes_the_sum_without_actor_or_time_reset(usage_read_case):
    c = usage_read_case
    c.session.statements.clear()
    await c.counter_repository.lookup_entitlement_usage(
        tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
        entitlement_id=UUID(int=3),
    )
    assert len(c.session.statements) == 1
    sql = str(c.session.statements[0].compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    ))
    assert "sum(module_usage.quantity)" in sql
    assert "module_usage.tenant_id = module_entitlements.tenant_id" in sql
    assert "module_usage.module_code = module_entitlements.module_code" in sql
    assert "module_usage.entitlement_id = module_entitlements.id" in sql
    assert "module_entitlements.id =" in sql
    assert "module_usage.actor_user_id" not in sql
    assert "module_usage.counted_at" not in sql
    assert "FOR UPDATE" not in sql and "FOR SHARE" not in sql


def test_existing_factory_exposes_usage_read_without_opening_connections(usage_read_case):
    c = usage_read_case
    before = c.session.executions
    reader = build_construction_module_entitlement_reader(c.session)
    assert callable(reader.read_usage_for_actor)
    assert callable(reader.repository.lookup_entitlement_usage)
    assert c.session.executions == before
