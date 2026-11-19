"""Local ORM/query/service behavior, not native RLS or concurrency acceptance."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import (
    BigInteger, Column, DateTime, MetaData, Table, Text, Uuid,
    create_engine, delete, insert, select, update,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from database.models import PlatformModuleEntitlement as Model
from database.repositories.platform_module_entitlements import (
    PlatformModuleEntitlementRepository as Repository,
)
from database.repositories.white_label import WhiteLabelRepository
from services.api_identity import ApiActorContext, ApiIdentityAccessError
from services.platform_module_entitlements import (
    PlatformModuleBinding, PlatformModuleEntitlementReader,
    EntitlementReadDenied, EntitlementReadOperationError,
    EntitlementReadValidationError, STATUSES, SOURCES,
)
from services.construction.construction_subscription_read_policy import (
    build_construction_module_entitlement_reader,
)
from test_platform_subscription_plans import LocalSession, LocalUTC

# CON_B010_NULLABLE_ENTITLEMENT_TEST_TIMESTAMP_V1
class NullableEntitlementUTC(LocalUTC):
    """Preserve nullable timestamps in the portable SQLite fixture."""
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return super().process_bind_param(value, dialect)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return super().process_result_value(value, dialect)


NOW = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
BINDING = PlatformModuleBinding("CONSTRUCTION", "construction", "construction.core")


@pytest.fixture
def entitlement_case():
    metadata = MetaData()
    modules = Table("modules", metadata,
        Column("id", Uuid, primary_key=True),
        Column("code", Text), Column("status", Text))
    suites = Table("suites", metadata,
        Column("id", Uuid, primary_key=True),
        Column("code", Text), Column("status", Text))
    links = Table("suite_modules", metadata,
        Column("id", Uuid, primary_key=True),
        Column("module_id", Uuid), Column("suite_id", Uuid))
    tenant_suites = Table("tenant_suites", metadata,
        Column("id", Uuid, primary_key=True),
        Column("tenant_id", Uuid), Column("suite_id", Uuid),
        Column("status", Text),
        Column("activated_at", DateTime(timezone=True)),
        Column("expires_at", DateTime(timezone=True)))
    tenant_modules = Table("tenant_modules", metadata,
        Column("id", Uuid, primary_key=True),
        Column("tenant_id", Uuid), Column("module_id", Uuid),
        Column("is_enabled", __import__("sqlalchemy").Boolean),
        Column("source", Text))
    plans = Table("subscription_plans", metadata,
        Column("id", Uuid, primary_key=True),
        Column("module_code", Text),
        Column("quota_mode", Text, default="LIMITED"),
        Column("quota_limit", BigInteger, default=6))
    # Local isolation of query behavior: PG checks/FKs/RLS are not emulated.
    columns = []
    for source in Model.__table__.columns:
        kind = NullableEntitlementUTC() if isinstance(source.type, DateTime) else source.type.copy()
        columns.append(Column(
            source.name, kind,
            primary_key=source.primary_key, nullable=source.nullable,
        ))
    entitlements = Table("module_entitlements", metadata, *columns)
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    sync = Session(engine)
    session = LocalSession(sync)
    actor = ApiActorContext(
        user_id=uuid4(), tenant_id=uuid4(), active_role="client",
        roles=("client",), language_code="uk", timezone=None, status="active",
    )
    c = NS(
        sync=sync, session=session, actor=actor,
        module=uuid4(), other_module=uuid4(), suite=uuid4(),
        plan=uuid4(), other_plan=uuid4(), foreign_tenant=uuid4(),
        table=entitlements, plans=plans, modules=modules, suites=suites,
        links=links, tenant_suites=tenant_suites, tenant_modules=tenant_modules,
    )
    sync.execute(insert(modules), [
        {"id": c.module, "code": "construction.core", "status": "active"},
        {"id": c.other_module, "code": "other.core", "status": "active"},
    ])
    sync.execute(insert(suites).values(id=c.suite, code="construction", status="active"))
    sync.execute(insert(links).values(
        id=uuid4(), suite_id=c.suite, module_id=c.module,
    ))
    for tenant in (actor.tenant_id, c.foreign_tenant):
        sync.execute(insert(tenant_suites).values(
            id=uuid4(), tenant_id=tenant, suite_id=c.suite, status="active",
            activated_at=NOW - timedelta(days=1),
            expires_at=NOW + timedelta(days=1),
        ))
        sync.execute(insert(tenant_modules).values(
            id=uuid4(), tenant_id=tenant, module_id=c.module,
            is_enabled=True, source="suite",
        ))
    sync.execute(insert(plans), [
        {"id": c.plan, "module_code": "CONSTRUCTION"},
        {"id": c.other_plan, "module_code": "OTHER"},
    ])
    sync.commit()
    sync.begin()
    c.identity = NS(session=session, require_actor=AsyncMock(return_value=actor))
    c.authorizer = NS(session=session, require_catalog_read=AsyncMock(return_value=True))
    c.repository = Repository(session)
    c.repository.table = entitlements
    c.repository.plan_table = plans
    c.module_repository = WhiteLabelRepository(session)
    c.reader = PlatformModuleEntitlementReader(
        session=session, repository=c.repository,
        identity=c.identity, authorizer=c.authorizer,
        module_repository=c.module_repository, binding=BINDING,
        now_provider=lambda: NOW,
    )
    yield c
    sync.close()
    engine.dispose()


def record(c, number, **changes):
    values = dict(
        id=UUID(int=number), tenant_id=c.actor.tenant_id,
        module_id=c.module, module_code="CONSTRUCTION", plan_id=c.plan,
        status="ACTIVE", source_type="PAID_OFFLINE",
        valid_from=NOW - timedelta(days=1), valid_until=NOW + timedelta(days=1),
        quota_override=None, post_expiry_policy="REQUIRE_SUBSCRIPTION",
        created_by_user_id=c.actor.user_id, reason="Reviewed local test", notes=None,
        row_version=1, created_at=NOW, updated_at=NOW,
    )
    values.update(changes)
    if (values["module_code"] == "CONSTRUCTION" and values["source_type"] == "FREE"
            and "quota_override" not in changes):
        values["quota_override"] = 10
    return values


def seed(c, *values):
    for value in values:
        c.sync.execute(insert(c.table).values(**value))
    c.sync.commit()
    c.sync.begin()


async def read(c, **changes):
    return await c.reader.read_for_actor(
        actor=c.actor, module_code="CONSTRUCTION", **changes,
    )


def snapshot(c):
    return c.sync.execute(select(c.table).order_by(c.table.c.id)).all()


def test_model_matches_applied_storage_without_commercial_defaults():
    table = Model.__table__
    assert list(table.c.keys()) == [
        "id", "tenant_id", "module_id", "module_code", "plan_id",
        "status", "source_type", "valid_from", "valid_until", "quota_override",
        "post_expiry_policy", "created_by_user_id", "reason", "notes",
        "row_version", "created_at", "updated_at",
    ]
    assert len(table.constraints) == 17
    assert len(table.indexes) == 2
    for name in (
        "tenant_id", "module_id", "module_code", "plan_id", "status",
        "source_type", "valid_from", "valid_until", "quota_override",
        "post_expiry_policy", "created_by_user_id",
    ):
        assert table.c[name].default is None
        assert table.c[name].server_default is None
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    for parent in ("tenants", "modules", "subscription_plans", "users"):
        assert f"REFERENCES {parent} (id) ON DELETE RESTRICT" in ddl
    assert {"FREE", "ACTIVE", "GRACE_PERIOD", "EXPIRED", "SUSPENDED", "CANCELLED"} == set(STATUSES)


@pytest.mark.asyncio
async def test_empty_storage_creates_no_free_quota_or_entitlement(entitlement_case):
    c = entitlement_case
    transaction = c.sync.get_transaction()
    result = await read(c)
    assert result.items == () and result.next_after_id is None
    assert result.module_enabled is True
    assert result.module_id == c.module and result.observed_at == NOW
    assert snapshot(c) == [] and c.sync.get_transaction() is transaction
    assert c.session.rollbacks == 0
    assert c.identity.require_actor.await_count == 2
    assert c.authorizer.require_catalog_read.await_count == 2


@pytest.mark.asyncio
async def test_exact_tenant_module_pagination_and_nullable_override(entitlement_case):
    c = entitlement_case
    seed(c, record(c, 1), record(c, 2), record(c, 3),
         record(c, 4, tenant_id=c.foreign_tenant),
         record(c, 5, module_code="OTHER", module_id=c.other_module, plan_id=c.other_plan))
    before = snapshot(c)
    first = await read(c, limit=2)
    assert [row.id.int for row in first.items] == [1, 2]
    assert first.next_after_id == UUID(int=2)
    assert first.items[0].quota_override is None
    assert not hasattr(first.items[0], "effective_quota")
    second = await read(c, limit=2, after_id=first.next_after_id)
    assert [row.id.int for row in second.items] == [3]
    assert second.next_after_id is None
    assert snapshot(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(STATUSES))
async def test_all_stored_lifecycle_states_remain_readable(entitlement_case, status):
    c = entitlement_case
    seed(c, record(c, 1, status=status))
    result = await read(c)
    assert result.items[0].status == status


@pytest.mark.asyncio
@pytest.mark.parametrize("source", sorted(SOURCES))
async def test_source_does_not_replace_permission_or_change_stored_access(entitlement_case, source):
    c = entitlement_case
    seed(c, record(c, 1, source_type=source))
    assert (await read(c)).items[0].source_type == source
    c.authorizer.require_catalog_read.return_value = False
    with pytest.raises(EntitlementReadDenied):
        await read(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "suite_disabled", "core_disabled", "suite_expired", "suite_future",
    "catalog_module_inactive",
])
async def test_module_disabled_does_not_hide_existing_entitlements(entitlement_case, failure):
    c = entitlement_case
    seed(c, record(c, 1, status="EXPIRED"))
    if failure == "suite_disabled":
        c.sync.execute(update(c.tenant_suites).values(status="disabled"))
    elif failure == "core_disabled":
        c.sync.execute(update(c.tenant_modules).values(is_enabled=False))
    elif failure == "suite_expired":
        c.sync.execute(update(c.tenant_suites).values(expires_at=NOW))
    elif failure == "suite_future":
        c.sync.execute(update(c.tenant_suites).values(
            activated_at=NOW + timedelta(hours=1),
        ))
    else:
        c.sync.execute(update(c.modules).values(status="inactive"))
    c.sync.commit()
    c.sync.begin()
    result = await read(c)
    assert result.module_enabled is False
    assert result.items[0].status == "EXPIRED"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"module_id": uuid4()},
    {"status": "UNKNOWN"},
    {"source_type": "UNKNOWN"},
    {"quota_override": -1},
    {"row_version": 0},
    {"post_expiry_policy": "UNKNOWN"},
])
async def test_corrupt_lookahead_never_produces_partial_results(entitlement_case, bad):
    c = entitlement_case
    seed(c, record(c, 1), record(c, 2, **bad))
    with pytest.raises(EntitlementReadOperationError):
        await read(c, limit=1)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_plan_from_other_module_is_rejected(entitlement_case):
    c = entitlement_case
    seed(c, record(c, 1, plan_id=c.other_plan))
    with pytest.raises(EntitlementReadOperationError):
        await read(c)


@pytest.mark.asyncio
async def test_missing_canonical_suite_module_link_never_invents_registration(entitlement_case):
    c = entitlement_case
    c.sync.execute(delete(c.links))
    c.sync.commit()
    c.sync.begin()
    c.repository.list_for_module = AsyncMock()
    with pytest.raises(EntitlementReadOperationError):
        await read(c)
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["permission", "membership"])
async def test_authority_is_rechecked_after_entitlement_query(entitlement_case, failure):
    c = entitlement_case
    seed(c, record(c, 1))
    original = c.repository.list_for_module

    async def loses_authority(**values):
        result = await original(**values)
        if failure == "permission":
            c.authorizer.require_catalog_read.return_value = False
        else:
            c.identity.require_actor.side_effect = ApiIdentityAccessError("unavailable")
        return result

    c.repository.list_for_module = loses_authority
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_denied_policy_does_not_query_entitlements(entitlement_case):
    c = entitlement_case
    c.authorizer.require_catalog_read.return_value = False
    c.repository.registration = AsyncMock()
    c.repository.list_for_module = AsyncMock()
    with pytest.raises(EntitlementReadDenied):
        await read(c)
    c.repository.registration.assert_not_awaited()
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_rolls_back_read_transaction(entitlement_case):
    c = entitlement_case
    c.repository.list_for_module = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await read(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_repository_cannot_replace_outer_transaction(entitlement_case):
    c = entitlement_case
    original = c.repository.list_for_module

    async def commits(**values):
        result = await original(**values)
        c.sync.commit()
        c.sync.begin()
        return result

    c.repository.list_for_module = commits
    with pytest.raises(EntitlementReadOperationError):
        await read(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"limit": 0}, {"limit": 101}, {"after_id": "bad"}])
async def test_invalid_page_is_rejected_before_queries(entitlement_case, changes):
    c = entitlement_case
    before = c.session.executions
    with pytest.raises(EntitlementReadValidationError):
        await read(c, **changes)
    assert c.session.executions == before


def test_construction_factory_uses_existing_registry_and_one_session(entitlement_case):
    c = entitlement_case
    before = c.session.executions
    reader = build_construction_module_entitlement_reader(c.session)
    assert reader.binding == BINDING
    for port in (
        reader.repository, reader.identity, reader.authorizer, reader.module_repository,
    ):
        assert port.session is c.session
    assert reader.authorizer.permission_repository.session is c.session
    assert c.session.executions == before
