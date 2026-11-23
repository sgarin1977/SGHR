"""The Telegram manual access client uses the reviewed Platform contract."""
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from services.construction.construction_api_client import (
    ConstructionApiClient, ConstructionApiClientError, PlatformApiClientSession,
)
from services.platform_subscription_admin_bot_api import grant_manual_access, prepare_manual_access


@pytest.fixture
def manual_command():
    tenant, user, target, right, module, audit = (uuid4() for _ in range(6))
    fields = {
        "source_type": "PARTNER",
        "valid_from": "2026-12-01T11:00:00+01:00",
        "valid_until": None,
        "quota_mode": "LIMITED",
        "quota_limit": 25,
        "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
        "reason": " Partner agreement ",
    }
    payload = prepare_manual_access(target, fields)
    assert payload["reason"] == "Partner agreement"
    result = {
        "data": {
            "id": str(right), "tenant_id": str(target), "module_id": str(module),
            "module_code": "CONSTRUCTION", "plan_id": None, "status": "ACTIVE",
            "source_type": "PARTNER", "valid_from": "2026-12-01T10:00:00Z",
            "valid_until": None, "quota_override": 25, "row_version": 1,
            "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
            "created_at": "2026-11-20T10:00:00Z", "updated_at": "2026-11-20T10:00:00Z",
        },
        "meta": {"audit_event_id": str(audit), "quota_mode": "LIMITED"},
        "request_id": "manual-access-bot",
    }
    return NS(tenant=tenant, user=user, target=target, fields=fields, payload=payload, result=result)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ("replay", "wrong_target", "wrong_session", "wrong_receipt"))
async def test_manual_access_uses_reviewed_target_session_and_key(manual_command, scenario):
    c = manual_command
    requests = []

    def respond(request):
        requests.append(request)
        if scenario == "wrong_receipt":
            c.result["data"]["tenant_id"] = str(uuid4())
        return httpx.Response(201, json=c.result)

    session = PlatformApiClientSession(
        uuid4() if scenario == "wrong_session" else c.user, c.tenant, SecretStr("test-token"),
    )
    async with httpx.AsyncClient(
        base_url="https://api.example.test", transport=httpx.MockTransport(respond),
    ) as http:
        api = NS(construction=ConstructionApiClient(http=http))
        entry = NS(
            _identity=Mock(), api=api, context=object(),
            sessions=NS(get=AsyncMock(return_value=session)),
        )
        values = {
            "telegram_user_id": 123, "user_id": c.user, "session_tenant_id": c.tenant,
            "target_tenant_id": uuid4() if scenario == "wrong_target" else c.target,
            "payload": c.payload, "idempotency_key": "reviewed-operation",
        }
        if scenario == "wrong_target":
            with pytest.raises(ValueError):
                await grant_manual_access(entry, **values)
            entry.sessions.get.assert_not_awaited()
            assert not requests
        elif scenario in ("wrong_session", "wrong_receipt"):
            with pytest.raises(ConstructionApiClientError) as caught:
                await grant_manual_access(entry, **values)
            assert caught.value.status_code == (403 if scenario == "wrong_session" else 502)
            assert len(requests) == (0 if scenario == "wrong_session" else 1)
        else:
            first = await grant_manual_access(entry, **values)
            second = await grant_manual_access(entry, **values)
            assert first == second and len(requests) == 2
            for request in requests:
                assert request.method == "POST"
                assert request.url.path == "/api/v1/platform/entitlements/CONSTRUCTION"
                assert request.headers["Idempotency-Key"] == "reviewed-operation"
                assert json.loads(request.content) == c.payload
            assert all(call.kwargs["tenant_id"] == c.tenant for call in entry.sessions.get.await_args_list)


def test_manual_access_review_rejects_additional_tenant_and_invalid_quota(manual_command):
    c = manual_command
    with pytest.raises(ValueError):
        prepare_manual_access(c.target, {**c.fields, "tenant_id": str(c.tenant)})
    with pytest.raises(ValueError):
        prepare_manual_access(c.target, {**c.fields, "quota_mode": "UNLIMITED"})
