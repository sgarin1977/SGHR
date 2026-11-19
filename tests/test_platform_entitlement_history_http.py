"""Registered privileged history HTTP with the real local reader."""
# CON_B018_ENTITLEMENT_HISTORY_HTTP_V1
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
from api.security import AccessTokenCodec
from api.routes import platform_entitlement_history as routes
from services.api_rate_limits import ApiRequestRateLimitExceededError
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case
from test_platform_entitlement_lifecycle import lifecycle_case
from test_platform_entitlement_history import (
    history_case, add, seal, audit_count,
)

ROOT = "/api/v1/platform/entitlements"


@pytest.fixture
def history_http(history_case):
    c = history_case
    c.actor = replace(c.actor, roles=("super_admin",), active_role="super_admin")
    c.fresh = c.actor
    c.app = create_app()
    c.rates = NS(ensure_admin_api_allowed=AsyncMock())
    c.history_service.read = AsyncMock(wraps=c.history_service.read)
    c.history_repository.list_history = AsyncMock(wraps=c.history_repository.list_history)

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def reader(session=Depends(get_api_session)):
        assert session is c.session
        return c.history_service

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_entitlement_history_reader] = reader
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


async def get(c, *, params=None, headers=None, module="CONSTRUCTION", include_tenant=True):
    query = {"tenant_id": str(c.target)} if include_tenant else {}
    if isinstance(params, dict):
        query.update(params)
    elif params is not None:
        query = list(query.items()) + params
    selected = {"X-Request-ID": "history-http-test"}
    if headers:
        selected.update(headers)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            f"{ROOT}/{module}/history", params=query, headers=selected,
        )


@pytest.mark.asyncio
async def test_registered_static_history_route_returns_recorded_facts(history_http):
    c = history_http
    event_id = add(c)
    seal(c)
    transaction = c.sync.get_transaction()
    response = await get(c)
    assert response.status_code == 200, response.text
    value = response.json()
    item = value["data"][0]
    assert item["id"] == str(event_id)
    assert item["tenant_id"] == str(c.target)
    assert item["entitlement_id"] == str(c.history_entitlement)
    assert item["actor_user_id"] == str(c.actor.user_id)
    assert item["recorded_before"] == {"status": "ACTIVE", "row_version": 1}
    assert item["recorded_after"] == {"status": "SUSPENDED", "row_version": 2}
    assert item["reason"] == "Recorded history reason"
    assert "payload" not in item and "trace_id" not in item
    assert value["meta"]["tenant_id"] == str(c.target)
    assert value["meta"]["pagination"]["next_cursor"] is None
    assert value["request_id"] == "history-http-test"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert c.sync.get_transaction() is transaction
    assert audit_count(c) == 1
    c.rates.ensure_admin_api_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, actor_user_id=c.actor.user_id,
    )


@pytest.mark.asyncio
async def test_stable_pages_and_exact_entitlement_filter(history_http):
    c = history_http
    for number in range(1, 6):
        add(c, identifier=UUID(int=number))
    add(c, identifier=UUID(int=6), entity_id=uuid4())
    seal(c)
    scope = {"entitlement_id": str(c.history_entitlement), "limit": 2}
    first = await get(c, params=scope)
    assert first.status_code == 200, first.text
    assert [UUID(item["id"]).int for item in first.json()["data"]] == [5, 4]
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    second = await get(c, params={**scope, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert [UUID(item["id"]).int for item in second.json()["data"]] == [3, 2]
    cursor = second.json()["meta"]["pagination"]["next_cursor"]
    third = await get(c, params={**scope, "cursor": cursor})
    assert third.status_code == 200, third.text
    assert [UUID(item["id"]).int for item in third.json()["data"]] == [1]
    assert third.json()["meta"]["pagination"]["next_cursor"] is None
    assert audit_count(c) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tenant", "entitlement"])
async def test_cursor_is_bound_to_requested_scope(history_http, change):
    c = history_http
    add(c, identifier=UUID(int=2))
    add(c, identifier=UUID(int=1))
    seal(c)
    first = await get(c, params={"limit": 1})
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    c.history_service.read.reset_mock()
    changed = (
        {"tenant_id": str(c.actor.tenant_id)}
        if change == "tenant" else {"entitlement_id": str(c.history_entitlement)}
    )
    response = await get(c, params={"limit": 1, "cursor": cursor, **changed})
    assert response.status_code == 422, response.text
    c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_cursor_does_not_replace_fresh_admin_authority(history_http):
    c = history_http
    add(c, identifier=UUID(int=2))
    add(c, identifier=UUID(int=1))
    seal(c)
    first = await get(c, params={"limit": 1})
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    c.history_repository.list_history.reset_mock()
    response = await get(c, params={"limit": 1, "cursor": cursor})
    assert response.status_code == 403, response.text
    c.history_repository.list_history.assert_not_awaited()
    assert audit_count(c) == 2


@pytest.mark.asyncio
async def test_legacy_absence_and_explicit_null_are_preserved(history_http):
    c = history_http
    add(c, event_type="platform_module_access_shortened", payload={
        "module_code": "CONSTRUCTION", "module_id": str(c.module),
        "previous_valid_until": None,
        "valid_until": "2026-12-01T12:00:00+00:00",
    })
    seal(c)
    response = await get(c)
    assert response.status_code == 200, response.text
    item = response.json()["data"][0]
    assert item["recorded_before"] == {"valid_until": None}
    assert "row_version" not in item["recorded_after"]
    assert "quota_override" not in item["recorded_after"]


@pytest.mark.asyncio
async def test_bootstrap_link_and_unknown_historical_module_id_are_preserved(history_http):
    c = history_http
    add(c, event_type="platform_organization_bootstrapped",
        entity_type="tenant", entity_id=c.target, payload={
            "operation": "construction_onboarding", "suite_code": "construction",
            "module_codes": ["construction.core"],
            "initial_free_pool_id": str(c.free_id), "initial_free_quota": 10,
        })
    seal(c)
    response = await get(c, params={"entitlement_id": str(c.free_id)})
    assert response.status_code == 200, response.text
    item = response.json()["data"][0]
    assert item["module_id"] is None
    assert item["recorded_before"] == {}
    assert item["recorded_after"] == {"quota_limit": 10}


@pytest.mark.asyncio
async def test_private_provider_payload_is_not_exposed(history_http):
    c = history_http
    add(c, payload={
        "module_code": "CONSTRUCTION", "module_id": str(c.module),
        "status": "ACTIVE",
        "raw_provider_payload": {"secret": "private-history-test-secret"},
        "source_reference": "private-history-test-secret",
    })
    seal(c)
    response = await get(c)
    assert response.status_code == 200, response.text
    assert "private-history-test-secret" not in response.text
    assert "raw_provider_payload" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 101}, {"limit": "true"},
    {"cursor": "not-a-json-cursor"}, {"cursor": "x" * 1025},
    {"tenant_id": "not-a-uuid"}, {"entitlement_id": "not-a-uuid"},
    {"user_id": str(uuid4())}, {"after_id": str(uuid4())},
])
async def test_invalid_selectors_do_not_reach_reader(history_http, params):
    c = history_http
    response = await get(c, params=params)
    assert response.status_code == 422, response.text
    c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_required_tenant_and_duplicate_parameters_are_rejected(history_http):
    c = history_http
    missing = await get(c, include_tenant=False)
    assert missing.status_code == 422, missing.text
    duplicate = await get(c, params=[("tenant_id", str(c.target))])
    assert duplicate.status_code == 422, duplicate.text
    c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_non_superadmin_roles_cannot_read_history(history_http, role):
    c = history_http
    c.actor = replace(c.actor, roles=(role,), active_role=role)
    response = await get(c)
    assert response.status_code == 403, response.text
    c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "valid"])
async def test_standard_bearer_authentication_is_preserved(history_http, kind):
    c = history_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-history-http-secret-" + "x" * 40,
        issuer="local-history-tests", audience="local-history-tests",
        access_ttl_seconds=300,
    )
    c.app.dependency_overrides[get_access_token_codec] = lambda: codec
    c.app.dependency_overrides[get_api_identity_service] = lambda: c.identity
    headers = {}
    if kind == "invalid":
        headers["Authorization"] = "Bearer invalid"
    elif kind in ("identity_only", "valid"):
        token = codec.issue_access_token(
            user_id=c.actor.user_id,
            tenant_id=None if kind == "identity_only" else c.actor.tenant_id,
        )
        headers["Authorization"] = "Bearer " + token
    response = await get(c, headers=headers)
    assert response.status_code == (200 if kind == "valid" else 401), response.text
    if kind != "valid":
        c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_admin_rate_limit_precedes_reader(history_http):
    c = history_http
    c.rates.ensure_admin_api_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await get(c)
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_modules_are_unavailable(history_http):
    c = history_http
    response = await get(c, module="OTHER")
    assert response.status_code == 403, response.text
    c.history_service.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_organization_is_404_and_read_creates_no_events(history_http):
    c = history_http
    add(c)
    seal(c)
    response = await get(c, params={"tenant_id": str(uuid4())})
    assert response.status_code == 404, response.text
    assert audit_count(c) == 1


@pytest.mark.asyncio
async def test_unexpected_and_cross_scope_results_are_sanitized(history_http):
    c = history_http
    add(c)
    seal(c)
    original = c.history_service.read

    async def foreign(**values):
        result = await original(**values)
        return replace(result, tenant_id=c.actor.tenant_id)

    c.history_service.read = foreign
    response = await get(c)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"

    c.history_service.read = AsyncMock(
        side_effect=RuntimeError("private history database detail"),
    )
    response = await get(c)
    assert response.status_code == 500, response.text
    assert "private history database detail" not in response.text


@pytest.mark.asyncio
async def test_reader_composition_failure_is_sanitized_503(history_http, monkeypatch):
    c = history_http
    c.app.dependency_overrides.pop(routes.get_entitlement_history_reader)

    def unavailable(_session):
        raise ValueError("private history configuration detail")

    monkeypatch.setattr(routes, "build_platform_entitlement_history_service", unavailable)
    response = await get(c)
    assert response.status_code == 503, response.text
    assert "private history configuration detail" not in response.text


def test_openapi_describes_history_and_preserves_existing_paths(history_http):
    schema = history_http.app.openapi()
    root = ROOT + "/{module_code}"
    assert set(schema["paths"][root]) == {"get", "post"}
    assert "get" in schema["paths"][root + "/{entitlement_id}"]
    assert "post" in schema["paths"][root + "/{entitlement_id}/suspend"]
    operation = schema["paths"][root + "/history"]["get"]
    assert operation["x-required-platform-role"] == "super_admin"
    assert operation["x-idempotency-key-required"] is False
    assert {"BearerAuth": []} in operation["security"]
    parameters = {p["name"]: p for p in operation["parameters"]}
    assert set(parameters) == {"module_code", "tenant_id", "entitlement_id", "limit", "cursor"}
    assert parameters["tenant_id"]["required"] is True
    assert parameters["cursor"]["required"] is False
    assert {"200", "401", "403", "404", "422", "429", "503"} <= set(operation["responses"])
    fields = schema["components"]["schemas"]["EntitlementHistoryData"]["properties"]
    assert "recorded_before" in fields and "recorded_after" in fields
    assert "payload" not in fields and "trace_id" not in fields
