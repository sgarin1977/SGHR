"""Local HTTP counter integration; no production database operations."""
# CON_B005_INITIAL_FREE_USAGE_HTTP_V1
# CON_B006_FREE_QUOTA_EXHAUSTION_V1
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, insert, select, update

from api.routes import platform_module_entitlements as routes
from api.settings import ApiSubscriptionSettings
from services.api_identity import ApiIdentityAccessError
from test_platform_module_entitlements import entitlement_case, record, seed, NOW
from test_platform_module_entitlement_http import entitlement_http, get
from test_platform_subscription_read_permissions import context, assignment


def pool(c, number=1, **changes):
    values = dict(
        source_type="FREE", status="FREE", plan_id=None, quota_override=10,
    )
    values.update(changes)
    return record(c, number, **values)


def add_usage(c, entitlement_id, count, *, tenant_id=None):
    if count:
        c.sync.execute(insert(c.usage_table), [
            dict(
                tenant_id=tenant_id or c.actor.tenant_id,
                module_code="CONSTRUCTION",
                entitlement_id=entitlement_id,
                quantity=1,
            )
            for _ in range(count)
        ])
    c.sync.commit()
    c.sync.begin()


@pytest.mark.asyncio
@pytest.mark.parametrize("used", [0, 3, 10])
async def test_counter_is_exact_and_read_only(entitlement_http, used):
    c = entitlement_http
    seed(c, pool(c))
    add_usage(c, UUID(int=1), used)
    before = c.sync.execute(select(c.usage_table)).all()
    transaction = c.sync.get_transaction()
    response = await get(c)
    assert response.status_code == 200, response.text
    assert response.json()["meta"]["initial_free_usage"] == {
        "entitlement_id": str(UUID(int=1)),
        "row_version": 1,
        "used": used,
        "limit": 10,
        "remaining": 10 - used,
        "exhausted": used == 10,
    }
    assert c.sync.execute(select(c.usage_table)).all() == before
    assert c.sync.get_transaction() is transaction
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_missing_pool_returns_null_without_allocation(entitlement_http):
    c = entitlement_http
    seed(c, record(c, 1))
    response = await get(c)
    assert response.status_code == 200, response.text
    assert response.json()["meta"]["initial_free_usage"] is None
    assert len(c.sync.execute(select(c.table)).all()) == 1
    assert c.sync.execute(select(c.usage_table)).all() == []


@pytest.mark.asyncio
async def test_counter_is_independent_of_page_and_excludes_other_pools(entitlement_http):
    c = entitlement_http
    seed(
        c, pool(c, 1), record(c, 2),
        pool(c, 3, tenant_id=c.foreign_tenant),
    )
    add_usage(c, UUID(int=1), 3)
    add_usage(c, UUID(int=2), 4)
    add_usage(c, UUID(int=3), 8, tenant_id=c.foreign_tenant)
    first = await get(c, params={"limit": 1})
    assert first.status_code == 200, first.text
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    second = await get(c, params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert second.json()["data"][0]["id"] == str(UUID(int=2))
    assert second.json()["meta"]["initial_free_usage"] == (
        first.json()["meta"]["initial_free_usage"]
    )
    assert second.json()["meta"]["initial_free_usage"]["used"] == 3


@pytest.mark.asyncio
async def test_cancelled_pool_keeps_historical_usage(entitlement_http):
    c = entitlement_http
    seed(c, pool(c, status="CANCELLED", row_version=2))
    add_usage(c, UUID(int=1), 3)
    c.sync.execute(update(c.tenant_suites).values(status="disabled"))
    c.sync.commit()
    c.sync.begin()
    response = await get(c)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["module"]["module_enabled"] is False
    assert body["data"][0]["status"] == "CANCELLED"
    assert body["meta"]["initial_free_usage"]["used"] == 3
    assert body["meta"]["initial_free_usage"]["row_version"] == 2


@pytest.mark.asyncio
async def test_admin_counter_requires_explicit_read_permission(entitlement_http):
    c = entitlement_http
    seed(c, pool(c))
    c.current_access = context(c.actor, "ADMIN")
    c.repository.lookup_effective_usage_candidates = AsyncMock(
        wraps=c.repository.lookup_effective_usage_candidates,
    )
    denied = await get(c)
    assert denied.status_code == 403, denied.text
    c.repository.lookup_effective_usage_candidates.assert_not_awaited()
    c.permission_rows = (assignment(c.actor),)
    allowed = await get(c)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["meta"]["initial_free_usage"]["used"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission"])
async def test_authority_loss_after_aggregate_denies_whole_response(
    entitlement_http, failure,
):
    c = entitlement_http
    seed(c, pool(c))
    original = c.repository.lookup_effective_usage_candidates

    async def changed(**values):
        rows = await original(**values)
        if failure == "membership":
            c.identity.require_actor.side_effect = ApiIdentityAccessError(
                "private membership state",
            )
        else:
            c.current_access = context(c.actor, None)
        return rows

    c.repository.lookup_effective_usage_candidates = AsyncMock(side_effect=changed)
    response = await get(c)
    assert response.status_code == 403, response.text
    assert "private membership state" not in response.text
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [
    "tenant_id", "user_id", "module_id", "module_code",
])
async def test_foreign_counter_context_is_sanitized(entitlement_http, field):
    c = entitlement_http
    seed(c, pool(c))
    page = await c.reader.read_for_actor(actor=c.actor, module_code="CONSTRUCTION")
    value = await c.reader.read_effective_usage_for_actor(
        actor=c.actor, page=page, grace_period_seconds=0,
    )
    changed = "OTHER" if field == "module_code" else uuid4()
    c.reader.read_effective_usage_for_actor = AsyncMock(return_value=replace(
        value, initial_free_usage=replace(value.initial_free_usage, **{field: changed}),
    ))
    response = await get(c)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"
    assert str(changed) not in response.text


@pytest.mark.asyncio
async def test_invalid_aggregate_fails_without_clamping(entitlement_http):
    c = entitlement_http
    seed(c, pool(c))
    add_usage(c, UUID(int=1), 11)
    response = await get(c)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"


@pytest.mark.asyncio
async def test_ledger_failure_is_sanitized(entitlement_http):
    c = entitlement_http
    seed(c, pool(c))
    c.repository.lookup_effective_usage_candidates = AsyncMock(
        side_effect=RuntimeError("private ledger connection detail"),
    )
    response = await get(c)
    assert response.status_code == 500, response.text
    assert "private ledger connection detail" not in response.text
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "state", "reason", "entitlement", "left"), [
    ("paid", "ACTIVE", "NON_FREE_LIMITED", 2, 1),
    ("fallback", "FREE", "FALLBACK_QUOTA_EXHAUSTED", 1, 7),
    ("blocked", "BLOCKED", "NON_FREE_QUOTA_EXHAUSTED", None, None),
    ("grace", "GRACE_PERIOD", "NON_FREE_LIMITED", 2, 1),
    ("overlap", "BLOCKED", "ENTITLEMENT_UNAVAILABLE", None, None),
])
async def test_effective_usage_is_consistent_with_the_shared_resolver(
    entitlement_http, scenario, state, reason, entitlement, left,
):
    c = entitlement_http
    c.app.dependency_overrides[routes.get_subscription_settings] = lambda: ApiSubscriptionSettings(
        grace_period_seconds=60 if scenario == "grace" else 0,
    )
    policy = "FALLBACK_FREE_IF_QUOTA_REMAINS" if scenario == "fallback" else "REQUIRE_SUBSCRIPTION"
    end = NOW - timedelta(seconds=1) if scenario == "grace" else NOW + timedelta(days=1)
    seed(c, pool(c), record(c, 2, quota_override=1, valid_until=end, post_expiry_policy=policy))
    if scenario == "overlap":
        seed(c, record(c, 3, quota_override=1))
    add_usage(c, UUID(int=1), 3)
    add_usage(c, UUID(int=2), int(scenario in ("fallback", "blocked")))
    before = c.sync.execute(select(c.usage_table)).all()
    response = await get(c, params={"limit": 1})
    assert response.status_code == 200, response.text
    meta = response.json()["meta"]
    usage = meta["effective_usage"]
    assert (usage["state"], usage["reason"], usage["remaining"]) == (state, reason, left)
    assert usage["entitlement_id"] == (None if entitlement is None else str(UUID(int=entitlement)))
    assert meta["initial_free_usage"]["remaining"] == 7
    assert c.sync.execute(select(c.usage_table)).all() == before


def test_openapi_declares_nullable_counter_on_existing_get(entitlement_http):
    schema = entitlement_http.app.openapi()
    path = "/api/v1/platform/entitlements/{module_code}"
    assert set(schema["paths"][path]) == {"get", "post"}
    schemas = schema["components"]["schemas"]
    field = schemas["PlatformEntitlementReadMeta"]["properties"]["initial_free_usage"]
    assert any(branch.get("type") == "null" for branch in field["anyOf"])
    properties = schemas["PlatformInitialFreeUsageData"]["properties"]
    assert set(properties) == {
        "entitlement_id", "row_version", "used", "limit", "remaining",
        "exhausted",
    }
    assert type(properties["row_version"]["maximum"]) is int
    assert properties["row_version"]["maximum"] == 2**63 - 1
    assert properties["limit"]["const"] == 10
