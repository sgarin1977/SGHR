"""Local CON-B001 reads; no runtime database, provider or access issuance."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import (
    Column, DateTime, MetaData, Numeric, Table, Text,
    UniqueConstraint, create_engine, insert, select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable
from sqlalchemy.types import TypeDecorator

from database.models import PlatformSubscriptionPlan
from database.repositories.platform_subscription_plans import PlatformSubscriptionPlanRepository
from services.api_identity import ApiActorContext, ApiIdentityAccessError
from services.platform_subscription_plans import (
    PlatformSubscriptionPlanCatalog, PlanCatalogDenied, PlanCatalogNotFound,
    PlanCatalogOperationError, PlanCatalogValidationError,
    build_platform_subscription_plan_catalog,
)


class ExactDecimal(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if not isinstance(value, Decimal):
            raise ValueError("Exact Decimal required.")
        return str(value)

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)


class LocalUTC(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return value.astimezone(timezone.utc).isoformat()

    def process_result_value(self, value, dialect):
        return datetime.fromisoformat(value)


class LocalSession:
    def __init__(self, sync):
        self.sync = sync
        self.rollbacks = 0
        self.executions = 0

    @property
    def new(self): return self.sync.new
    @property
    def dirty(self): return self.sync.dirty
    @property
    def deleted(self): return self.sync.deleted
    @property
    def no_autoflush(self): return self.sync.no_autoflush
    def expire_all(self): self.sync.expire_all()
    def get_transaction(self): return self.sync.get_transaction()
    def get_nested_transaction(self): return self.sync.get_nested_transaction()
    def in_transaction(self): return self.sync.in_transaction()

    async def execute(self, statement):
        self.executions += 1
        return self.sync.execute(statement)

    async def rollback(self):
        self.rollbacks += 1
        self.sync.rollback()


def record(number, **changes):
    now = datetime(2026, 11, 13, 10, tzinfo=timezone.utc)
    row = {
        "id": UUID(int=number), "module_code": "CONSTRUCTION",
        "code": "PLAN_" + str(number), "name": "Plan " + str(number),
        "description": None, "price": Decimal("19.1234567890123456789"),
        "currency": "EUR", "billing_period": "month",
        "quota_mode": "LIMITED", "quota_limit": 10, "status": "active",
        "row_version": 1, "created_by_user_id": uuid4(),
        "created_at": now, "updated_at": now,
    }
    row.update(changes)
    return row


@pytest.fixture
def case():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    columns = []
    # Isolate query behavior. Native PostgreSQL DDL guards are not
    # substituted with SQLite constraints or claimed as native acceptance.
    for source in PlatformSubscriptionPlan.__table__.columns:
        kind = (
            ExactDecimal() if isinstance(source.type, Numeric)
            else LocalUTC() if isinstance(source.type, DateTime)
            else source.type.copy()
        )
        columns.append(Column(
            source.name, kind, primary_key=source.primary_key,
            nullable=source.nullable,
        ))
    table = Table(
        "subscription_plans", metadata, *columns,
        UniqueConstraint("module_code", "code"),
    )
    metadata.create_all(engine)
    sync = Session(engine)
    session = LocalSession(sync)
    actor = ApiActorContext(
        user_id=uuid4(), tenant_id=uuid4(), active_role="client",
        roles=("client",), language_code="uk", timezone=None,
        status="active",
    )
    c = NS(
        sync=sync, session=session, table=table, actor=actor, allowed=True,
    )

    async def authorize(*, actor, module_code):
        return c.allowed and module_code == "CONSTRUCTION"

    c.identity = NS(session=session, require_actor=AsyncMock(return_value=actor))
    c.authorizer = NS(
        session=session, require_catalog_read=AsyncMock(side_effect=authorize),
    )
    c.repo = PlatformSubscriptionPlanRepository(session)
    c.repo.table = table
    c.service = PlatformSubscriptionPlanCatalog(
        session=session, repository=c.repo,
        identity=c.identity, authorizer=c.authorizer,
    )
    sync.begin()
    yield c
    sync.close()
    engine.dispose()


def seed(c, *rows):
    for row in rows:
        c.sync.execute(insert(c.table).values(**row))
    c.sync.commit()
    c.sync.begin()


async def page(c, **changes):
    return await c.service.list_for_actor(
        actor=c.actor, module_code="CONSTRUCTION", **changes,
    )


async def get(c, identifier):
    return await c.service.get_for_actor(
        actor=c.actor, module_code="CONSTRUCTION", plan_id=identifier,
    )


def test_model_matches_applied_storage_without_commercial_defaults():
    table = PlatformSubscriptionPlan.__table__
    assert list(table.c.keys()) == [
        "id", "module_code", "code", "name", "description",
        "price", "currency", "billing_period", "quota_mode", "quota_limit",
        "status", "row_version", "created_by_user_id", "created_at", "updated_at",
    ]
    assert len(table.constraints) == 14
    assert table.c.price.type.precision is None
    assert table.c.price.type.scale is None
    for name in (
        "module_code", "code", "name", "price", "currency",
        "billing_period", "quota_mode", "quota_limit", "status",
    ):
        assert table.c[name].default is None
        assert table.c[name].server_default is None
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert "REFERENCES users (id) ON DELETE RESTRICT" in ddl
    assert "tenant_id" not in table.c


@pytest.mark.asyncio
async def test_empty_catalog_has_no_automatic_tariff_or_access(case):
    c = case
    result = await page(c)
    assert result.items == () and result.next_after_id is None
    assert c.identity.require_actor.await_count == 2
    assert c.authorizer.require_catalog_read.await_count == 2
    assert c.sync.execute(select(c.table)).all() == []
    assert c.sync.in_transaction() and c.session.rollbacks == 0


@pytest.mark.asyncio
async def test_module_status_pagination_and_exact_price(case):
    c = case
    rows = [record(i) for i in (1, 2, 3)]
    seed(c, *rows, record(4, status="inactive"), record(5, module_code="OTHER"))
    result = await page(c, limit=2)
    assert [item.id.int for item in result.items] == [1, 2]
    assert result.next_after_id == UUID(int=2)
    assert result.items[0].price.as_tuple() == rows[0]["price"].as_tuple()
    assert not hasattr(result.items[0], "created_by_user_id")
    following = await page(c, limit=2, after_id=result.next_after_id)
    assert [item.id.int for item in following.items] == [3]
    assert following.next_after_id is None
    assert len(c.sync.execute(select(c.table)).all()) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("quota", [0, 10, 2**63 - 1, None])
async def test_zero_limited_and_explicit_unlimited_are_distinct(case, quota):
    c = case
    seed(c, record(
        1, quota_limit=quota,
        quota_mode="UNLIMITED" if quota is None else "LIMITED",
    ))
    result = await get(c, UUID(int=1))
    assert result.quota_limit == quota
    assert result.quota_mode == ("UNLIMITED" if quota is None else "LIMITED")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missing", "inactive", "other_module"])
async def test_unavailable_plans_share_not_found(case, reason):
    c = case
    if reason != "missing":
        seed(c, record(
            1, status="inactive" if reason == "inactive" else "active",
            module_code="OTHER" if reason == "other_module" else "CONSTRUCTION",
        ))
    with pytest.raises(PlanCatalogNotFound):
        await get(c, UUID(int=1))
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "super_admin"])
async def test_role_and_claims_do_not_replace_server_authorizer(case, role):
    c = case
    c.actor = replace(
        c.actor, roles=(role,), permissions=("platform.billing.manage",),
    )
    c.identity.require_actor.return_value = c.actor
    c.allowed = False
    with pytest.raises(PlanCatalogDenied):
        await page(c)
    assert c.session.executions == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["membership", "user", "tenant", "permission"])
async def test_identity_and_authority_are_rechecked_after_query(case, change):
    c = case
    seed(c, record(1))
    original = c.repo.list_active

    async def after_query(**arguments):
        result = await original(**arguments)
        if change == "membership":
            c.identity.require_actor.side_effect = ApiIdentityAccessError()
        elif change == "user":
            c.identity.require_actor.return_value = replace(c.actor, user_id=uuid4())
        elif change == "tenant":
            c.identity.require_actor.return_value = replace(c.actor, tenant_id=uuid4())
        else:
            c.allowed = False
        return result

    c.repo.list_active = after_query
    with pytest.raises(PlanCatalogDenied):
        await page(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"limit": 0}, {"limit": 101}, {"limit": True},
    {"after_id": "caller-cursor"},
])
async def test_bad_page_input_is_rejected_before_authority_or_query(case, changes):
    c = case
    with pytest.raises(PlanCatalogValidationError):
        await page(c, **changes)
    c.identity.require_actor.assert_not_awaited()
    assert c.session.executions == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("price", 1.5), ("price", Decimal("NaN")),
    ("currency", "ZZZ"), ("quota_limit", True),
    ("quota_mode", "AUTO"), ("row_version", 0),
])
async def test_corrupt_lookahead_never_produces_a_partial_page(case, field, value):
    c = case
    rows = [record(i) for i in (1, 2, 3)]
    rows[-1][field] = value
    c.repo.list_active = AsyncMock(return_value=rows)
    with pytest.raises(PlanCatalogOperationError):
        await page(c, limit=2)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_cancellation_rolls_back_and_propagates(case):
    c = case
    c.repo.list_active = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await page(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_repository_cannot_replace_the_outer_transaction(case):
    c = case
    seed(c, record(1))
    original = c.repo.list_active

    async def commits(**arguments):
        rows = await original(**arguments)
        c.sync.commit()
        c.sync.begin()
        return rows

    c.repo.list_active = commits
    with pytest.raises(PlanCatalogOperationError):
        await page(c)
    assert c.session.rollbacks == 1


def test_factory_requires_explicit_shared_session_authorizer(case):
    c = case
    result = build_platform_subscription_plan_catalog(
        c.session, authorizer=c.authorizer,
    )
    assert result.repository.session is c.session
    assert result.identity.session is c.session
    with pytest.raises(ValueError):
        build_platform_subscription_plan_catalog(
            c.session, authorizer=NS(session=c.session),
        )
