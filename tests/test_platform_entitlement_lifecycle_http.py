"""Registered lifecycle HTTP using the real local atomic workflow."""
# CON_B017_LIFECYCLE_HTTP_V1
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import update

from api.app import create_app
from api.auth import get_current_actor, get_access_token_codec, get_api_identity_service
from api.dependencies import get_api_session, get_api_request_rate_limit_service
from api.security import AccessTokenCodec
from api.settings import ApiConfigurationError, ApiSubscriptionSettings
from api.routes import platform_entitlement_lifecycle as routes
from services.api_rate_limits import ApiRequestRateLimitExceededError
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_entitlement_lifecycle import lifecycle_case, seed, stored, audits
from test_platform_entitlement_period import period_case
from test_platform_manual_module_access_workflow import workflow_case
from test_platform_entitlement_lifecycle_workflow import (
    lifecycle_workflow_case, receipts,
)

ROOT = "/api/v1/platform/entitlements"


@pytest.fixture
def lifecycle_http(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    c.before = seed(c)
    c.actor = replace(c.actor, roles=("super_admin",), active_role="super_admin")
    c.fresh = c.actor
    c.app = create_app()
    c.rates = NS(ensure_admin_api_allowed=AsyncMock())
    c.lifecycle_workflow.execute = AsyncMock(wraps=c.lifecycle_workflow.execute)

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def workflow(session=Depends(get_api_session)):
        assert session is c.session
        return c.lifecycle_workflow

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_entitlement_lifecycle_workflow] = workflow
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


def prepare(c, **changes):
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == c.before["id"],
    ).values(**changes))
    c.sync.commit()
    c.sync.begin()
    c.before = {**c.before, **changes}


def body(c, operation="suspend", **changes):
    value = {
        "tenant_id": str(c.target),
        "expected_row_version": c.before["row_version"],
        "reason": "Explicit HTTP lifecycle reason",
    }
    if operation == "period":
        value["valid_until"] = (NOW + timedelta(days=60)).isoformat()
    value.update(changes)
    return value


async def send(
    c, *, operation="suspend", payload=None, key="lifecycle-http-key",
    headers=None, params=None, module="CONSTRUCTION", entitlement_id=None,
):
    selected = [("X-Request-ID", "lifecycle-http-test")]
    if key is not None:
        selected.append(("Idempotency-Key", key))
    if headers:
        selected.extend(headers.items() if isinstance(headers, dict) else headers)
    path = f"{ROOT}/{module}/{entitlement_id or c.before['id']}/{operation}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(
            "PATCH" if operation == "period" else "POST",
            path, headers=selected, params=params,
            json=body(c, operation) if payload is None else payload,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,initial,target", [
    ("suspend", "ACTIVE", "SUSPENDED"),
    ("resume", "SUSPENDED", "ACTIVE"),
    ("revoke", "ACTIVE", "CANCELLED"),
    ("period", "ACTIVE", "ACTIVE"),
])
async def test_registered_operations_commit_change_audit_and_receipt(
    lifecycle_http, operation, initial, target,
):
    c = lifecycle_http
    if initial != "ACTIVE":
        prepare(c, status=initial)
    response = await send(c, operation=operation)
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["data"]["id"] == str(c.before["id"])
    assert value["data"]["tenant_id"] == str(c.target)
    assert value["data"]["module_code"] == "CONSTRUCTION"
    assert value["data"]["status"] == target
    assert value["data"]["row_version"] == 2
    assert value["data"]["quota_override"] == c.before["quota_override"]
    assert value["meta"]["changed"] is True
    assert value["meta"]["audit_event_id"] == str(audits(c)[0]["id"])
    assert value["request_id"] == "lifecycle-http-test"
    assert "reason" not in value["data"]
    assert "created_by_user_id" not in value["data"]
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert len(audits(c)) == len(receipts(c)) == c.commits == 1
    c.rates.ensure_admin_api_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, actor_user_id=c.actor.user_id,
    )


@pytest.mark.asyncio
async def test_replay_does_not_restore_later_resource_state(lifecycle_http):
    c = lifecycle_http
    first = await send(c)
    assert first.status_code == 200, first.text
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == c.before["id"],
    ).values(status="CANCELLED", row_version=3))
    c.sync.commit()
    second = await send(c)
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    assert stored(c, c.before["id"])["status"] == "CANCELLED"
    assert stored(c, c.before["id"])["row_version"] == 3
    assert len(audits(c)) == len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_optional_key_and_stale_version_without_receipt(lifecycle_http):
    c = lifecycle_http
    first = await send(c, key=None)
    assert first.status_code == 200, first.text
    assert len(receipts(c)) == 0 and len(audits(c)) == 1
    second = await send(c, key=None)
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "ENTITLEMENT_CONFLICT"
    assert len(receipts(c)) == 0 and len(audits(c)) == 1


@pytest.mark.asyncio
async def test_current_noop_preserves_bigint_and_has_no_audit(lifecycle_http):
    c = lifecycle_http
    prepare(c, status="SUSPENDED", row_version=2**63 - 1)
    response = await send(c)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["row_version"] == 2**63 - 1
    assert response.json()["meta"] == {"changed": False, "audit_event_id": None}
    assert audits(c) == []


@pytest.mark.asyncio
async def test_changed_payload_with_same_key_is_409(lifecycle_http):
    c = lifecycle_http
    assert (await send(c)).status_code == 200
    response = await send(c, payload=body(c, reason="A different command"))
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(audits(c)) == len(receipts(c)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"expected_row_version": True},
    {"expected_row_version": "1"},
    {"expected_row_version": 1.0},
    {"expected_row_version": 0},
    {"expected_row_version": 2**63},
    {"reason": " "},
    {"status": "ACTIVE"},
    {"quota_override": 999},
    {"plan_id": str(uuid4())},
    {"created_by_user_id": str(uuid4())},
    {"grace_period_seconds": 60},
    {"action": "REVOKE"},
])
async def test_invalid_or_extra_fields_do_not_reach_workflow(lifecycle_http, changes):
    c = lifecycle_http
    response = await send(c, payload=body(c, **changes))
    assert response.status_code == 422, response.text
    c.lifecycle_workflow.execute.assert_not_awaited()
    assert stored(c, c.before["id"]) == c.before
    assert audits(c) == [] and receipts(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "naive", "number"])
async def test_period_requires_explicit_aware_date_or_null(lifecycle_http, kind):
    c = lifecycle_http
    payload = body(c, "period")
    if kind == "missing":
        payload.pop("valid_until")
    elif kind == "naive":
        payload["valid_until"] = "2026-12-01T12:00:00"
    else:
        payload["valid_until"] = 1796126400
    response = await send(c, operation="period", payload=payload)
    assert response.status_code == 422, response.text
    c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_null_can_extend_current_period(lifecycle_http):
    c = lifecycle_http
    response = await send(c, operation="period", payload=body(c, "period", valid_until=None))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["valid_until"] is None
    assert response.json()["data"]["quota_override"] == c.before["quota_override"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", " ", "x" * 256])
async def test_invalid_optional_key_is_rejected(lifecycle_http, key):
    c = lifecycle_http
    response = await send(c, key=key)
    assert response.status_code == 422, response.text
    c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_headers_and_query_selectors_are_rejected(lifecycle_http):
    c = lifecycle_http
    duplicate = await send(c, headers=[("Idempotency-Key", "another-key")])
    assert duplicate.status_code == 422, duplicate.text
    query = await send(c, params={"tenant_id": str(c.target)})
    assert query.status_code == 422, query.text
    c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["foreign", "missing"])
async def test_foreign_and_missing_entitlements_are_safely_404(lifecycle_http, kind):
    c = lifecycle_http
    if kind == "foreign":
        response = await send(c, payload=body(c, tenant_id=str(c.actor.tenant_id)))
    else:
        response = await send(c, entitlement_id=uuid4())
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    assert stored(c, c.before["id"]) == c.before
    assert audits(c) == [] and receipts(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_other_roles_are_denied_before_workflow(lifecycle_http, role):
    c = lifecycle_http
    c.actor = replace(c.actor, roles=(role,), active_role=role)
    response = await send(c)
    assert response.status_code == 403, response.text
    c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_claim_does_not_replace_current_canonical_authority(lifecycle_http):
    c = lifecycle_http
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    response = await send(c)
    assert response.status_code == 403, response.text
    assert stored(c, c.before["id"]) == c.before
    assert audits(c) == [] and receipts(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "valid"])
async def test_standard_platform_bearer_is_preserved(lifecycle_http, kind):
    c = lifecycle_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-lifecycle-http-secret-" + "x" * 40,
        issuer="local-lifecycle-tests", audience="local-lifecycle-tests",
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
    response = await send(c, headers=headers)
    assert response.status_code == (200 if kind == "valid" else 401), response.text
    if kind != "valid":
        c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_admin_rate_limit_precedes_workflow(lifecycle_http):
    c = lifecycle_http
    c.rates.ensure_admin_api_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await send(c)
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_module_is_not_accepted(lifecycle_http):
    c = lifecycle_http
    response = await send(c, module="OTHER")
    assert response.status_code == 403, response.text
    c.lifecycle_workflow.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_failure_is_sanitized_and_rolls_back_everything(lifecycle_http):
    c = lifecycle_http
    original = c.events.create_event

    async def failing(**kwargs):
        await original(**kwargs)
        raise RuntimeError("private lifecycle database detail")

    c.events.create_event = failing
    response = await send(c)
    assert response.status_code == 500, response.text
    assert "private lifecycle database detail" not in response.text
    assert stored(c, c.before["id"]) == c.before
    assert audits(c) == [] and receipts(c) == []


@pytest.mark.asyncio
async def test_keyed_configuration_failure_is_sanitized_503(lifecycle_http, monkeypatch):
    c = lifecycle_http
    c.app.dependency_overrides.pop(routes.get_entitlement_lifecycle_workflow)
    monkeypatch.setattr(
        routes.ApiSubscriptionSettings, "from_env",
        staticmethod(lambda: ApiSubscriptionSettings(grace_period_seconds=0)),
    )

    def unavailable():
        raise ApiConfigurationError("private encryption configuration detail")

    monkeypatch.setattr(
        routes.ApiIdempotencySettings, "from_env", staticmethod(unavailable),
    )
    response = await send(c)
    assert response.status_code == 503, response.text
    assert "private encryption configuration detail" not in response.text


@pytest.mark.asyncio
async def test_no_key_composition_passes_server_grace_without_loading_encryption(
    lifecycle_http, monkeypatch,
):
    c = lifecycle_http
    c.app.dependency_overrides.pop(routes.get_entitlement_lifecycle_workflow)
    captured = {}

    def builder(session, **values):
        assert session is c.session
        captured.update(values)
        return c.lifecycle_workflow

    def forbidden_key_load():
        raise AssertionError("No-key operation must not load encryption settings.")

    monkeypatch.setattr(
        routes.ApiSubscriptionSettings, "from_env",
        staticmethod(lambda: ApiSubscriptionSettings(grace_period_seconds=72)),
    )
    monkeypatch.setattr(
        routes.ApiIdempotencySettings, "from_env", staticmethod(forbidden_key_load),
    )
    monkeypatch.setattr(routes, "build_platform_entitlement_lifecycle_workflow", builder)
    response = await send(c, key=None)
    assert response.status_code == 200, response.text
    assert captured == {
        "idempotency_encryption_key": None,
        "grace_period_seconds": 72,
    }
    assert receipts(c) == []


def test_openapi_describes_four_operations_and_preserves_existing_routes(lifecycle_http):
    schema = lifecycle_http.app.openapi()
    root = ROOT + "/{module_code}"
    assert set(schema["paths"][root]) == {"get", "post"}
    assert "post" in schema["paths"][root + "/bank-transfer"]
    for suffix, method in (
        ("suspend", "post"), ("resume", "post"),
        ("revoke", "post"), ("period", "patch"),
    ):
        path = root + "/{entitlement_id}/" + suffix
        operation = schema["paths"][path][method]
        assert operation["x-required-platform-role"] == "super_admin"
        assert operation["x-idempotency-key-required"] is False
        assert {"BearerAuth": []} in operation["security"]
        header = next(p for p in operation["parameters"] if p["name"] == "Idempotency-Key")
        assert header["required"] is False
        assert {"200", "401", "403", "404", "409", "422", "429", "503"} <= set(operation["responses"])
    for name in ("EntitlementLifecycleBody", "EntitlementPeriodBody"):
        component = schema["components"]["schemas"][name]
        version = component["properties"]["expected_row_version"]
        assert type(version["maximum"]) is int and version["maximum"] == 2**63 - 1
        assert "expected_row_version" in component["required"]
        assert component["additionalProperties"] is False
    assert "valid_until" in schema["components"]["schemas"]["EntitlementPeriodBody"]["required"]


@pytest.mark.asyncio
async def test_management_read_returns_only_selected_construction_versions(lifecycle_http):
    from services.platform_entitlement_lifecycle import EntitlementManagementReader

    c = lifecycle_http
    prepare(c, row_version=7)
    seed(c, tenant_id=c.actor.tenant_id, row_version=9)
    seed(c, module_id=uuid4(), row_version=12)
    reader = EntitlementManagementReader(
        repository=c.lifecycle_repository, admin_policy=c.policy, clock=lambda: NOW,
    )
    c.app.dependency_overrides[routes.get_entitlement_management_reader] = lambda: reader

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        endpoint = f"{ROOT}/CONSTRUCTION/organizations/{c.target}/entitlements"
        first = await client.get(endpoint, params={"limit": 1})
        assert first.status_code == 200, first.text
        assert first.headers["cache-control"] == "private, no-store"
        meta = first.json()["meta"]
        assert meta["tenant_id"] == str(c.target) and meta["module_id"] == str(c.module)
        cursor = meta["pagination"]["next_cursor"]
        assert cursor == first.json()["data"][0]["id"]
        second = await client.get(endpoint, params={"limit": 1, "cursor": cursor})
        assert second.status_code == 200, second.text
        items = first.json()["data"] + second.json()["data"]
        assert {row["id"]: row["row_version"] for row in items} == {
            str(c.free_id): 1, str(c.before["id"]): 7,
        }
        assert all(row["tenant_id"] == str(c.target) for row in items)
        assert all("reason" not in row and "notes" not in row for row in items)
        assert second.json()["meta"]["pagination"]["next_cursor"] is None

        missing = await client.get(f"{ROOT}/CONSTRUCTION/organizations/{uuid4()}/entitlements")
        assert missing.status_code == 404
        c.fresh = replace(c.actor, roles=("admin",), active_role="admin")
        denied = await client.get(endpoint, params={"cursor": cursor})
        assert denied.status_code == 403
        assert c.commits == 0 and not audits(c) and not receipts(c)
