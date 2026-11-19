"""Local storage semantics and PG SQL contracts; no native-lock/RLS acceptance."""
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import (
    CheckConstraint, Column, DateTime, Index, MetaData, Table, Text, Uuid,
    insert, select, text, update,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

from database.models import PlatformModuleUsage as Model
from database.repositories.platform_module_usage import (
    PlatformModuleUsageRepository as Repository,
    ModuleUsageStorageError, ModuleUsageQuotaExceeded,
)
from test_platform_module_entitlements import entitlement_case, record, seed, NOW
from test_platform_subscription_plans import LocalSession, LocalUTC


class UsageSession(LocalSession):
    def __init__(self, sync):
        super().__init__(sync)
        self.statements = []

    def get_bind(self):
        return self.sync.get_bind()

    async def execute(self, statement):
        self.statements.append(statement)
        return await super().execute(statement)


class LocalRepository(Repository):
    async def require_runtime(self):
        # Explicit test adapter, never selected by production code.
        assert self.session.get_bind().dialect.name == "sqlite"
        return self._transaction()


@pytest.fixture
def usage_case(entitlement_case):
    c = entitlement_case
    metadata = MetaData()
    tenants = Table("tenants", metadata,
        Column("id", Uuid, primary_key=True), Column("status", Text))
    audits = Table("event_logs", metadata,
        Column("id", Uuid, primary_key=True),
        Column("tenant_id", Uuid), Column("user_id", Uuid))
    columns = [
        Column(
            source.name,
            LocalUTC() if isinstance(source.type, DateTime) else source.type.copy(),
            primary_key=source.primary_key, nullable=source.nullable,
        )
        for source in Model.__table__.columns
    ]
    usage = Table("module_usage", metadata, *columns,
        CheckConstraint(next(
            str(item.sqltext) for item in Model.__table__.constraints
            if item.name == "ck_module_usage_quantity"
        )))
    Index(
        "local_usage_unit", usage.c.tenant_id, usage.c.module_code,
        usage.c.unit_type, usage.c.unit_id, unique=True,
        sqlite_where=text("module_code='CONSTRUCTION'"),
    )
    metadata.create_all(c.sync.get_bind())
    c.session = UsageSession(c.sync)
    c.audit = uuid4()
    c.foreign_audit = uuid4()
    c.other_actor = uuid4()
    c.other_audit = uuid4()
    c.unit = uuid4()
    c.sync.execute(insert(tenants), [
        {"id": c.actor.tenant_id, "status": "active"},
        {"id": c.foreign_tenant, "status": "active"},
    ])
    c.sync.execute(insert(audits), [
        {"id": c.audit, "tenant_id": c.actor.tenant_id, "user_id": c.actor.user_id},
        {"id": c.foreign_audit, "tenant_id": c.foreign_tenant, "user_id": c.actor.user_id},
        {"id": c.other_audit, "tenant_id": c.actor.tenant_id, "user_id": c.other_actor},
    ])
    # Local append-only checks. PostgreSQL TRUNCATE/FK/RLS/locks remain native tests.
    c.sync.execute(text(
        "CREATE TRIGGER local_usage_no_update BEFORE UPDATE ON module_usage "
        "BEGIN SELECT RAISE(ABORT, 'append only'); END"
    ))
    c.sync.execute(text(
        "CREATE TRIGGER local_usage_no_delete BEFORE DELETE ON module_usage "
        "BEGIN SELECT RAISE(ABORT, 'append only'); END"
    ))
    seed(
        c,
        record(c, 1, source_type="FREE", status="FREE", plan_id=None, quota_override=10),
        record(c, 2, tenant_id=c.foreign_tenant, source_type="FREE",
               status="FREE", plan_id=None, quota_override=10),
        record(c, 3, source_type="PAID_OFFLINE", status="ACTIVE"),
    )
    c.usage_table, c.audit_table = usage, audits
    c.usage_repo = LocalRepository(c.session)
    c.usage_repo.table = usage
    c.usage_repo.entitlement_table = c.table
    c.usage_repo.tenant_table = tenants
    c.usage_repo.audit_table = audits
    c.tenants = tenants
    return c


async def acquire(c):
    if not c.sync.in_transaction():
        c.sync.begin()
    scope = await c.usage_repo.lock_scope(
        tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
    )
    return scope, await c.usage_repo.lock_initial_free_pool(scope)


async def append(c, pool, **changes):
    values = dict(
        unit_type="ROOT_ESTIMATE", unit_id=c.unit,
        trigger_code="ESTIMATE_SUBMIT",
        actor_user_id=c.actor.user_id, audit_event_id=c.audit,
        counted_at=NOW, trace_id="local-usage-test",
    )
    values.update(changes)
    return await c.usage_repo.append(pool, **values)


def rows(c):
    return c.sync.execute(select(c.usage_table).order_by(c.usage_table.c.id)).mappings().all()


def test_model_matches_immutable_storage_and_scoped_unique_key():
    table = Model.__table__
    assert list(table.c.keys()) == [
        "id", "tenant_id", "module_code", "entitlement_id",
        "unit_type", "unit_id", "trigger_code", "quantity",
        "actor_user_id", "audit_event_id", "counted_at", "trace_id", "created_at",
    ]
    assert len(table.constraints) == 13 and len(table.indexes) == 2
    assert "row_version" not in table.c
    for name in ("quantity", "unit_type", "unit_id", "entitlement_id", "audit_event_id", "counted_at"):
        assert table.c[name].default is None
        assert table.c[name].server_default is None
    unique = next(index for index in table.indexes if index.unique)
    assert [column.name for column in unique.columns] == [
        "tenant_id", "module_code", "unit_type", "unit_id",
    ]
    index_sql = str(CreateIndex(unique).compile(dialect=postgresql.dialect()))
    assert "WHERE module_code = 'CONSTRUCTION'" in index_sql
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert "REFERENCES module_entitlements (tenant_id, module_code, id) ON DELETE RESTRICT" in ddl
    assert "REFERENCES event_logs (id) ON DELETE RESTRICT" in ddl


@pytest.mark.asyncio
async def test_runtime_rejects_sqlite_before_sql(usage_case):
    c = usage_case
    repository = Repository(c.session)
    before = c.session.executions
    with pytest.raises(ModuleUsageStorageError):
        await repository.lock_scope(
            tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
        )
    assert c.session.executions == before


@pytest.mark.asyncio
async def test_lock_order_and_exact_pool_binding(usage_case):
    c = usage_case
    scope, pool = await acquire(c)
    assert pool.scope is scope and pool.id == UUID(int=1)
    assert pool.quota_limit == 10 and pool.status == "FREE"
    statements = c.session.statements
    assert len(statements) == 2
    first = str(statements[0].compile(dialect=postgresql.dialect()))
    second = str(statements[1].compile(dialect=postgresql.dialect()))
    assert "tenants" in first and "FOR UPDATE" in first
    assert "module_entitlements" in second and "FOR UPDATE" in second
    assert await c.usage_repo.used_quantity(pool) == 0


@pytest.mark.asyncio
async def test_append_keeps_exact_context_and_caller_transaction(usage_case):
    c = usage_case
    scope, pool = await acquire(c)
    transaction = c.sync.get_transaction()
    row = await append(c, pool)
    assert row.tenant_id == c.actor.tenant_id and row.entitlement_id == pool.id
    assert row.quantity == 1 and row.unit_id == c.unit
    assert row.actor_user_id == c.actor.user_id and row.audit_event_id == c.audit
    assert row.counted_at == row.created_at == NOW
    assert await c.usage_repo.used_quantity(pool) == 1
    assert c.sync.get_transaction() is transaction and c.session.rollbacks == 0
    found = await c.usage_repo.find_existing(
        scope, unit_type="ROOT_ESTIMATE", unit_id=c.unit,
    )
    assert found == row
    where = str(c.session.statements[-1].whereclause.compile(
        dialect=postgresql.dialect(),
    ))
    assert "entitlement_id" not in where
    assert "actor_user_id" not in where
    assert "trigger_code" not in where


@pytest.mark.asyncio
async def test_prior_usage_is_found_across_entitlement_periods(usage_case):
    c = usage_case
    c.sync.execute(insert(c.usage_table).values(
        id=uuid4(), tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
        entitlement_id=UUID(int=3), unit_type="ROOT_ESTIMATE", unit_id=c.unit,
        trigger_code="OFFER_PUBLISH", quantity=1, actor_user_id=c.other_actor,
        audit_event_id=c.other_audit, counted_at=NOW, trace_id=None, created_at=NOW,
    ))
    c.sync.commit()
    scope, pool = await acquire(c)
    found = await c.usage_repo.find_existing(
        scope, unit_type="ROOT_ESTIMATE", unit_id=c.unit,
    )
    assert found.entitlement_id == UUID(int=3)
    assert found.actor_user_id == c.other_actor and found.trigger_code == "OFFER_PUBLISH"
    assert await c.usage_repo.used_quantity(pool) == 0


@pytest.mark.asyncio
async def test_duplicate_actor_or_trigger_does_not_make_another_unit(usage_case):
    c = usage_case
    _, pool = await acquire(c)
    first = await append(c, pool)
    c.sync.commit()
    _, pool = await acquire(c)
    with pytest.raises(IntegrityError):
        await append(
            c, pool, trigger_code="CLIENT_EXPORT",
            actor_user_id=c.other_actor, audit_event_id=c.other_audit,
        )
    c.sync.rollback()
    assert len(rows(c)) == 1 and rows(c)[0]["id"] == first.id


@pytest.mark.asyncio
async def test_separate_change_order_is_a_separate_billing_unit(usage_case):
    c = usage_case
    _, pool = await acquire(c)
    first = await append(c, pool)
    second = await append(c, pool, unit_type="CHANGE_ORDER", unit_id=uuid4())
    assert first.id != second.id
    assert await c.usage_repo.used_quantity(pool) == 2


@pytest.mark.asyncio
async def test_locked_pool_stops_at_ten_units(usage_case):
    c = usage_case
    _, pool = await acquire(c)
    for _ in range(10):
        await append(c, pool, unit_id=uuid4())
    assert await c.usage_repo.used_quantity(pool) == 10
    with pytest.raises(ModuleUsageQuotaExceeded):
        await append(c, pool, unit_id=uuid4())
    assert len(rows(c)) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", ["foreign", "other_actor", "missing"])
async def test_correlated_audit_must_match_tenant_and_actor(usage_case, audit):
    c = usage_case
    _, pool = await acquire(c)
    identifier = {
        "foreign": c.foreign_audit,
        "other_actor": c.other_audit,
        "missing": uuid4(),
    }[audit]
    with pytest.raises(ModuleUsageStorageError):
        await append(c, pool, audit_event_id=identifier)
    assert rows(c) == []


@pytest.mark.asyncio
async def test_audit_and_usage_can_roll_back_in_one_caller_transaction(usage_case):
    c = usage_case
    _, pool = await acquire(c)
    audit_id = uuid4()
    c.sync.execute(insert(c.audit_table).values(
        id=audit_id, tenant_id=c.actor.tenant_id, user_id=c.actor.user_id,
    ))
    await append(c, pool, audit_event_id=audit_id)
    assert len(rows(c)) == 1
    c.sync.rollback()
    assert rows(c) == []
    assert c.sync.scalar(select(c.audit_table.c.id).where(
        c.audit_table.c.id == audit_id,
    )) is None


@pytest.mark.asyncio
async def test_missing_pool_does_not_create_free_or_unlimited_access(usage_case):
    c = usage_case
    c.sync.execute(c.table.delete().where(c.table.c.tenant_id == c.actor.tenant_id))
    c.sync.commit()
    scope, pool = await acquire(c)
    assert pool is None
    assert await c.usage_repo.find_existing(
        scope, unit_type="ROOT_ESTIMATE", unit_id=c.unit,
    ) is None
    assert rows(c) == []


@pytest.mark.asyncio
async def test_inactive_pool_is_readable_but_not_spendable(usage_case):
    c = usage_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=1)).values(
        status="CANCELLED", row_version=2,
    ))
    c.sync.commit()
    _, pool = await acquire(c)
    assert pool.status == "CANCELLED"
    with pytest.raises(ModuleUsageStorageError):
        await append(c, pool)
    assert rows(c) == []


@pytest.mark.asyncio
async def test_forged_or_stale_lock_receipts_are_rejected_before_sql(usage_case):
    c = usage_case
    scope, pool = await acquire(c)
    before = c.session.executions
    with pytest.raises(ModuleUsageStorageError):
        await c.usage_repo.find_existing(
            replace(scope), unit_type="ROOT_ESTIMATE", unit_id=c.unit,
        )
    with pytest.raises(ModuleUsageStorageError):
        await c.usage_repo.used_quantity(replace(pool))
    assert c.session.executions == before
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(ModuleUsageStorageError):
        await c.usage_repo.find_existing(
            scope, unit_type="ROOT_ESTIMATE", unit_id=c.unit,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"unit_type": "VERSION"},
    {"unit_id": "client-supplied-id"},
    {"trigger_code": "DRAFT_SAVE"},
    {"counted_at": NOW.replace(tzinfo=None)},
    {"trace_id": " "},
])
async def test_invalid_inputs_cannot_write_usage(usage_case, changes):
    c = usage_case
    _, pool = await acquire(c)
    before = c.session.executions
    with pytest.raises(ValueError):
        await append(c, pool, **changes)
    assert c.session.executions == before


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0.0, True, Decimal("NaN"), Decimal("-1"), Decimal("1.5")])
async def test_invalid_sum_cannot_be_used_as_remaining_quota(usage_case, value):
    c = usage_case
    _, pool = await acquire(c)
    c.session.execute = AsyncMock(return_value=NS(scalar_one=lambda: value))
    with pytest.raises(ModuleUsageStorageError):
        await c.usage_repo.used_quantity(pool)


@pytest.mark.asyncio
async def test_exact_postgresql_numeric_sum_is_supported(usage_case):
    c = usage_case
    _, pool = await acquire(c)
    c.session.execute = AsyncMock(return_value=NS(scalar_one=lambda: Decimal("10")))
    assert await c.usage_repo.used_quantity(pool) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "delete"])
async def test_local_immutable_guard_keeps_existing_usage(usage_case, operation):
    c = usage_case
    _, pool = await acquire(c)
    await append(c, pool)
    c.sync.commit()
    with pytest.raises(IntegrityError):
        if operation == "update":
            c.sync.execute(update(c.usage_table).values(quantity=1))
        else:
            c.sync.execute(c.usage_table.delete())
    c.sync.rollback()
    assert len(rows(c)) == 1


async def select_unlimited(c):
    from sqlalchemy import BigInteger

    plans = Table(
        "local_unlimited_plans", MetaData(),
        Column("id", Uuid, primary_key=True),
        Column("module_code", Text, nullable=False),
        Column("quota_mode", Text, nullable=False),
        Column("quota_limit", BigInteger),
    )
    plans.create(c.sync.get_bind())
    c.usage_repo.plan_table = plans
    c.sync.execute(insert(plans).values(
        id=c.plan, module_code="CONSTRUCTION", quota_mode="UNLIMITED",
    ))
    scope, pool = await acquire(c)
    lock = await c.usage_repo.lock_unlimited(
        scope, entitlement_id=UUID(int=3), module_id=c.module,
        as_of=NOW, grace_period_seconds=0,
    )
    return lock, pool


async def append_zero(c, lock, **changes):
    values = dict(
        unit_type="ROOT_ESTIMATE", unit_id=c.unit, trigger_code="CLIENT_EXPORT",
        actor_user_id=c.actor.user_id, audit_event_id=c.audit, counted_at=NOW,
    )
    values.update(changes)
    return await c.usage_repo.append_unlimited(lock, **values)


@pytest.mark.asyncio
async def test_unlimited_event_counts_for_dedup_but_debits_zero(usage_case):
    c = usage_case
    lock, pool = await select_unlimited(c)
    transaction = c.sync.get_transaction()

    saved = await append_zero(c, lock)
    assert (saved.entitlement_id, saved.audit_event_id, saved.quantity) == (
        UUID(int=3), c.audit, 0,
    )
    assert await c.usage_repo.find_existing(
        lock.scope, unit_type="ROOT_ESTIMATE", unit_id=c.unit,
    ) == saved
    assert await c.usage_repo.used_quantity(pool) == 0
    assert c.sync.scalar(select(c.usage_table.c.quantity).where(
        c.usage_table.c.entitlement_id == lock.id,
    )) == 0
    assert c.sync.get_transaction() is transaction

    c.sync.commit()
    _, pool = await acquire(c)
    with pytest.raises(IntegrityError):
        await append(c, pool, trigger_code="OFFER_CREATE")
    c.sync.rollback()
    assert [(row["id"], row["quantity"]) for row in rows(c)] == [(saved.id, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["limited_plan", "override", "suspended", "expiry", "audit", "stale"])
async def test_zero_debit_revalidates_the_lock_and_audit(usage_case, failure):
    from datetime import timedelta

    c = usage_case
    lock, _ = await select_unlimited(c)
    changes = {}
    if failure == "limited_plan":
        c.sync.execute(update(c.usage_repo.plan_table).values(
            quota_mode="LIMITED", quota_limit=2,
        ))
    elif failure in ("override", "suspended"):
        values = {"quota_override": 1} if failure == "override" else {"status": "SUSPENDED"}
        c.sync.execute(update(c.table).where(c.table.c.id == lock.id).values(**values))
    elif failure == "expiry":
        changes["counted_at"] = NOW + timedelta(days=1)
    elif failure == "audit":
        changes["audit_event_id"] = c.foreign_audit
    else:
        c.sync.commit()
        c.sync.begin()

    with pytest.raises(ModuleUsageStorageError):
        await append_zero(c, lock, **changes)
    assert rows(c) == []


async def limited_lock(c, scope, **changes):
    kwargs = dict(
        entitlement_id=UUID(int=3), module_id=c.module,
        as_of=NOW, grace_period_seconds=0,
    )
    kwargs.update(changes)
    return await c.usage_repo.lock_limited(scope, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("quota", [0, 1, 2])
async def test_limited_usage_debits_only_the_selected_entitlement(usage_case, quota):
    c = usage_case
    unlimited, pool = await select_unlimited(c)
    c.sync.execute(update(c.table).where(c.table.c.id == unlimited.id).values(
        quota_override=quota,
    ))
    lock = await limited_lock(c, unlimited.scope)
    transaction = c.sync.get_transaction()

    async def debit():
        return await c.usage_repo.append_limited(
            lock, unit_id=uuid4(), unit_type="ROOT_ESTIMATE",
            trigger_code="CLIENT_EXPORT", audit_event_id=c.audit,
            actor_user_id=c.actor.user_id, counted_at=NOW,
        )

    for _ in range(quota):
        row = await debit()
        assert (row.entitlement_id, row.quantity) == (lock.id, 1)
    with pytest.raises(ModuleUsageQuotaExceeded):
        await debit()

    state, used = await c.usage_repo.read_non_free_usage(
        lock.scope, entitlement_id=lock.id, module_id=c.module,
    )
    assert (state.quota_mode, state.quota_limit, used) == ("LIMITED", quota, quota)
    assert await c.usage_repo.used_quantity(pool) == 0
    assert len(rows(c)) == quota
    assert c.sync.get_transaction() is transaction


@pytest.mark.asyncio
async def test_limited_plan_and_expired_fallback_policy_are_visible_under_lock(usage_case):
    from datetime import timedelta

    c = usage_case
    unlimited, pool = await select_unlimited(c)
    c.sync.execute(update(c.usage_repo.plan_table).values(
        quota_mode="LIMITED", quota_limit=4,
    ))
    c.sync.execute(update(c.table).where(c.table.c.id == unlimited.id).values(
        status="EXPIRED", valid_until=NOW - timedelta(seconds=1),
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    ))

    state, used = await c.usage_repo.read_non_free_usage(
        pool.scope, entitlement_id=unlimited.id, module_id=c.module,
    )
    assert (state.status, state.quota_mode, state.quota_limit, used) == ("EXPIRED", "LIMITED", 4, 0)
    assert state.post_expiry_policy == "FALLBACK_FREE_IF_QUOTA_REMAINS"
    with pytest.raises(ModuleUsageStorageError):
        await limited_lock(c, pool.scope)
    assert rows(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unlimited", "changed", "forged", "foreign_audit"])
async def test_limited_writer_rejects_wrong_right_or_audit(usage_case, failure):
    c = usage_case
    unlimited, _ = await select_unlimited(c)
    if failure == "unlimited":
        with pytest.raises(ModuleUsageStorageError):
            await limited_lock(c, unlimited.scope)
        return

    c.sync.execute(update(c.table).where(c.table.c.id == unlimited.id).values(
        quota_override=2,
    ))
    lock = await limited_lock(c, unlimited.scope)
    if failure == "changed":
        c.sync.execute(update(c.table).where(c.table.c.id == lock.id).values(
            quota_override=3, row_version=2,
        ))
    elif failure == "forged":
        lock = replace(lock)

    with pytest.raises(ModuleUsageStorageError):
        await c.usage_repo.append_limited(
            lock, unit_id=c.unit, unit_type="ROOT_ESTIMATE",
            trigger_code="CLIENT_EXPORT", counted_at=NOW,
            actor_user_id=c.actor.user_id,
            audit_event_id=c.foreign_audit if failure == "foreign_audit" else c.audit,
        )
    assert rows(c) == []


async def locked_decision(c, *, grace=0):
    from services.platform_entitlement_resolution import resolve_locked_construction_usage

    scope = await c.usage_repo.lock_scope(
        tenant_id=c.actor.tenant_id, module_code="CONSTRUCTION",
    )
    return await resolve_locked_construction_usage(
        c.usage_repo, scope, module_id=c.module, as_of=NOW,
        grace_period_seconds=grace,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,quota,policy,allowed,reason,pool_selected", [
    ("unlimited", None, "REQUIRE_SUBSCRIPTION", True, "NON_FREE_UNLIMITED", False),
    ("limited", 1, "REQUIRE_SUBSCRIPTION", True, "NON_FREE_LIMITED", False),
    ("limited", 0, "REQUIRE_SUBSCRIPTION", False, "NON_FREE_QUOTA_EXHAUSTED", False),
    ("limited", 0, "FALLBACK_FREE_IF_QUOTA_REMAINS", True, "FALLBACK_QUOTA_EXHAUSTED", True),
])
async def test_locked_resolver_applies_entitlement_and_fallback_policy(
    usage_case, mode, quota, policy, allowed, reason, pool_selected,
):
    c = usage_case
    unlimited, _ = await select_unlimited(c)
    c.sync.execute(update(c.table).where(c.table.c.id == unlimited.id).values(
        quota_override=quota, post_expiry_policy=policy,
    ))
    decision, pool = await locked_decision(c)
    assert (decision.allowed, decision.reason) == (allowed, reason)
    assert decision.entitlement_id == (pool.id if pool_selected else unlimited.id if allowed else None)
    assert decision.quota_units == int(allowed and mode == "limited")
    assert not rows(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("grace,expected", [(0, "FALLBACK_EXPIRED"), (60, "NON_FREE_UNLIMITED")])
async def test_locked_resolver_checks_grace_before_future_right(usage_case, grace, expected):
    from datetime import timedelta

    c = usage_case
    unlimited, _ = await select_unlimited(c)
    c.sync.execute(update(c.table).where(c.table.c.id == unlimited.id).values(
        valid_until=NOW - timedelta(seconds=1),
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    ))
    c.sync.execute(insert(c.table).values(**record(
        c, 4, valid_from=NOW + timedelta(days=1), valid_until=None,
    )))
    decision, _ = await locked_decision(c, grace=grace)
    assert decision.reason == expected
    assert decision.governing_entitlement_id == unlimited.id


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario,expected", [
    ("none", "INITIAL_FREE"),
    ("future", "NON_FREE_NOT_STARTED"),
    ("suspended", "NON_FREE_INACTIVE"),
])
async def test_locked_resolver_distinguishes_missing_and_unusable_rights(usage_case, scenario, expected):
    from datetime import timedelta

    c = usage_case
    unlimited, _ = await select_unlimited(c)
    where = c.table.c.id == unlimited.id
    if scenario == "none":
        c.sync.execute(c.table.delete().where(where))
    else:
        c.sync.execute(update(c.table).where(where).values(**(
            {"status": "SUSPENDED"} if scenario == "suspended"
            else {"valid_from": NOW + timedelta(hours=1)}
        )))
    decision, _ = await locked_decision(c)
    assert decision.reason == expected
    assert decision.allowed is (scenario == "none")


@pytest.mark.asyncio
@pytest.mark.parametrize("effective", [True, False])
async def test_locked_resolver_refuses_ambiguous_rights(usage_case, effective):
    from datetime import timedelta

    c = usage_case
    unlimited, _ = await select_unlimited(c)
    if not effective:
        c.sync.execute(update(c.table).where(c.table.c.id == unlimited.id).values(
            valid_until=NOW - timedelta(seconds=1), status="EXPIRED",
        ))
    c.sync.execute(insert(c.table).values(**record(c, 4, **(
        {} if effective else {"valid_until": NOW - timedelta(seconds=2), "status": "EXPIRED"}
    ))))
    with pytest.raises(ModuleUsageStorageError, match="effective|ambiguous"):
        await locked_decision(c)
    assert not rows(c)


@pytest.mark.asyncio
async def test_locked_resolver_uses_most_recent_started_historical_period(usage_case):
    from datetime import timedelta

    c = usage_case
    newest, _ = await select_unlimited(c)
    c.sync.execute(update(c.table).where(c.table.c.id == newest.id).values(
        status="EXPIRED", valid_until=NOW - timedelta(seconds=1),
        post_expiry_policy="REQUIRE_SUBSCRIPTION",
    ))
    c.sync.execute(insert(c.table).values(**record(
        c, 4, status="EXPIRED", valid_from=NOW - timedelta(days=3),
        valid_until=newest.state.valid_from,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    )))
    decision, _ = await locked_decision(c)
    assert not decision.allowed
    assert decision.reason == "NON_FREE_EXPIRED"
    assert decision.governing_entitlement_id == newest.id
