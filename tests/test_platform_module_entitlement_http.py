"""Registered HTTP + local SQL reader and real read policy; no native acceptance."""
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import update

from api.app import create_app
from api.auth import get_current_actor, get_access_token_codec, get_api_identity_service
from api.dependencies import get_api_session, get_api_request_rate_limit_service
from api.routes import platform_module_entitlements as routes
from api.routes.platform_subscription_plans import encode_cursor as plan_cursor
from api.security import AccessTokenCodec
from services.api_identity import ApiIdentityAccessError
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.construction.construction_subscription_read_policy import (
    ConstructionSubscriptionReadAuthorizer,
)
from services.platform_module_entitlements import EntitlementReadOperationError
from test_platform_module_entitlements import (
    entitlement_case, record, seed, snapshot,
)
from test_platform_subscription_read_permissions import (
    context, assignment, NOW,
)

BASE = "/api/v1/platform/entitlements/CONSTRUCTION"


@pytest.fixture
def entitlement_http(entitlement_case):
    c = entitlement_case
    # CON_B005_INITIAL_FREE_USAGE_HTTP_V1
    # Minimal local aggregate source; native storage constraints are tested elsewhere.
    from sqlalchemy import BigInteger, Column, MetaData, Table, Text, Uuid
    usage_metadata = MetaData()
    c.usage_table = Table(
        "module_usage", usage_metadata,
        Column("tenant_id", Uuid, nullable=False),
        Column("module_code", Text, nullable=False),
        Column("entitlement_id", Uuid, nullable=False),
        Column("quantity", BigInteger, nullable=False),
    )
    usage_metadata.create_all(c.sync.get_bind())
    c.repository.usage_table = c.usage_table
    c.current_access = context(c.actor)
    c.permission_rows = ()

    async def explicit(**values):
        assert values == {
            "tenant_id": c.actor.tenant_id,
            "user_id": c.actor.user_id,
            "permission_code": routes.SUBSCRIPTION_READ_PERMISSION,
        }
        return c.permission_rows

    async def fresh_access(**values):
        assert values == {"actor": c.actor}
        return c.current_access

    c.permissions = NS(
        session=c.session, list_for_user_permission=AsyncMock(side_effect=explicit),
    )
    c.resolver = NS(
        repository=NS(session=c.session),
        resolve=AsyncMock(side_effect=fresh_access),
    )
    c.reader.authorizer = ConstructionSubscriptionReadAuthorizer(
        session=c.session, access_resolver=c.resolver,
        permission_repository=c.permissions, now_provider=lambda: NOW,
    )
    c.repository.list_for_module = AsyncMock(wraps=c.repository.list_for_module)
    c.app = create_app()
    c.rates = NS(ensure_authenticated_user_allowed=AsyncMock())

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def reader(session=Depends(get_api_session)):
        assert session is c.session
        return c.reader

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_module_entitlement_reader] = reader
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


async def get(c, *, params=None, headers=None, path=BASE):
    if not c.sync.in_transaction():
        c.sync.begin()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            path, params=params,
            headers={"X-Request-ID": "module-entitlement-http", **(headers or {})},
        )


@pytest.mark.asyncio
async def test_empty_read_returns_module_flag_without_creating_free_access(entitlement_http):
    c = entitlement_http
    transaction = c.sync.get_transaction()
    response = await get(c)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"] == []
    assert body["meta"]["pagination"] == {"next_cursor": None}
    assert body["meta"]["module"] == {
        "tenant_id": str(c.actor.tenant_id),
        "module_id": str(c.module),
        "module_code": "CONSTRUCTION",
        "module_enabled": True,
        "observed_at": "2026-11-13T12:00:00Z",
    }
    assert body["request_id"] == "module-entitlement-http"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert snapshot(c) == []
    assert c.sync.get_transaction() is transaction
    c.rates.ensure_authenticated_user_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, user_id=c.actor.user_id,
    )


@pytest.mark.asyncio
async def test_exact_tenant_module_pages_do_not_expose_internal_notes(entitlement_http):
    c = entitlement_http
    seed(
        c, record(c, 1, notes="internal administrative note"),
        record(c, 2), record(c, 3),
        record(c, 4, tenant_id=c.foreign_tenant),
        record(c, 5, module_code="OTHER", module_id=c.other_module, plan_id=c.other_plan),
    )
    before = snapshot(c)
    first = await get(c, params={"limit": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert [item["id"] for item in body["data"]] == [str(UUID(int=1)), str(UUID(int=2))]
    for item in body["data"]:
        assert set(item) == set(routes.PlatformModuleEntitlementData.model_fields)
        assert item["tenant_id"] == str(c.actor.tenant_id)
        assert not {"reason", "notes", "created_by_user_id"} & set(item)
    assert "internal administrative note" not in first.text
    cursor = body["meta"]["pagination"]["next_cursor"]
    assert cursor and len(cursor) <= routes.MAX_CURSOR_LENGTH
    second = await get(c, params={"limit": 2, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert [item["id"] for item in second.json()["data"]] == [str(UUID(int=3))]
    assert second.json()["meta"]["pagination"]["next_cursor"] is None
    assert snapshot(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("quota", [None, 0, 2**63 - 1])
async def test_nullable_and_bigint_override_are_preserved_without_inference(entitlement_http, quota):
    c = entitlement_http
    seed(c, record(c, 1, quota_override=quota, row_version=2**63 - 1))
    response = await get(c)
    assert response.status_code == 200, response.text
    data = response.json()["data"][0]
    assert data["quota_override"] == quota
    assert data["row_version"] == 2**63 - 1
    assert type(data["row_version"]) is int
    if quota is not None:
        assert type(data["quota_override"]) is int
    assert "effective_quota" not in data and "unlimited" not in data


@pytest.mark.asyncio
async def test_disabled_module_keeps_expired_records_readable(entitlement_http):
    c = entitlement_http
    seed(c, record(c, 1, status="EXPIRED"))
    c.sync.execute(update(c.tenant_suites).values(status="disabled"))
    c.sync.commit()
    c.sync.begin()
    response = await get(c)
    assert response.status_code == 200, response.text
    assert response.json()["meta"]["module"]["module_enabled"] is False
    assert response.json()["data"][0]["status"] == "EXPIRED"


@pytest.mark.asyncio
async def test_admin_needs_current_explicit_tenant_read_assignment(entitlement_http):
    c = entitlement_http
    c.current_access = context(c.actor, "ADMIN")
    denied = await get(c)
    assert denied.status_code == 403, denied.text
    c.permission_rows = (assignment(c.actor),)
    allowed = await get(c)
    assert allowed.status_code == 200, allowed.text
    c.permission_rows = ()
    denied_again = await get(c)
    assert denied_again.status_code == 403, denied_again.text


@pytest.mark.asyncio
async def test_global_role_claim_is_not_tenant_subscription_authority(entitlement_http):
    c = entitlement_http
    c.actor = replace(
        c.actor, roles=("super_admin",), active_role="super_admin",
        permissions=(routes.SUBSCRIPTION_READ_PERMISSION,),
    )
    c.identity.require_actor.return_value = c.actor
    c.current_access = context(c.actor, None)
    response = await get(c)
    assert response.status_code == 403, response.text
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    {"tenant_id": str(uuid4())},
    {"user_id": str(uuid4())},
    {"source_type": "FREE"},
    {"status": "ACTIVE"},
    {"limit": 0},
    {"limit": 101},
    {"limit": "bad"},
    {"cursor": ""},
    {"cursor": "invalid"},
    [("limit", "1"), ("limit", "2")],
    [("cursor", "a"), ("cursor", "b")],
])
async def test_unsupported_or_duplicate_queries_do_not_reach_entitlement_query(entitlement_http, query):
    c = entitlement_http
    response = await get(c, params=query)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tenant", "user", "module", "resource"])
async def test_cursor_is_bound_to_exact_context_and_resource(entitlement_http, change):
    c = entitlement_http
    seed(c, record(c, 1), record(c, 2))
    first = await get(c, params={"limit": 1})
    assert first.status_code == 200, first.text
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    c.repository.list_for_module.reset_mock()
    path = BASE
    if change == "tenant":
        c.actor = replace(c.actor, tenant_id=uuid4())
    elif change == "user":
        c.actor = replace(c.actor, user_id=uuid4())
    elif change == "module":
        path = BASE.replace("CONSTRUCTION", "OTHER")
    else:
        cursor = plan_cursor(UUID(int=1), actor=c.actor, module_code="CONSTRUCTION")
    response = await get(c, path=path, params={"cursor": cursor})
    assert response.status_code == 422, response.text
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
async def test_cursor_cannot_replace_fresh_permission(entitlement_http):
    c = entitlement_http
    seed(c, record(c, 1), record(c, 2))
    first = await get(c, params={"limit": 1})
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    c.current_access = context(c.actor, None)
    c.repository.list_for_module.reset_mock()
    response = await get(c, params={"cursor": cursor})
    assert response.status_code == 403, response.text
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
async def test_membership_loss_after_query_is_denied(entitlement_http):
    c = entitlement_http
    seed(c, record(c, 1))
    original = c.repository.list_for_module

    async def loses_membership(**values):
        rows = await original(**values)
        c.identity.require_actor.side_effect = ApiIdentityAccessError("private membership detail")
        return rows

    c.repository.list_for_module = AsyncMock(side_effect=loses_membership)
    response = await get(c)
    assert response.status_code == 403, response.text
    assert "private membership detail" not in response.text
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_shared_rate_limit_runs_before_entitlement_query(entitlement_http):
    c = entitlement_http
    c.rates.ensure_authenticated_user_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await get(c)
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "valid"])
async def test_existing_platform_bearer_authentication_is_preserved(entitlement_http, kind):
    c = entitlement_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-entitlement-http-secret-" + "x" * 40,
        issuer="local-entitlement-tests", audience="local-entitlement-tests",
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
        assert c.identity.require_actor.await_count == 5
    else:
        assert response.status_code == 401, response.text
        c.repository.list_for_module.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["operation", "unexpected", "foreign_page"])
async def test_errors_and_cross_tenant_results_are_sanitized(entitlement_http, failure):
    c = entitlement_http
    secret = "private database and provider detail"
    if failure == "foreign_page":
        original = c.reader.read_for_actor

        async def foreign(**values):
            value = await original(**values)
            return replace(value, tenant_id=uuid4())

        c.reader.read_for_actor = foreign
    else:
        error = EntitlementReadOperationError(secret) if failure == "operation" else RuntimeError(secret)
        c.repository.list_for_module.side_effect = error
    response = await get(c)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"
    assert secret not in response.text


def test_openapi_has_one_read_and_preserves_both_bigint_contracts(entitlement_http):
    c = entitlement_http
    schema = c.app.openapi()
    path = "/api/v1/platform/entitlements/{module_code}"
    assert set(schema["paths"][path]) == {"get", "post"}
    operation = schema["paths"][path]["get"]
    assert operation["x-required-platform-permission"] == routes.SUBSCRIPTION_READ_PERMISSION
    assert operation["x-idempotency-key-required"] is False
    assert {"BearerAuth": []} in operation["security"]
    assert {parameter["name"] for parameter in operation["parameters"]} == {
        "module_code", "limit", "cursor",
    }
    for name, quota_name in (
        ("PlatformModuleEntitlementData", "quota_override"),
        ("SubscriptionPlanData", "quota_limit"),
    ):
        properties = schema["components"]["schemas"][name]["properties"]
        assert type(properties["row_version"]["maximum"]) is int
        assert properties["row_version"]["maximum"] == 2**63 - 1
        quota = next(
            branch for branch in properties[quota_name]["anyOf"]
            if branch.get("type") == "integer"
        )
        assert type(quota["maximum"]) is int and quota["maximum"] == 2**63 - 1
    installed = c.app.openapi
    routes.install_module_entitlement_openapi_precision(c.app)
    assert c.app.openapi is installed
    c.app.openapi_schema = None
    rebuilt = c.app.openapi()
    assert rebuilt["components"]["schemas"]["PlatformModuleEntitlementData"][
        "properties"
    ]["row_version"]["maximum"] == 2**63 - 1
