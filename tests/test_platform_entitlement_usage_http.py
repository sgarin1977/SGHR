"""Registered one-entitlement HTTP using real local read policy and SQL."""
# CON_B009_ENTITLEMENT_USAGE_HTTP_V1
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import jwt.api_jwt as pyjwt_impl
import pytest
from fastapi import Depends
from sqlalchemy import select, update

from api.app import create_app
from api.auth import get_current_actor, get_access_token_codec, get_api_identity_service
from api.dependencies import get_api_session, get_api_request_rate_limit_service
from api.routes import platform_module_entitlements as routes
from api.security import AccessTokenCodec, ApiAuthenticationError
from services.api_rate_limits import ApiRequestRateLimitExceededError
from test_platform_module_entitlements import entitlement_case, NOW
from test_platform_module_usage_repository import usage_case
from test_platform_initial_free_usage import counter_case, ledger_row
from test_platform_entitlement_usage import usage_read_case, add_rows
from test_platform_subscription_read_permissions import context, assignment

BASE = "/api/v1/platform/entitlements/CONSTRUCTION"


@pytest.fixture
def usage_http(usage_read_case):
    c = usage_read_case
    c.app = create_app()
    c.rates = NS(ensure_authenticated_user_allowed=AsyncMock())
    c.counter_reader.read_usage_for_actor = AsyncMock(
        wraps=c.counter_reader.read_usage_for_actor,
    )

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def reader(session=Depends(get_api_session)):
        assert session is c.session
        return c.counter_reader

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_module_entitlement_reader] = reader
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


async def get(c, identifier=UUID(int=3), *, params=None, headers=None, module="CONSTRUCTION"):
    if not c.sync.in_transaction():
        c.sync.begin()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            f"/api/v1/platform/entitlements/{module}/{identifier}",
            params=params,
            headers={"X-Request-ID": "entitlement-usage-http", **(headers or {})},
        )


@pytest.mark.asyncio
async def test_shared_usage_and_plan_limit_are_read_only_and_private(usage_http):
    c = usage_http
    add_rows(
        c, ledger_row(c, entitlement_id=UUID(int=3)),
        ledger_row(c, entitlement_id=UUID(int=3), actor=c.other_actor, audit=c.other_audit),
        ledger_row(c, entitlement_id=UUID(int=3), unit_type="CHANGE_ORDER"),
        ledger_row(c, entitlement_id=UUID(int=1)),
        ledger_row(c, entitlement_id=UUID(int=2), tenant_id=c.foreign_tenant, audit=c.foreign_audit),
    )
    before = c.sync.execute(select(c.usage_table)).all()
    transaction = c.sync.get_transaction()
    response = await get(c)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"]["id"] == str(UUID(int=3))
    assert body["data"]["tenant_id"] == str(c.actor.tenant_id)
    assert body["data"]["quota_override"] is None
    limits = body["meta"]["limits"]
    assert limits["quota_mode"] == "LIMITED"
    assert limits["quota_limit"] == 6
    assert limits["used_quantity"] == 3 and limits["remaining"] == 3
    assert limits["within_period"] is True
    assert limits["quota_exhausted"] is False
    assert not {"reason", "notes", "created_by_user_id"} & set(body["data"])
    assert body["request_id"] == "entitlement-usage-http"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert c.sync.execute(select(c.usage_table)).all() == before
    assert c.sync.get_transaction() is transaction
    c.rates.ensure_authenticated_user_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, user_id=c.actor.user_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 2**63 - 1])
async def test_override_and_version_keep_exact_bigint_values(usage_http, limit):
    c = usage_http
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        quota_override=limit, row_version=2**63 - 1,
    ))
    c.sync.commit()
    response = await get(c)
    assert response.status_code == 200, response.text
    body = response.json()
    assert type(body["data"]["row_version"]) is int
    assert body["data"]["row_version"] == 2**63 - 1
    assert body["data"]["quota_override"] == limit
    assert body["meta"]["limits"]["quota_limit"] == limit
    assert body["meta"]["limits"]["remaining"] == limit


@pytest.mark.asyncio
async def test_unlimited_keeps_actual_usage_without_a_finite_remaining_value(usage_http):
    c = usage_http
    c.sync.execute(update(c.full_plans).where(c.full_plans.c.id == c.plan).values(
        quota_mode="UNLIMITED", quota_limit=None,
    ))
    c.sync.commit()
    add_rows(c, ledger_row(c, entitlement_id=UUID(int=3)))
    response = await get(c)
    assert response.status_code == 200, response.text
    limits = response.json()["meta"]["limits"]
    assert limits["quota_mode"] == "UNLIMITED"
    assert limits["quota_limit"] is None and limits["remaining"] is None
    assert limits["used_quantity"] == 1 and limits["quota_exhausted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["EXPIRED", "SUSPENDED", "CANCELLED"])
async def test_history_is_readable_with_its_original_lifecycle_status(usage_http, status):
    c = usage_http
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        status=status, valid_until=NOW,
    ))
    c.sync.commit()
    response = await get(c)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == status
    assert response.json()["meta"]["limits"]["period_ended"] is True
    assert response.json()["meta"]["limits"]["within_period"] is False


@pytest.mark.asyncio
async def test_foreign_and_missing_entitlements_have_identical_safe_errors(usage_http):
    c = usage_http
    foreign = await get(c, UUID(int=2))
    missing = await get(c, uuid4())
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    assert foreign.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_admin_needs_current_explicit_subscription_read_permission(usage_http):
    c = usage_http
    c.access = context(c.actor, "ADMIN")
    denied = await get(c)
    assert denied.status_code == 403, denied.text
    c.counter_repository.lookup_entitlement_usage.assert_not_awaited()
    c.assignments = (assignment(c.actor),)
    allowed = await get(c)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.asyncio
async def test_global_claims_do_not_replace_tenant_read_authority(usage_http):
    c = usage_http
    c.actor = replace(
        c.actor, roles=("super_admin",),
        permissions=(routes.SUBSCRIPTION_READ_PERMISSION,),
    )
    c.access = context(c.actor, None)
    response = await get(c)
    assert response.status_code == 403, response.text
    c.counter_repository.lookup_entitlement_usage.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    {"tenant_id": str(uuid4())},
    {"user_id": str(uuid4())},
    {"limit": 1},
    {"cursor": "position"},
])
async def test_query_selectors_are_rejected_before_usage_read(usage_http, query):
    c = usage_http
    response = await get(c, params=query)
    assert response.status_code == 422, response.text
    c.counter_reader.read_usage_for_actor.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_uuid_does_not_reach_usage_read(usage_http):
    c = usage_http
    response = await get(c, "invalid-uuid")
    assert response.status_code == 422, response.text
    c.counter_reader.read_usage_for_actor.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_rate_limit_precedes_usage_read(usage_http):
    c = usage_http
    c.rates.ensure_authenticated_user_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await get(c)
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    c.counter_reader.read_usage_for_actor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission"])
async def test_authority_loss_after_sql_is_denied_and_rolled_back(usage_http, failure):
    c = usage_http
    original = c.counter_repository.lookup_entitlement_usage

    async def changed(**values):
        row = await original(**values)
        if failure == "membership":
            c.member = False
        else:
            c.access = context(c.actor, None)
        return row

    c.counter_repository.lookup_entitlement_usage = AsyncMock(side_effect=changed)
    response = await get(c)
    assert response.status_code == 403, response.text
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tenant", "user", "entitlement", "limits"])
async def test_inconsistent_response_context_is_sanitized(usage_http, failure):
    c = usage_http
    original = c.counter_reader.read_usage_for_actor

    async def changed(**values):
        result = await original(**values)
        if failure == "tenant":
            return replace(result, tenant_id=uuid4())
        if failure == "user":
            return replace(result, user_id=uuid4())
        if failure == "entitlement":
            return replace(result, entitlement=replace(result.entitlement, id=uuid4()))
        return replace(result, limits=replace(result.limits, remaining=123))

    c.counter_reader.read_usage_for_actor = AsyncMock(side_effect=changed)
    response = await get(c)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"


@pytest.mark.asyncio
async def test_private_repository_details_are_not_returned(usage_http):
    c = usage_http
    c.counter_repository.lookup_entitlement_usage.side_effect = RuntimeError(
        "private ledger connection detail",
    )
    response = await get(c)
    assert response.status_code == 500, response.text
    assert "private ledger connection detail" not in response.text
    assert c.session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "expired", "valid"])
async def test_standard_platform_bearer_authentication_is_preserved(usage_http, kind, monkeypatch):
    class UsageJwtDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(NOW.timestamp(), tz)

    monkeypatch.setattr(pyjwt_impl, "datetime", UsageJwtDatetime)
    c = usage_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-entitlement-usage-http-" + "x" * 40,
        issuer="local-usage-tests", audience="local-usage-tests",
        access_ttl_seconds=300,
    )
    c.app.dependency_overrides[get_access_token_codec] = lambda: codec
    c.app.dependency_overrides[get_api_identity_service] = lambda: c.counter_identity
    headers = {}
    if kind == "invalid":
        headers["Authorization"] = "Bearer invalid"
    elif kind in ("identity_only", "expired", "valid"):
        issued_at = UsageJwtDatetime.now(UTC)
        if kind == "expired":
            issued_at -= timedelta(seconds=301)
        tenant_id = None if kind == "identity_only" else c.actor.tenant_id
        token = codec.issue_access_token(
            user_id=c.actor.user_id, tenant_id=tenant_id, now=issued_at,
        )
        if kind == "expired":
            with pytest.raises(ApiAuthenticationError):
                codec.decode_access_token(token)
        else:
            claims = codec.decode_access_token(token)
            assert (claims.user_id, claims.tenant_id) == (c.actor.user_id, tenant_id)
        headers["Authorization"] = "Bearer " + token
    response = await get(c, headers=headers)
    assert response.status_code == (200 if kind == "valid" else 401), response.text
    if kind != "valid":
        c.counter_reader.read_usage_for_actor.assert_not_awaited()


def test_openapi_describes_only_the_explicit_read_with_exact_quota_bounds(usage_http):
    schema = usage_http.app.openapi()
    path = "/api/v1/platform/entitlements/{module_code}/{entitlement_id}"
    assert set(schema["paths"][path]) == {"get"}
    operation = schema["paths"][path]["get"]
    assert operation["x-required-platform-permission"] == routes.SUBSCRIPTION_READ_PERMISSION
    assert operation["x-idempotency-key-required"] is False
    assert {"BearerAuth": []} in operation["security"]
    assert {item["name"] for item in operation["parameters"]} == {
        "module_code", "entitlement_id",
    }
    assert "404" in operation["responses"]
    props = schema["components"]["schemas"]["PlatformEntitlementUsageLimitsData"]["properties"]
    for name in ("quota_limit", "remaining"):
        integer = next(
            branch for branch in props[name]["anyOf"]
            if branch.get("type") == "integer"
        )
        assert type(integer["maximum"]) is int
        assert integer["maximum"] == 2**63 - 1
    assert "maximum" not in props["used_quantity"]
