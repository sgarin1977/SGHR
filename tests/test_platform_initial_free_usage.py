"""Authorized local counter reads; no runtime database or native acceptance."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.dialects import postgresql

from database.repositories.platform_module_entitlements import (
    PlatformModuleEntitlementRepository,
)
from database.repositories.white_label import WhiteLabelRepository
from services.api_identity import ApiIdentityAccessError
from services.construction.construction_subscription_read_policy import (
    ConstructionSubscriptionReadAuthorizer,
    build_construction_module_entitlement_reader,
)
from services.platform_module_entitlements import (
    PlatformModuleEntitlementReader,
    EntitlementReadDenied, EntitlementReadOperationError,
)
from test_platform_module_usage_repository import usage_case, acquire, append
from test_platform_module_entitlements import entitlement_case, record, BINDING, NOW
from test_platform_subscription_read_permissions import context, assignment


@pytest.fixture
def counter_case(usage_case):
    c = usage_case
    c.member = True
    c.access = context(c.actor)
    c.assignments = ()

    async def identity(**values):
        if not c.member:
            raise ApiIdentityAccessError("Membership unavailable.")
        assert values == {"user_id": c.actor.user_id, "tenant_id": c.actor.tenant_id}
        return c.actor

    async def permissions(**values):
        assert values == {
            "tenant_id": c.actor.tenant_id,
            "user_id": c.actor.user_id,
            "permission_code": "platform.organization.subscriptions.read",
        }
        return c.assignments

    async def access(**values):
        assert values == {"actor": c.actor}
        return c.access

    c.counter_repository = PlatformModuleEntitlementRepository(c.session)
    c.counter_repository.table = c.table
    c.counter_repository.plan_table = c.plans
    c.counter_repository.usage_table = c.usage_table
    c.counter_identity = NS(session=c.session, require_actor=AsyncMock(side_effect=identity))
    c.permission_repository = NS(
        session=c.session, list_for_user_permission=AsyncMock(side_effect=permissions),
    )
    c.resolver = NS(
        repository=NS(session=c.session), resolve=AsyncMock(side_effect=access),
    )
    authorizer = ConstructionSubscriptionReadAuthorizer(
        session=c.session, access_resolver=c.resolver,
        permission_repository=c.permission_repository, now_provider=lambda: NOW,
    )
    c.counter_reader = PlatformModuleEntitlementReader(
        session=c.session, repository=c.counter_repository,
        identity=c.counter_identity, authorizer=authorizer,
        module_repository=WhiteLabelRepository(c.session),
        binding=BINDING, now_provider=lambda: NOW,
    )
    return c


async def read(c):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.counter_reader.read_initial_free_usage_for_actor(
        actor=c.actor, module_code="CONSTRUCTION",
    )


def ledger_row(c, *, entitlement_id, tenant_id=None, actor=None, audit=None, unit_type="ROOT_ESTIMATE"):
    return dict(
        id=uuid4(), tenant_id=tenant_id or c.actor.tenant_id,
        module_code="CONSTRUCTION", entitlement_id=entitlement_id,
        unit_type=unit_type, unit_id=uuid4(), trigger_code="CLIENT_EXPORT",
        quantity=1, actor_user_id=actor or c.actor.user_id,
        audit_event_id=audit or c.audit,
        counted_at=NOW, trace_id=None, created_at=NOW,
    )


@pytest.mark.asyncio
async def test_real_empty_pool_returns_zero_of_ten_without_writes(counter_case):
    c = counter_case
    before = c.sync.execute(select(c.table).order_by(c.table.c.id)).all()
    transaction = c.sync.get_transaction()
    result = await read(c)
    assert (result.tenant_id, result.user_id, result.module_id) == (
        c.actor.tenant_id, c.actor.user_id, c.module,
    )
    counter = result.counter
    assert counter.entitlement_id == UUID(int=1)
    assert (counter.used, counter.limit, counter.remaining) == (0, 10, 10)
    assert counter.row_version == 1
    assert c.sync.execute(select(c.table).order_by(c.table.c.id)).all() == before
    assert c.sync.get_transaction() is transaction and c.session.rollbacks == 0
    assert c.counter_identity.require_actor.await_count == 2


@pytest.mark.asyncio
async def test_shared_organization_counter_includes_different_actors_and_change_orders(counter_case):
    c = counter_case
    _, pool = await acquire(c)
    await append(c, pool, unit_id=uuid4())
    await append(
        c, pool, unit_id=uuid4(), actor_user_id=c.other_actor,
        audit_event_id=c.other_audit, trigger_code="OFFER_CREATE",
    )
    await append(
        c, pool, unit_id=uuid4(), unit_type="CHANGE_ORDER",
        trigger_code="CLIENT_EXPORT",
    )
    c.sync.commit()
    counter = (await read(c)).counter
    assert (counter.used, counter.limit, counter.remaining) == (3, 10, 7)


@pytest.mark.asyncio
async def test_other_tenant_and_other_entitlement_usage_do_not_reduce_free_pool(counter_case):
    c = counter_case
    c.sync.execute(insert(c.usage_table), [
        ledger_row(c, entitlement_id=UUID(int=1)),
        ledger_row(c, entitlement_id=UUID(int=2),
                   tenant_id=c.foreign_tenant, audit=c.foreign_audit),
        ledger_row(c, entitlement_id=UUID(int=3)),
    ])
    c.sync.commit()
    counter = (await read(c)).counter
    assert (counter.used, counter.remaining) == (1, 9)


@pytest.mark.asyncio
async def test_ten_of_ten_is_readable_with_zero_remaining(counter_case):
    c = counter_case
    _, pool = await acquire(c)
    for _ in range(10):
        await append(c, pool, unit_id=uuid4())
    c.sync.commit()
    counter = (await read(c)).counter
    assert (counter.used, counter.limit, counter.remaining) == (10, 10, 0)


@pytest.mark.asyncio
async def test_missing_pool_returns_none_and_does_not_allocate_ten(counter_case):
    c = counter_case
    c.sync.execute(c.table.delete().where(c.table.c.id == UUID(int=1)))
    c.sync.commit()
    before = c.sync.execute(select(c.table).order_by(c.table.c.id)).all()
    result = await read(c)
    assert result.counter is None
    assert c.sync.execute(select(c.table).order_by(c.table.c.id)).all() == before


@pytest.mark.asyncio
async def test_cancelled_pool_keeps_historical_usage_and_current_version(counter_case):
    c = counter_case
    _, pool = await acquire(c)
    await append(c, pool)
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=1)).values(
        status="CANCELLED", row_version=2,
    ))
    c.sync.commit()
    counter = (await read(c)).counter
    assert (counter.used, counter.remaining, counter.row_version) == (1, 9, 2)


@pytest.mark.asyncio
async def test_admin_needs_explicit_current_tenant_read_permission(counter_case):
    c = counter_case
    c.access = context(c.actor, "ADMIN")
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    c.assignments = (assignment(c.actor),)
    assert (await read(c)).counter.limit == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission"])
async def test_authority_is_rechecked_after_aggregate_query(counter_case, failure):
    c = counter_case
    original = c.counter_repository.lookup_initial_free_usage

    async def revoked(**values):
        result = await original(**values)
        if failure == "membership":
            c.member = False
        else:
            c.access = context(c.actor, None)
        return result

    c.counter_repository.lookup_initial_free_usage = revoked
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_denial_prevents_counter_query(counter_case):
    c = counter_case
    c.access = context(c.actor, None)
    c.counter_repository.lookup_initial_free_usage = AsyncMock()
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    c.counter_repository.lookup_initial_free_usage.assert_not_awaited()


def raw_counter_row(c, used):
    result = record(
        c, 1, status="FREE", source_type="FREE", plan_id=None, quota_override=10,
    )
    result.update(plan_module_code=None, used_quantity=used)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [
    -1, 11, 1.0, True, Decimal("NaN"), Decimal("Infinity"), Decimal("1.5"),
])
async def test_invalid_aggregate_is_not_clamped_or_treated_as_unlimited(counter_case, value):
    c = counter_case
    c.counter_repository.lookup_initial_free_usage = AsyncMock(
        return_value=[raw_counter_row(c, value)],
    )
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
async def test_exact_postgresql_numeric_aggregate_is_supported(counter_case):
    c = counter_case
    c.counter_repository.lookup_initial_free_usage = AsyncMock(
        return_value=[raw_counter_row(c, Decimal("3"))],
    )
    counter = (await read(c)).counter
    assert type(counter.used) is int
    assert (counter.used, counter.remaining) == (3, 7)


@pytest.mark.asyncio
async def test_ambiguous_pool_is_not_selected_arbitrarily(counter_case):
    c = counter_case
    c.counter_repository.lookup_initial_free_usage = AsyncMock(
        return_value=[raw_counter_row(c, 0), raw_counter_row(c, 0)],
    )
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
async def test_foreign_physical_module_binding_is_rejected(counter_case):
    c = counter_case
    row = raw_counter_row(c, 0)
    row["module_id"] = c.other_module
    c.counter_repository.lookup_initial_free_usage = AsyncMock(return_value=[row])
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
async def test_counter_uses_one_correlated_ledger_sum_without_actor_filter(counter_case):
    c = counter_case
    await read(c)
    statement = c.session.statements[-1]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "SUM(MODULE_USAGE.QUANTITY)" in sql.upper()
    assert "module_usage.tenant_id = module_entitlements.tenant_id" in sql
    assert "module_usage.module_code = module_entitlements.module_code" in sql
    assert "module_usage.entitlement_id = module_entitlements.id" in sql
    assert "module_usage.actor_user_id" not in sql
    assert "FOR UPDATE" not in sql
    assert "FROM estimates" not in sql


@pytest.mark.asyncio
async def test_cancellation_rolls_back_read_and_propagates(counter_case):
    c = counter_case
    c.counter_repository.lookup_initial_free_usage = AsyncMock(
        side_effect=asyncio.CancelledError(),
    )
    with pytest.raises(asyncio.CancelledError):
        await read(c)
    assert c.session.rollbacks == 1


def test_existing_factory_exposes_counter_without_opening_connections(counter_case):
    c = counter_case
    before = c.session.executions
    reader = build_construction_module_entitlement_reader(c.session)
    assert callable(reader.read_initial_free_usage_for_actor)
    assert reader.repository.usage_table.name == "module_usage"
    assert reader.repository.session is c.session
    assert c.session.executions == before
