"""Local policy/catalog integration; no native database acceptance claim."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from database.repositories.platform_organization_permissions import (
    MEMBERSHIP_PERMISSION,
    SUBSCRIPTION_READ_PERMISSION as READ,
    PlatformOrganizationPermissionGrant as Grant,
)
from services.api_identity import ApiActorContext
from services.construction.construction_permissions import (
    CONSTRUCTION_PERMISSION_CODES,
    CONSTRUCTION_ROLE_PERMISSIONS,
    ConstructionAccessContext,
    ConstructionGrantContext,
)
from services.construction.construction_subscription_read_policy import (
    ConstructionSubscriptionReadAuthorizer as Authorizer,
    build_construction_subscription_plan_catalog,
    resolve_subscription_read_permissions as resolve,
)
from services.platform_subscription_plans import (
    PlatformSubscriptionPlanCatalog, PlanCatalogDenied,
)
from test_platform_subscription_plans import case, page, record as plan_record, seed

NOW = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)


def actor():
    return ApiActorContext(
        user_id=uuid4(), tenant_id=uuid4(), active_role="client",
        roles=("client",), language_code="uk", timezone=None, status="active",
    )


def context(who, role="OWNER", scope="tenant", scope_id=None):
    roles = () if role is None else (role,)
    grants = () if role is None else (
        ConstructionGrantContext(role, scope, scope_id or who.tenant_id),
    )
    permissions = tuple(sorted(set().union(*(
        CONSTRUCTION_ROLE_PERMISSIONS[name] for name in roles
    ))))
    return ConstructionAccessContext(
        who.user_id, who.tenant_id, roles, permissions, grants,
    )


def assignment(who, **changes):
    value = Grant(
        id=uuid4(), tenant_id=who.tenant_id, user_id=who.user_id,
        permission_code=READ, status="active", row_version=1,
        granted_by_user_id=uuid4(), granted_at=NOW - timedelta(days=1),
        revoked_by_user_id=None, revoked_at=None,
    )
    return replace(value, **changes)


def policy(who, access, rows=(), as_of=NOW):
    return resolve(
        actor=who, construction_access_context=access,
        permission_grants=rows, as_of=as_of,
    )


def test_owner_default_is_platform_policy_without_assignment_or_matrix_change():
    who = actor()
    assert policy(who, context(who)) == frozenset({READ})
    assert READ not in CONSTRUCTION_PERMISSION_CODES
    assert all(READ not in values for values in CONSTRUCTION_ROLE_PERMISSIONS.values())


def test_admin_requires_exact_explicit_read_permission():
    who = actor()
    access = context(who, "ADMIN")
    assert policy(who, access) == frozenset()
    assert policy(who, access, (assignment(who),)) == frozenset({READ})
    assert policy(
        who, access, (assignment(who, permission_code=MEMBERSHIP_PERMISSION),),
    ) == frozenset()


@pytest.mark.parametrize("failure", [
    "foreign_tenant", "other_user", "future", "revoked",
    "duplicate", "wrong_code", "malformed", "untyped",
])
def test_invalid_or_unrelated_assignment_never_grants_read(failure):
    who = actor()
    row = assignment(who)
    rows = (row,)
    if failure == "foreign_tenant":
        rows = (replace(row, tenant_id=uuid4()),)
    elif failure == "other_user":
        rows = (replace(row, user_id=uuid4()),)
    elif failure == "future":
        rows = (replace(row, granted_at=NOW + timedelta(seconds=1)),)
    elif failure == "revoked":
        rows = (replace(
            row, status="revoked", row_version=2,
            revoked_by_user_id=uuid4(), revoked_at=NOW,
        ),)
    elif failure == "duplicate":
        rows = (row, replace(row, id=uuid4()))
    elif failure == "wrong_code":
        rows = (replace(row, permission_code="finance.invoices.read"),)
    elif failure == "malformed":
        rows = (replace(row, row_version=True),)
    else:
        rows = (NS(),)
    assert policy(who, context(who, "ADMIN"), rows) == frozenset()


@pytest.mark.parametrize("role", [
    "SURVEYOR", "ESTIMATOR", "PROJECT_MANAGER", "EXECUTOR", "OBSERVER",
])
def test_project_roles_do_not_acquire_tenant_billing_authority(role):
    who = actor()
    assert policy(
        who, context(who, role, "project", uuid4()), (assignment(who),),
    ) == frozenset()


@pytest.mark.parametrize("role", ["admin", "super_admin"])
def test_global_role_and_jwt_claim_cannot_supply_tenant_read_authority(role):
    who = replace(actor(), active_role=role, roles=(role,), permissions=(READ,))
    assert policy(who, context(who, None)) == frozenset()


@pytest.mark.parametrize("failure", [
    "actor_blocked", "identity_context", "tenant_context",
    "roles_projection", "permissions_projection", "foreign_scope", "clock",
])
def test_inconsistent_context_never_supplies_owner_default(failure):
    who = actor()
    access = context(who)
    instant = NOW
    if failure == "actor_blocked":
        who = replace(who, status="blocked")
    elif failure == "identity_context":
        access = replace(access, user_id=uuid4())
    elif failure == "tenant_context":
        access = replace(access, tenant_id=uuid4())
    elif failure == "roles_projection":
        access = replace(access, roles=("ADMIN",))
    elif failure == "permissions_projection":
        access = replace(access, permissions=())
    elif failure == "foreign_scope":
        access = context(who, scope_id=uuid4())
    else:
        instant = NOW.replace(tzinfo=None)
    assert policy(who, access, as_of=instant) == frozenset()


def test_owner_is_not_masked_by_an_additional_admin_grant():
    who = actor()
    owner = context(who)
    admin = context(who, "ADMIN")
    access = replace(
        owner, roles=("ADMIN", "OWNER"),
        permissions=tuple(sorted(set(owner.permissions) | set(admin.permissions))),
        grants=owner.grants + admin.grants,
    )
    assert policy(who, access) == frozenset({READ})


def wire(c, role="OWNER", rows=()):
    c.current_access = context(c.actor, role)
    c.permission_rows = rows
    c.order = []

    async def explicit_read(**values):
        assert values == {
            "tenant_id": c.actor.tenant_id,
            "user_id": c.actor.user_id,
            "permission_code": READ,
        }
        c.order.append("explicit")
        return c.permission_rows

    async def fresh_access(**values):
        assert values == {"actor": c.actor}
        c.order.append("access")
        return c.current_access

    c.explicit = NS(
        session=c.session,
        list_for_user_permission=AsyncMock(side_effect=explicit_read),
    )
    c.resolver = NS(
        repository=NS(session=c.session),
        resolve=AsyncMock(side_effect=fresh_access),
    )
    c.authorizer = Authorizer(
        session=c.session, access_resolver=c.resolver,
        permission_repository=c.explicit, now_provider=lambda: NOW,
    )
    c.service = PlatformSubscriptionPlanCatalog(
        session=c.session, repository=c.repo,
        identity=c.identity, authorizer=c.authorizer,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_catalog_uses_fresh_policy_before_and_after_actual_plan_query(case, role):
    c = case
    seed(c, plan_record(1))
    wire(c, role, (assignment(c.actor),) if role == "ADMIN" else ())
    result = await page(c)
    assert [item.id.int for item in result.items] == [1]
    assert c.order == ["explicit", "access", "explicit", "access"]
    assert c.identity.require_actor.await_count == 2
    assert c.sync.in_transaction() and c.session.rollbacks == 0


@pytest.mark.asyncio
async def test_admin_without_assignment_is_denied_before_plan_query(case):
    c = case
    wire(c, "ADMIN")
    c.repo.list_active = AsyncMock()
    with pytest.raises(PlanCatalogDenied):
        await page(c)
    c.repo.list_active.assert_not_awaited()
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["owner_authority_lost", "explicit_read_revoked"])
async def test_authority_change_during_plan_query_prevents_returning_catalog(case, failure):
    c = case
    seed(c, plan_record(1))
    role = "OWNER" if failure == "owner_authority_lost" else "ADMIN"
    wire(c, role, () if role == "OWNER" else (assignment(c.actor),))
    original = c.repo.list_active

    async def changes_during_query(**values):
        rows = await original(**values)
        if failure == "owner_authority_lost":
            c.current_access = context(c.actor, None)
        else:
            c.permission_rows = (
                replace(
                    c.permission_rows[0], status="revoked", row_version=2,
                    revoked_by_user_id=uuid4(), revoked_at=NOW,
                ),
            )
        return rows

    c.repo.list_active = changes_during_query
    with pytest.raises(PlanCatalogDenied):
        await page(c)
    assert c.order == ["explicit", "access", "explicit", "access"]
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_other_module_is_denied_without_reading_assignment_storage(case):
    c = case
    wire(c)
    assert await c.authorizer.require_catalog_read(
        actor=c.actor, module_code="OTHER",
    ) is False
    c.explicit.list_for_user_permission.assert_not_awaited()
    c.resolver.resolve.assert_not_awaited()


def test_factory_preserves_one_session_and_opens_no_connection(case):
    c = case
    before = c.session.executions
    result = build_construction_subscription_plan_catalog(c.session)
    assert result.session is c.session
    assert result.identity.session is c.session
    assert result.repository.session is c.session
    assert result.authorizer.session is c.session
    assert result.authorizer.permission_repository.session is c.session
    assert result.authorizer.access_resolver.repository.session is c.session
    assert c.session.executions == before
    with pytest.raises(ValueError):
        Authorizer(
            session=c.session,
            access_resolver=NS(repository=NS(session=object()), resolve=AsyncMock()),
            permission_repository=result.authorizer.permission_repository,
        )
