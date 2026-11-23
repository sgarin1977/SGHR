"""Telegram bank-transfer wire contract for CON-B013/B014."""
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
from services.platform_subscription_admin_bot_api import confirm_bank_transfer, prepare_bank_transfer


def payment_fields(**changes):
    return {
        "amount": "99.900", "currency": "EUR", "paid_at": "2026-11-18T10:00:00Z",
        "period_start": "2026-12-01T10:00:00Z", "period_end": "2027-01-01T10:00:00Z",
        "payment_reference": " Transfer 517 ", "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
        **changes,
    }


@pytest.mark.parametrize("changes", [
    {"amount": 99.90}, {"amount": "99.901"}, {"amount": "0"},
    {"payment_reference": " "}, {"paid_at": "2026-11-18T10:00:00"},
    {"period_end": "2026-11-30T10:00:00Z"}, {"plan_id": str(uuid4())},
])
def test_invalid_payment_facts_are_rejected_before_confirmation(changes):
    with pytest.raises(ValueError):
        prepare_bank_transfer(uuid4(), uuid4(), payment_fields(**changes))


@pytest.mark.asyncio
async def test_exact_confirmed_payment_and_replay_keep_plan_amount_period_and_key():
    tenant, actor, target, plan, module, payment_id, right = (uuid4() for _ in range(7))
    payload = prepare_bank_transfer(target, plan, payment_fields())
    assert payload["amount"] == "99.90" and payload["payment_reference"] == "Transfer 517"
    payment = {
        "id": str(payment_id), "tenant_id": str(target), "module_id": str(module),
        "module_code": "CONSTRUCTION", "plan_id": str(plan), "amount": payload["amount"],
        "currency": payload["currency"], "payment_method": "bank_transfer", "status": "paid",
        "paid_at": payload["paid_at"], "period_start": payload["period_start"],
        "period_end": payload["period_end"], "created_at": "2026-11-19T10:00:00Z",
    }
    access = {
        "id": str(right), "tenant_id": str(target), "module_id": str(module),
        "module_code": "CONSTRUCTION", "plan_id": str(plan), "status": "ACTIVE",
        "source_type": "PAID_OFFLINE", "valid_from": payload["period_start"],
        "valid_until": payload["period_end"], "quota_override": 25,
        "post_expiry_policy": payload["post_expiry_policy"], "row_version": 1,
        "created_at": payment["created_at"], "updated_at": payment["created_at"],
    }
    meta = {
        "payment_audit_event_id": str(uuid4()), "access_audit_event_id": str(uuid4()),
        "quota_mode": "LIMITED",
    }
    requests = []

    def respond(request):
        requests.append(request)
        current = payment if len(requests) < 3 else {**payment, "amount": "100.00"}
        return httpx.Response(201, json={
            "data": {"payment": current, "entitlement": access}, "meta": meta,
            "request_id": "bank-transfer-telegram",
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
        confirmed = {
            "telegram_user_id": 123, "user_id": actor, "session_tenant_id": tenant,
            "target_tenant_id": target, "plan_id": plan, "payload": payload,
            "idempotency_key": "reviewed-payment",
        }
        with pytest.raises(ValueError):
            await confirm_bank_transfer(entry, **{**confirmed, "plan_id": uuid4()})
        entry.sessions.get.assert_not_awaited()
        assert not requests

        first = await confirm_bank_transfer(entry, **confirmed)
        assert first == await confirm_bank_transfer(entry, **confirmed)
        assert first["data"]["payment"]["id"] == str(payment_id)
        assert first["data"]["entitlement"]["id"] == str(right)
        for request in requests:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/platform/entitlements/CONSTRUCTION/bank-transfer"
            assert request.headers["Idempotency-Key"] == "reviewed-payment"
            assert json.loads(request.content) == payload

        with pytest.raises(ConstructionApiClientError) as error:
            await confirm_bank_transfer(entry, **confirmed)
        assert (error.value.status_code, error.value.code) == (502, "invalid_api_response")
