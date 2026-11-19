"""Registered HTTP with real local catalog queries; no production operations."""
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import select

from api.app import create_app
from api.auth import get_current_actor, get_access_token_codec, get_api_identity_service
from api.dependencies import get_api_session, get_api_request_rate_limit_service
from api.routes import platform_subscription_plans as routes
from api.security import AccessTokenCodec
from services.api_identity import ApiIdentityAccessError
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.platform_subscription_plans import PlanCatalogOperationError
from test_platform_subscription_plans import case, seed, record
from test_platform_subscription_read_permissions import (
    wire, assignment, context, NOW,
)

BASE = "/api/v1/platform/modules/CONSTRUCTION/plans"


@pytest.fixture
def plan_http(case):
    c = case
    wire(c)
    c.repo.list_active = AsyncMock(wraps=c.repo.list_active)
    c.repo.get_active = AsyncMock(wraps=c.repo.get_active)
    c.app = create_app()
    c.rates = NS(ensure_authenticated_user_allowed=AsyncMock())

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def catalog(session=Depends(get_api_session)):
        assert session is c.session
        return c.service

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_subscription_plan_catalog] = catalog
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


async def get(c, suffix="", *, params=None, headers=None, base=BASE):
    if not c.sync.in_transaction():
        c.sync.begin()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            base + suffix, params=params,
            headers={"X-Request-ID": "subscription-plan-http", **(headers or {})},
        )


def rows(c):
    return c.sync.execute(select(c.table).order_by(c.table.c.id)).all()


@pytest.mark.asyncio
async def test_empty_catalog_is_private_and_does_not_create_a_tariff(plan_http):
    c = plan_http
    transaction = c.sync.get_transaction()
    response = await get(c)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "data": [], "meta": {"pagination": {"next_cursor": None}},
        "request_id": "subscription-plan-http",
    }
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert rows(c) == []
    assert c.sync.get_transaction() is transaction
    c.rates.ensure_authenticated_user_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, user_id=c.actor.user_id,
    )
    assert c.order == ["explicit", "access", "explicit", "access"]


@pytest.mark.asyncio
async def test_exact_money_active_module_filter_and_cursor_pages(plan_http):
    c = plan_http
    seed(c, record(1), record(2), record(3),
         record(4, status="inactive"), record(5, module_code="OTHER"))
    before = rows(c)
    first = await get(c, params={"limit": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert [row["id"] for row in body["data"]] == [str(UUID(int=1)), str(UUID(int=2))]
    assert type(body["data"][0]["price"]) is str
    assert Decimal(body["data"][0]["price"]) == record(1)["price"]
    assert set(body["data"][0]) == set(routes.SubscriptionPlanData.model_fields)
    assert "created_by_user_id" not in first.text
    cursor = body["meta"]["pagination"]["next_cursor"]
    assert cursor and len(cursor) <= routes.MAX_CURSOR_LENGTH
    second = await get(c, params={"limit": 2, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert [row["id"] for row in second.json()["data"]] == [str(UUID(int=3))]
    assert second.json()["meta"] == {"pagination": {"next_cursor": None}}
    assert rows(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["LIMITED", "UNLIMITED"])
async def test_detail_preserves_bigint_and_explicit_quota_mode(plan_http, mode):
    c = plan_http
    maximum = 2**63 - 1
    seed(c, record(
        1, row_version=maximum, quota_mode=mode,
        quota_limit=maximum if mode == "LIMITED" else None,
    ))
    response = await get(c, "/" + str(UUID(int=1)))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["row_version"] == maximum and type(data["row_version"]) is int
    assert data["quota_mode"] == mode
    assert data["quota_limit"] == (maximum if mode == "LIMITED" else None)
    assert response.json()["meta"] == {}


@pytest.mark.asyncio
async def test_missing_inactive_and_other_module_plan_have_same_not_found(plan_http):
    c = plan_http
    seed(c, record(1, status="inactive"), record(2, module_code="OTHER"))
    responses = [
        await get(c, "/" + str(UUID(int=number)))
        for number in (1, 2, 3)
    ]
    assert all(response.status_code == 404 for response in responses)
    assert responses[0].json() == responses[1].json() == responses[2].json()
    assert responses[0].json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    {"tenant_id": str(uuid4())},
    {"user_id": str(uuid4())},
    {"scope": "tenant"},
    {"limit": 0},
    {"limit": 101},
    {"limit": "bad"},
    {"cursor": ""},
    {"cursor": "invalid"},
    [("limit", "1"), ("limit", "2")],
    [("cursor", "x"), ("cursor", "y")],
])
async def test_invalid_or_duplicate_selectors_never_reach_catalog_query(plan_http, query):
    c = plan_http
    response = await get(c, params=query)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    c.repo.list_active.assert_not_awaited()


@pytest.mark.asyncio
async def test_detail_accepts_no_query_selectors_and_requires_uuid(plan_http):
    c = plan_http
    response = await get(c, "/" + str(uuid4()), params={"tenant_id": str(uuid4())})
    assert response.status_code == 422, response.text
    invalid = await get(c, "/not-a-uuid")
    assert invalid.status_code == 422, invalid.text
    c.repo.get_active.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tenant", "user", "module"])
async def test_cursor_is_bound_to_actor_tenant_and_module(plan_http, change):
    c = plan_http
    seed(c, record(1), record(2))
    first = await get(c, params={"limit": 1})
    assert first.status_code == 200, first.text
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    c.repo.list_active.reset_mock()
    base = BASE
    if change == "tenant":
        c.actor = replace(c.actor, tenant_id=uuid4())
    elif change == "user":
        c.actor = replace(c.actor, user_id=uuid4())
    else:
        base = BASE.replace("CONSTRUCTION", "OTHER")
    response = await get(c, base=base, params={"cursor": cursor})
    assert response.status_code == 422, response.text
    c.repo.list_active.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_explicit_read_is_checked_by_existing_server_policy(plan_http):
    c = plan_http
    wire(c, "ADMIN", (assignment(c.actor),))
    allowed = await get(c)
    assert allowed.status_code == 200, allowed.text
    c.permission_rows = ()
    denied = await get(c)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "forbidden"


@pytest.mark.asyncio
async def test_membership_loss_during_read_prevents_returning_catalog(plan_http):
    c = plan_http
    seed(c, record(1))
    original = c.repo.list_active

    async def loses_membership(**values):
        result = await original(**values)
        c.identity.require_actor.side_effect = ApiIdentityAccessError("private identity detail")
        return result

    c.repo.list_active = AsyncMock(side_effect=loses_membership)
    response = await get(c)
    assert response.status_code == 403, response.text
    assert "private identity detail" not in response.text
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_cursor_does_not_replace_current_authorization(plan_http):
    c = plan_http
    seed(c, record(1), record(2))
    first = await get(c, params={"limit": 1})
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    c.current_access = context(c.actor, None)
    c.repo.list_active.reset_mock()
    response = await get(c, params={"cursor": cursor})
    assert response.status_code == 403, response.text
    c.repo.list_active.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_rate_limit_denies_before_plan_query(plan_http):
    c = plan_http
    c.rates.ensure_authenticated_user_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await get(c)
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    c.repo.list_active.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "valid"])
async def test_existing_bearer_authentication_is_used(plan_http, kind):
    c = plan_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-subscription-plan-secret-" + "x" * 40,
        issuer="local-plan-tests", audience="local-plan-tests",
        access_ttl_seconds=300,
    )
    c.app.dependency_overrides[get_access_token_codec] = lambda: codec
    c.app.dependency_overrides[get_api_identity_service] = lambda: c.identity
    headers = {}
    if kind == "invalid":
        headers["Authorization"] = "Bearer not-a-jwt"
    elif kind in ("identity_only", "valid"):
        token = codec.issue_access_token(
            user_id=c.actor.user_id,
            tenant_id=None if kind == "identity_only" else c.actor.tenant_id,
        )
        headers["Authorization"] = "Bearer " + token
    response = await get(c, headers=headers)
    if kind == "valid":
        assert response.status_code == 200, response.text
        assert c.identity.require_actor.await_count == 3
    else:
        assert response.status_code == 401, response.text
        c.repo.list_active.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["operation", "unexpected", "foreign_page"])
async def test_server_failures_are_sanitized(plan_http, failure):
    c = plan_http
    secret = "private-provider-and-database-detail"
    if failure == "foreign_page":
        original = c.service.list_for_actor

        async def foreign(**values):
            value = await original(**values)
            return replace(value, tenant_id=uuid4())

        c.service.list_for_actor = foreign
    else:
        error = PlanCatalogOperationError(secret) if failure == "operation" else RuntimeError(secret)
        c.repo.list_active.side_effect = error
    response = await get(c)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"
    assert secret not in response.text


def test_registered_openapi_has_only_reads_and_exact_bigint_bounds(plan_http):
    c = plan_http
    schema = c.app.openapi()
    collection = "/api/v1/platform/modules/{module_code}/plans"
    detail = collection + "/{plan_id}"
    for path in (collection, detail):
        operation = schema["paths"][path]["get"]
        assert set(schema["paths"][path]) == {"get"}
        assert operation["x-required-platform-permission"] == routes.SUBSCRIPTION_READ_PERMISSION
        assert operation["x-idempotency-key-required"] is False
        assert {"BearerAuth": []} in operation["security"]
    assert {p["name"] for p in schema["paths"][collection]["get"]["parameters"]} == {
        "module_code", "limit", "cursor",
    }
    props = schema["components"]["schemas"]["SubscriptionPlanData"]["properties"]
    assert type(props["row_version"]["maximum"]) is int
    assert props["row_version"]["maximum"] == 2**63 - 1
    quota = next(v for v in props["quota_limit"]["anyOf"] if v.get("type") == "integer")
    assert type(quota["maximum"]) is int and quota["maximum"] == 2**63 - 1

    installed = c.app.openapi
    routes.install_subscription_plan_openapi_precision(c.app)
    assert c.app.openapi is installed
    c.app.openapi_schema = None
    rebuilt = c.app.openapi()
    assert rebuilt["components"]["schemas"]["SubscriptionPlanData"]["properties"][
        "row_version"
    ]["maximum"] == 2**63 - 1
