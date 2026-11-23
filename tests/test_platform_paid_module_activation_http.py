"""Registered paid activation HTTP using the real local atomic workflow."""
# CON_B014_PAID_ACTIVATION_HTTP_V1
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import jwt.api_jwt as pyjwt_impl
import pytest
from fastapi import Depends
from sqlalchemy import select, update

from api.app import create_app
from api.auth import get_current_actor, get_access_token_codec, get_api_identity_service
from api.dependencies import get_api_session, get_api_request_rate_limit_service
from api.security import AccessTokenCodec
from api.settings import ApiConfigurationError
from api.routes import platform_paid_module_activation as routes
from services.api_rate_limits import ApiRequestRateLimitExceededError
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import NOW, access_case
from test_platform_module_bank_transfer import bank_case
from test_platform_paid_module_activation import paid_case
from test_platform_manual_module_access_workflow import workflow_case
from test_platform_paid_module_activation_workflow import (
    paid_workflow_case, request as activation_request, counts,
)

BASE = "/api/v1/platform/entitlements/CONSTRUCTION/bank-transfer"


@pytest.fixture
def paid_http(paid_workflow_case):
    c = paid_workflow_case
    c.actor = replace(c.actor, roles=("super_admin",), active_role="super_admin")
    c.fresh = c.actor
    c.app = create_app()
    c.rates = NS(ensure_admin_api_allowed=AsyncMock())
    c.paid_workflow.create = AsyncMock(wraps=c.paid_workflow.create)

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def workflow(session=Depends(get_api_session)):
        assert session is c.session
        return c.paid_workflow

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_api_session] = local_session
    c.app.dependency_overrides[routes.get_paid_activation_workflow] = workflow
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    return c


def body(c, **changes):
    command = activation_request(c)
    payment = command.payment
    result = {
        "tenant_id": str(payment.tenant_id),
        "plan_id": str(payment.plan_id),
        "amount": str(payment.amount),
        "currency": payment.currency,
        "paid_at": payment.paid_at.isoformat(),
        "period_start": payment.period_start.isoformat(),
        "period_end": payment.period_end.isoformat() if payment.period_end else None,
        "payment_reference": payment.payment_reference,
        "post_expiry_policy": command.post_expiry_policy,
    }
    result.update(changes)
    return result


async def post(c, *, payload=None, key="paid-http-key", headers=None, params=None, path=BASE):
    selected = [("X-Request-ID", "paid-activation-http")]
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
async def test_registered_post_commits_payment_access_audits_and_receipt(paid_http):
    c = paid_http
    response = await post(c)
    assert response.status_code == 201, response.text
    value = response.json()
    payment = value["data"]["payment"]
    access = value["data"]["entitlement"]
    assert payment["tenant_id"] == access["tenant_id"] == str(c.target)
    assert payment["plan_id"] == access["plan_id"] == str(c.plan_id)
    assert payment["amount"] == "99.90"
    assert payment["payment_method"] == "bank_transfer"
    assert access["source_type"] == "PAID_OFFLINE"
    assert access["quota_override"] == 25
    assert value["meta"]["quota_mode"] == "LIMITED"
    assert value["request_id"] == "paid-activation-http"
    assert counts(c) == (1, 2, 2, 1) and c.commits == 1
    events = c.sync.execute(select(c.audits)).mappings().all()
    assert {str(item["id"]) for item in events} == {
        value["meta"]["payment_audit_event_id"],
        value["meta"]["access_audit_event_id"],
    }
    assert all(item["trace_id"] == "paid-activation-http" for item in events)
    assert "Explicit bank transfer reference" not in response.text
    assert "metadata" not in payment and "provider_payment_id" not in payment
    assert response.headers["cache-control"] == "private, no-store"
    c.rates.ensure_admin_api_allowed.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, actor_user_id=c.actor.user_id,
    )


@pytest.mark.asyncio
async def test_http_replay_returns_original_paid_result_without_second_effect(paid_http):
    c = paid_http
    first = await post(c)
    second = await post(c)
    assert first.status_code == second.status_code == 201, second.text
    assert first.json() == second.json()
    assert counts(c) == (1, 2, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"amount": "100.00"},
    {"tenant_id": str(uuid4())},
    {"plan_id": str(uuid4())},
    {"payment_reference": "Another bank transfer"},
])
async def test_changed_valid_payload_with_reused_key_is_409(paid_http, changes):
    c = paid_http
    assert (await post(c)).status_code == 201
    response = await post(c, payload=body(c, **changes))
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert counts(c) == (1, 2, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, limit", [
    ("LIMITED", 0), ("LIMITED", 2**63 - 1), ("UNLIMITED", None),
])
async def test_exact_limits_and_explicit_nullable_end_survive_http(paid_http, mode, limit):
    c = paid_http
    c.sync.execute(update(c.plan_table).values(quota_mode=mode, quota_limit=limit))
    c.sync.commit()
    response = await post(c, payload=body(c, period_end=None))
    assert response.status_code == 201, response.text
    value = response.json()
    assert value["data"]["entitlement"]["quota_override"] == limit
    assert value["data"]["entitlement"]["valid_until"] is None
    assert value["meta"]["quota_mode"] == mode


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"amount": 99.90}, {"amount": True}, {"amount": "0"},
    {"amount": "0.001"}, {"amount": "10000000000.00"},
    {"currency": "ZZZ"}, {"payment_reference": " "},
    {"paid_at": "2026-11-16T12:00:00"},
    {"period_end": "2000-01-01T00:00:00Z"},
    {"source_type": "PAID_AUTOMATIC"},
    {"quota_override": 999}, {"created_by_user_id": str(uuid4())},
])
async def test_invalid_or_injected_facts_do_not_reach_workflow(paid_http, changes):
    c = paid_http
    response = await post(c, payload=body(c, **changes))
    assert response.status_code == 422, response.text
    c.paid_workflow.create.assert_not_awaited()
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_other_roles_cannot_confirm_module_payment(paid_http, role):
    c = paid_http
    c.actor = replace(c.actor, roles=(role,))
    c.fresh = c.actor
    response = await post(c)
    assert response.status_code == 403, response.text
    c.paid_workflow.create.assert_not_awaited()
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
async def test_stale_super_admin_claim_still_requires_database_assignment(paid_http):
    c = paid_http
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    response = await post(c)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", " ", "x" * 256])
async def test_required_key_precedes_workflow(paid_http, key):
    c = paid_http
    assert (await post(c, key=key)).status_code == 422
    c.paid_workflow.create.assert_not_awaited()
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
async def test_duplicate_key_header_and_query_selectors_are_rejected(paid_http):
    c = paid_http
    assert (await post(c, headers=[("Idempotency-Key", "second-key")])).status_code == 422
    assert (await post(c, params={"tenant_id": str(c.target)})).status_code == 422
    c.paid_workflow.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_admin_rate_limit_blocks_financial_workflow(paid_http):
    c = paid_http
    c.rates.ensure_admin_api_allowed.side_effect = ApiRequestRateLimitExceededError()
    response = await post(c)
    assert response.status_code == 429
    c.paid_workflow.create.assert_not_awaited()
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "identity_only", "expired", "valid"])
async def test_standard_platform_bearer_is_preserved(paid_http, kind, monkeypatch):
    class PaidJwtDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(NOW.timestamp(), tz)

    c = paid_http
    c.app.dependency_overrides.pop(get_current_actor)
    codec = AccessTokenCodec(
        secret="local-paid-http-secret-" + "x" * 40,
        issuer="local-paid-tests", audience="local-paid-tests",
        access_ttl_seconds=300,
    )
    c.app.dependency_overrides[get_access_token_codec] = lambda: codec
    c.app.dependency_overrides[get_api_identity_service] = lambda: c.identity
    headers = {}
    if kind == "invalid":
        headers["Authorization"] = "Bearer invalid"
    elif kind in ("identity_only", "expired", "valid"):
        issued_at = NOW
        if kind == "expired":
            issued_at -= timedelta(seconds=codec.access_ttl_seconds + 1)
        token = codec.issue_access_token(
            user_id=c.actor.user_id,
            tenant_id=None if kind == "identity_only" else c.actor.tenant_id,
            now=issued_at,
        )
        headers["Authorization"] = "Bearer " + token
    monkeypatch.setattr(pyjwt_impl, "datetime", PaidJwtDatetime)
    response = await post(c, headers=headers)
    assert response.status_code == (201 if kind == "valid" else 401), response.text
    if kind != "valid":
        c.paid_workflow.create.assert_not_awaited()
        assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
async def test_missing_target_rolls_back_reserved_receipt(paid_http):
    c = paid_http
    response = await post(c, payload=body(c, tenant_id=str(uuid4())))
    assert response.status_code == 404, response.text
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
async def test_access_audit_failure_rolls_back_payment_and_receipt(paid_http):
    c = paid_http
    original = c.events.create_event

    async def failing(**kwargs):
        audit = await original(**kwargs)
        if kwargs["event_type"] == "platform_module_access_activated":
            raise RuntimeError("private paid audit detail")
        return audit

    c.events.create_event = AsyncMock(side_effect=failing)
    response = await post(c)
    assert response.status_code == 500, response.text
    assert "private paid audit detail" not in response.text
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
async def test_configuration_error_is_sanitized_503(paid_http, monkeypatch):
    c = paid_http
    c.app.dependency_overrides.pop(routes.get_paid_activation_workflow)

    def unavailable():
        raise ApiConfigurationError("private encryption detail")

    monkeypatch.setattr(
        routes.ApiIdempotencySettings, "from_env", staticmethod(unavailable),
    )
    response = await post(c)
    assert response.status_code == 503, response.text
    assert "private encryption detail" not in response.text
    assert counts(c) == (0, 1, 0, 0)


def test_openapi_preserves_existing_route_and_describes_paid_command(paid_http):
    schema = paid_http.app.openapi()
    root = "/api/v1/platform/entitlements/{module_code}"
    path = root + "/bank-transfer"
    assert set(schema["paths"][root]) == {"get", "post"}
    operation = schema["paths"][path]["post"]
    assert operation["x-idempotency-key-required"] is True
    assert operation["x-required-platform-role"] == "super_admin"
    assert {"BearerAuth": []} in operation["security"]
    header = next(p for p in operation["parameters"] if p["name"] == "Idempotency-Key")
    assert header["required"] is True and header["in"] == "header"
    amount = schema["components"]["schemas"]["PaidBankTransferBody"]["properties"]["amount"]
    assert amount["type"] == "string"
    quota = schema["components"]["schemas"]["PlatformModuleEntitlementData"]["properties"]["quota_override"]
    branch = next(item for item in quota["anyOf"] if item.get("type") == "integer")
    assert type(branch["maximum"]) is int and branch["maximum"] == 2**63 - 1
    assert {"201", "401", "403", "404", "409", "422", "429", "503"} <= set(operation["responses"])
