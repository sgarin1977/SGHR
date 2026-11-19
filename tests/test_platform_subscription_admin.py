"""Local administrator policy tests; no production database or native lock claims."""
# CON_B007_PLATFORM_SUBSCRIPTION_ADMIN_POLICY_V1
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import Column, MetaData, Table, Text, Uuid, create_engine, insert, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from database.repositories.platform_subscription_admin import (
    PlatformSubscriptionAdminRepository, SubscriptionAdminStorageError,
)
from services.api_identity import ApiActorContext, ApiIdentityAccessError
from services.platform_subscription_admin import (
    PlatformSubscriptionAdminPolicy, SubscriptionAdminDenied,
    SubscriptionAdminOperationError, build_platform_subscription_admin_policy,
)
from test_platform_subscription_plans import LocalSession


class AdminSession(LocalSession):
    def __init__(self, sync):
        super().__init__(sync)
        self.statements = []

    def get_bind(self):
        return self.sync.get_bind()

    async def execute(self, statement):
        self.statements.append(statement)
        return await super().execute(statement)


class LocalAdminRepository(PlatformSubscriptionAdminRepository):
    async def require_runtime(self):
        # Explicit test adapter; production never selects a SQLite fallback.
        assert self.session.get_bind().dialect.name == "sqlite"
        return self._transaction()


@pytest.fixture
def admin_case():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    users = Table(
        "users", metadata,
        Column("id", Uuid, primary_key=True),
        Column("status", Text, nullable=False),
    )
    roles = Table(
        "user_roles", metadata,
        Column("id", Uuid, primary_key=True),
        Column("user_id", Uuid, nullable=False),
        Column("tenant_id", Uuid),
        Column("role", Text, nullable=False),
        Column("status", Text, nullable=False),
    )
    metadata.create_all(engine)
    sync = Session(engine)
    session = AdminSession(sync)
    actor = ApiActorContext(
        user_id=uuid4(), tenant_id=uuid4(), active_role="client",
        roles=("client",), language_code="uk", timezone=None, status="active",
    )
    c = NS(
        sync=sync, session=session, users=users, roles=roles,
        actor=actor, role_id=uuid4(),
        fresh=replace(actor, roles=("super_admin",)),
    )
    sync.execute(insert(users).values(id=actor.user_id, status="active"))
    sync.execute(insert(roles).values(
        id=c.role_id, user_id=actor.user_id, tenant_id=actor.tenant_id,
        role="super_admin", status="active",
    ))
    sync.commit()
    sync.begin()

    async def identity(**values):
        assert values == {
            "user_id": c.actor.user_id, "tenant_id": c.actor.tenant_id,
        }
        return c.fresh

    c.identity = NS(
        session=session, require_actor=AsyncMock(side_effect=identity),
    )
    c.repository = LocalAdminRepository(session)
    c.repository.users, c.repository.roles = users, roles
    c.policy = PlatformSubscriptionAdminPolicy(
        session=session, repository=c.repository, identity=c.identity,
    )
    yield c
    sync.close()
    engine.dispose()


async def require(c):
    return await c.policy.require_actor(actor=c.actor)


@pytest.mark.asyncio
async def test_fresh_canonical_role_is_used_instead_of_caller_role_claim(admin_case):
    c = admin_case
    transaction = c.sync.get_transaction()
    result = await require(c)
    assert result.user_id == c.actor.user_id
    assert result.session_tenant_id == c.actor.tenant_id
    assert result.role_ids == (c.role_id,)
    assert result.transaction is transaction
    assert c.sync.get_transaction() is transaction
    assert c.identity.require_actor.await_count == 2
    assert c.session.rollbacks == 0
    assert c.actor.roles == ("client",)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "admin", "finance_admin"])
async def test_other_roles_cannot_manage_platform_subscriptions(admin_case, role):
    c = admin_case
    c.actor = replace(c.actor, roles=("super_admin",), permissions=(
        "platform.organization.subscriptions.read",
        "finance.invoices.manage",
    ))
    c.fresh = replace(c.actor, roles=(role,))
    with pytest.raises(SubscriptionAdminDenied):
        await require(c)
    assert c.session.executions == 0
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "missing_role", "revoked", "suspended", "other_role",
    "other_tenant", "other_user", "blocked_user",
])
async def test_claims_do_not_replace_current_canonical_database_role(admin_case, change):
    c = admin_case
    c.actor = replace(c.actor, roles=("super_admin",))
    if change == "missing_role":
        c.sync.execute(c.roles.delete())
    elif change in ("revoked", "suspended"):
        c.sync.execute(update(c.roles).values(status=change))
    elif change == "other_role":
        c.sync.execute(update(c.roles).values(role="admin"))
    elif change == "other_tenant":
        c.sync.execute(update(c.roles).values(tenant_id=uuid4()))
    elif change == "other_user":
        c.sync.execute(update(c.roles).values(user_id=uuid4()))
    else:
        c.sync.execute(update(c.users).values(status="blocked"))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(SubscriptionAdminDenied):
        await require(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "role", "user", "tenant"])
async def test_identity_is_rechecked_after_lock_wait(admin_case, failure):
    c = admin_case
    original = c.repository.lock_administrator

    async def changed(**values):
        result = await original(**values)
        if failure == "membership":
            c.identity.require_actor.side_effect = ApiIdentityAccessError(
                "private identity detail",
            )
        elif failure == "role":
            c.fresh = replace(c.fresh, roles=("client",))
        elif failure == "user":
            c.fresh = replace(c.fresh, user_id=uuid4())
        else:
            c.fresh = replace(c.fresh, tenant_id=uuid4())
        return result

    c.repository.lock_administrator = changed
    with pytest.raises(SubscriptionAdminDenied):
        await require(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_transaction_replacement_invalidates_returned_lock(admin_case):
    c = admin_case
    original = c.repository.lock_administrator

    async def replaced(**values):
        result = await original(**values)
        c.sync.commit()
        c.sync.begin()
        return result

    c.repository.lock_administrator = replaced
    with pytest.raises(SubscriptionAdminOperationError):
        await require(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_cancellation_rolls_back_and_propagates(admin_case):
    c = admin_case
    c.repository.lock_administrator = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await require(c)
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_production_repository_does_not_fall_back_to_sqlite(admin_case):
    c = admin_case
    repository = PlatformSubscriptionAdminRepository(c.session)
    with pytest.raises(SubscriptionAdminStorageError):
        await repository.lock_administrator(
            user_id=c.actor.user_id, session_tenant_id=c.actor.tenant_id,
        )
    assert c.session.executions == 0


@pytest.mark.asyncio
async def test_native_queries_lock_user_and_current_role_rows(admin_case):
    c = admin_case
    await require(c)
    assert len(c.session.statements) == 2
    sql = [
        str(statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        ))
        for statement in c.session.statements
    ]
    assert all("FOR SHARE" in value for value in sql)
    assert "users.status = 'active'" in sql[0]
    assert "user_roles.role = 'super_admin'" in sql[1]
    assert "user_roles.status = 'active'" in sql[1]
    assert "user_roles.tenant_id =" in sql[1]
    assert "user_roles.user_id =" in sql[1]


def test_factory_requires_one_session_and_opens_no_connection(admin_case):
    c = admin_case
    before = c.session.executions
    policy = build_platform_subscription_admin_policy(c.session)
    assert policy.repository.session is c.session
    assert policy.identity.session is c.session
    assert c.session.executions == before
    with pytest.raises(ValueError):
        PlatformSubscriptionAdminPolicy(
            session=c.session,
            repository=c.repository,
            identity=NS(session=object(), require_actor=AsyncMock()),
        )
