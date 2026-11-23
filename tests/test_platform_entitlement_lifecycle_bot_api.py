"""Transport contract for Telegram entitlement lifecycle confirmations."""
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
from services.platform_subscription_admin_bot_api import apply_entitlement_action, prepare_entitlement_action


@pytest.mark.asyncio
@pytest.mark.parametrize("action,initial,result_status,end", [
    ("suspend", "ACTIVE", "SUSPENDED", None),
    ("resume", "SUSPENDED", "ACTIVE", None),
    ("revoke", "ACTIVE", "CANCELLED", None),
    ("period", "ACTIVE", "ACTIVE", "2026-12-10T10:00:00Z"),
    ("period", "SUSPENDED", "SUSPENDED", None),
])
async def test_reviewed_entitlement_lifecycle_uses_version_and_replays_same_key(action, initial, result_status, end):
    tenant, actor, target, module, right = (uuid4() for _ in range(5))
    version = 2**53 + 1
    snapshot = {
        "id": str(right), "tenant_id": str(target), "module_id": str(module),
        "module_code": "CONSTRUCTION", "plan_id": None, "status": initial,
        "source_type": "PARTNER", "valid_from": "2026-12-01T10:00:00Z",
        "valid_until": "2027-01-01T10:00:00Z", "quota_override": 25,
        "post_expiry_policy": "REQUIRE_SUBSCRIPTION", "row_version": version,
        "created_at": "2026-11-20T10:00:00Z", "updated_at": "2026-11-20T10:00:00Z",
    }
    changes = {"valid_until": end} if action == "period" else {}
    payload = prepare_entitlement_action(
        action, target_tenant_id=target, entitlement=snapshot, reason=" Approved ", **changes,
    )
    assert payload["expected_row_version"] == version and payload["reason"] == "Approved"
    requests = []

    def respond(request):
        requests.append(request)
        data = {
            **snapshot, **changes, "status": result_status, "row_version": version + 1,
            "updated_at": "2026-11-20T10:00:01Z",
        }
        if len(requests) == 3:
            data["id"] = str(uuid4())
        return httpx.Response(200, json={
            "data": data,
            "meta": {"changed": True, "audit_event_id": str(right)},
            "request_id": "lifecycle-bot",
        })

    session = PlatformApiClientSession(actor, tenant, SecretStr("test-token"))
    async with httpx.AsyncClient(
        base_url="https://api.example.test", transport=httpx.MockTransport(respond),
    ) as http:
        entry = NS(
            _identity=Mock(), context=object(),
            api=NS(construction=ConstructionApiClient(http=http)),
            sessions=NS(get=AsyncMock(return_value=session)),
        )
        reviewed = {
            "telegram_user_id": 123, "user_id": actor, "session_tenant_id": tenant,
            "target_tenant_id": target, "entitlement": snapshot, "action": action,
            "payload": payload, "idempotency_key": "lifecycle-review",
        }
        with pytest.raises(ValueError):
            await apply_entitlement_action(
                entry, **{**reviewed, "payload": {**payload, "expected_row_version": version + 1}},
            )
        entry.sessions.get.assert_not_awaited()
        assert not requests

        first = await apply_entitlement_action(entry, **reviewed)
        second = await apply_entitlement_action(entry, **reviewed)
        assert first == second and len(requests) == 2
        for request in requests:
            assert request.method == ("PATCH" if action == "period" else "POST")
            assert request.url.path == f"/api/v1/platform/entitlements/CONSTRUCTION/{right}/{action}"
            assert request.headers["Idempotency-Key"] == "lifecycle-review"
            assert json.loads(request.content) == payload
        with pytest.raises(ConstructionApiClientError) as error:
            await apply_entitlement_action(entry, **reviewed)
        assert error.value.status_code == 502
