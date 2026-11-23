"""Registered manual-access HTTP with real local workflow; no deployed claims."""
# CON_B007_MANUAL_ACCESS_HTTP_V1
from dataclasses import asdict, replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import select, update

from api.app import create_app
from api.auth import get_current_actor, get_access_token_codec, get_api_identity_service
from api.dependencies import get_api_session, get_api_request_rate_limit_service
from api.security import AccessTokenCodec
from api.settings import ApiConfigurationError
from api.routes import platform_manual_module_access as routes
from services.api_rate_limits import ApiRequestRateLimitExceededError
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, request
from test_platform_manual_module_access_workflow import workflow_case, counts

BASE = "/api/v1/platform/entitlements/CONSTRUCTION"


@pytest.fixture
def manual_http(workflow_case):
    c = workflow_case
    c.actor = replace(c.actor, roles=("super_admin",), active_role="super_admin")
    c.fresh = c.actor
    c.app = create_app()
    c.rates = NS(ensure_admin_api_allowed=AsyncMock())
    c.workflow.create = AsyncMock(wraps=c.workflow.create)

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def workflow(session=Depends(get_api_session)):
        assert session is c.session
        return c.workflow

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_manual_module_access_workflow] = workflow
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


def body(c, **changes):
    values = asdict(request(c))
    values["tenant_id"] = str(values["tenant_id"])
    for name in ("valid_from", "valid_until"):
        if values[name] is not None:
            values[name] = values[name].isoformat()
    values.update(changes)
    return values


async def post(c, *, payload=None, key="manual-http-key", headers=None, params=None, path=BASE):
    selected = [
        ("X-Request-ID", "manual-access-http"),
    ]
    if key is not None:
        selected.append(("Idempotency-Key", key))
    if headers:
        selected.extend(headers.items() if isinstance(headers, dict) else headers)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.post(
            path, json=body(c) if payload is None else payload,
            headers=selected, params=params,
        )


@pytest.mark.asyncio
async def test_registered_post_creates_correlated_access_with_existing_admin_rate_limit(manual_http):
    c = manual_http
    response = await post(c)
    assert response.status_code == 201, response.text
    value = response.json()
    assert value["data"]["tenant_id"] == str(c.target)
    assert value["data"]["module_code"] == "CONSTRUCTION"
    assert value["data"]["source_type"] == "MANUAL_FREE"
    assert value["data"]["quota_override"] == 25
    assert value["data"]["row_version"] == 1
    assert value["meta"]["quota_mode"] == "LIMITED"
    audit = c.sync.execute(select(c.audits)).mappings().one()
    assert value["meta"]["audit_event_id"] == str(audit["id"])
    assert value["data"]["id"] == str(audit["entity_id"])
    assert audit["trace_id"] == "manual-access-http"
    assert value["request_id"] == "manual-access-http"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert counts(c) == (2, 1, 1) and c.commits == 1
    c.rates.ensure_admin_api_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, actor_user_id=c.actor.user_id,
    )


@pytest.mark.asyncio
async def test_http_replay_returns_same_result_without_second_grant_or_audit(manual_http):
    c = manual_http
    first = await post(c)
    second = await post(c)
    assert first.status_code == second.status_code == 201, second.text
    assert first.json() == second.json()
    assert counts(c) == (2, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"quota_limit": 26},
    {"reason": "Another approved reason"},
    {"tenant_id": str(uuid4())},
])
async def test_changed_request_key_is_409_without_second_issue(manual_http, changes):
    c = manual_http
    assert (await post(c)).status_code == 201
    response = await post(c, payload=body(c, **changes))
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert counts(c) == (2, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,limit", [
    ("LIMITED", 0), ("LIMITED", 2**63 - 1), ("UNLIMITED", None),
])
async def test_exact_quota_and_explicit_nullable_end_survive_http(manual_http, mode, limit):
    c = manual_http
    response = await post(c, payload=body(
        c, quota_mode=mode, quota_limit=limit, valid_until=None,
    ))
    assert response.status_code == 201, response.text
    assert response.json()["data"]["quota_override"] == limit
    assert response.json()["data"]["valid_until"] is None
    assert response.json()["meta"]["quota_mode"] == mode


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "admin", "finance_admin", "client"])
async def test_organization_and_other_platform_roles_do_not_grant_manual_access(manual_http, role):
    c = manual_http
    c.actor = replace(c.actor, roles=(role,))
    c.fresh = c.actor
    response = await post(c)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "super_admin_role_required"
    c.workflow.create.assert_not_awaited()
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
async def test_claimed_super_admin_still_requires_current_database_assignment(manual_http):
    c = manual_http
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    response = await post(c)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"quota_limit": True}, {"quota_limit": 2**63}, {"quota_limit": -1},
    {"quota_mode": "UNLIMITED", "quota_limit": 10},
    {"source_type": "FREE"}, {"source_type": "PAID_AUTOMATIC"},
    {"source_type": "PAID_OFFLINE"}, {"reason": "  "},
    {"created_by_user_id": str(uuid4())}, {"status": "ACTIVE"},
    {"plan_id": str(uuid4())}, {"expected_row_version": 1},
    {"valid_from": "2026-11-16T12:00:00"},
])
async def test_invalid_or_extra_fields_do_not_reach_workflow(manual_http, changes):
    c = manual_http
    response = await post(c, payload=body(c, **changes))
    assert response.status_code == 422, response.text
    c.workflow.create.assert_not_awaited()
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", "  ", "x" * 256])
async def test_required_key_is_validated_before_workflow(manual_http, key):
    c = manual_http
    response = await post(c, key=key)
    assert response.status_code == 422, response.text
    c.workflow.create.assert_not_awaited()
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
async def test_duplicate_key_headers_are_rejected(manual_http):
    c = manual_http
    response = await post(c, headers=[("Idempotency-Key", "second-key")])
    assert response.status_code == 422, response.text
    c.workflow.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_query_selectors_are_rejected(manual_http):
    c = manual_http
    response = await post(c, params={"tenant_id": str(c.target)})
    assert response.status_code == 422, response.text
    c.workflow.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_admin_rate_limit_precedes_workflow(manual_http):
    c = manual_http
    c.rates.ensure_admin_api_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await post(c)
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    c.workflow.create.assert_not_awaited()
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "valid"])
async def test_standard_platform_bearer_authentication_is_preserved(manual_http, kind):
    c = manual_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-manual-access-http-secret-" + "x" * 40,
        issuer="local-manual-access-tests", audience="local-manual-access-tests",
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
    response = await post(c, headers=headers)
    assert response.status_code == (201 if kind == "valid" else 401), response.text
    if kind != "valid":
        c.workflow.create.assert_not_awaited()
        assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
async def test_missing_target_is_safe_not_found_and_rolls_back_receipt(manual_http):
    c = manual_http
    response = await post(c, payload=body(c, tenant_id=str(uuid4())))
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
async def test_audit_failure_is_sanitized_and_rolls_back_http_write(manual_http):
    c = manual_http
    c.events.create_event = AsyncMock(side_effect=RuntimeError("private audit detail"))
    response = await post(c)
    assert response.status_code == 500, response.text
    assert "private audit detail" not in response.text
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
async def test_configuration_failure_is_503_without_leaking_details(manual_http, monkeypatch):
    c = manual_http
    c.app.dependency_overrides.pop(routes.get_manual_module_access_workflow)

    def unavailable():
        raise ApiConfigurationError("private encryption configuration detail")

    monkeypatch.setattr(
        routes.ApiIdempotencySettings, "from_env", staticmethod(unavailable),
    )
    response = await post(c)
    assert response.status_code == 503, response.text
    assert "private encryption configuration detail" not in response.text
    assert counts(c) == (1, 0, 0)


def test_openapi_preserves_get_and_describes_guarded_post_with_exact_bigint(manual_http):
    schema = manual_http.app.openapi()
    path = "/api/v1/platform/entitlements/{module_code}"
    assert set(schema["paths"][path]) == {"get", "post"}
    read = schema["paths"][path]["get"]
    write = schema["paths"][path]["post"]
    assert read["x-idempotency-key-required"] is False
    assert write["x-idempotency-key-required"] is True
    assert write["x-required-platform-role"] == "super_admin"
    assert {"BearerAuth": []} in write["security"]
    header = next(
        item for item in write["parameters"]
        if item["name"] == "Idempotency-Key"
    )
    assert header["in"] == "header" and header["required"] is True
    properties = schema["components"]["schemas"]["ManualModuleAccessBody"]["properties"]
    quota = next(
        branch for branch in properties["quota_limit"]["anyOf"]
        if branch.get("type") == "integer"
    )
    assert type(quota["maximum"]) is int and quota["maximum"] == 2**63 - 1
    assert "201" in write["responses"] and "409" in write["responses"]


@pytest.mark.asyncio
async def test_admin_organization_selector_uses_existing_role_and_manual_access_statuses(manual_http, monkeypatch):
    from uuid import UUID

    from sqlalchemy import Column, MetaData, Table, Text, Uuid, insert

    from services.platform_manual_module_access import ManualAccessTargetsReader

    c = manual_http
    metadata = MetaData()
    targets = Table(
        "manual_access_selector_test", metadata,
        Column("id", Uuid, primary_key=True),
        Column("name", Text, nullable=False),
        Column("status", Text, nullable=False),
    )
    metadata.create_all(c.sync.connection())
    ids = [UUID(int=i) for i in range(1, 5)]
    statuses = ("active", "deleted", "paused", "suspended")
    c.sync.execute(insert(targets), [
        {"id": identifier, "name": f"Organization {index}", "status": status}
        for index, (identifier, status) in enumerate(zip(ids, statuses), 1)
    ])
    monkeypatch.setattr(c.access_repository, "tenants", targets)
    reader = ManualAccessTargetsReader(repository=c.access_repository, admin_policy=c.policy)
    c.app.dependency_overrides[routes.get_manual_access_targets_reader] = lambda: reader

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        endpoint = BASE + "/organizations"
        first = await client.get(endpoint, params={"limit": 2})
        assert first.status_code == 200, first.text
        assert first.headers["cache-control"] == "private, no-store"
        assert first.json()["data"] == [
            {"id": str(ids[0]), "name": "Organization 1", "status": "active"},
            {"id": str(ids[2]), "name": "Organization 3", "status": "paused"},
        ]
        cursor = first.json()["meta"]["pagination"]["next_cursor"]
        assert cursor == str(ids[2])
        second = await client.get(endpoint, params={"limit": 2, "cursor": cursor})
        assert second.status_code == 200, second.text
        assert [row["id"] for row in second.json()["data"]] == [str(ids[3])]
        assert second.json()["meta"]["pagination"]["next_cursor"] is None
        assert c.commits == 0

        duplicate = await client.get(endpoint, params=[("limit", "1"), ("limit", "2")])
        assert duplicate.status_code == 422
        c.fresh = replace(c.actor, roles=("admin",), active_role="admin")
        refused = await client.get(endpoint, params={"cursor": cursor})
        assert refused.status_code == 403
        assert "data" not in refused.json()
