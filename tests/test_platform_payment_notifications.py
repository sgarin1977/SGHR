"""Verification boundary tests with a test-only signed provider adapter."""
# CON_B016_PAYMENT_NOTIFICATION_VERIFICATION_V1
import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import hmac
import json
from types import SimpleNamespace as NS
from uuid import UUID

import pytest

from services.platform_payment_notifications import (
    MAX_BODY_BYTES,
    PaymentNotificationRejected, PaymentNotificationUnavailable,
    ProviderPaymentNotification, VerifiedPaymentNotification,
    PlatformPaymentNotificationGateway,
)

NOW = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


class SignedTestProvider:
    """Test protocol only; not a production provider signature implementation."""
    provider_code = "test-provider"

    def __init__(self):
        self.secret = b"test-only-signing-secret"
        self.calls = 0
        self.seen = None
        self.override = None

    def headers(self, raw):
        signature = hmac.new(self.secret, raw, sha256).hexdigest().encode("ascii")
        return ((b"x-test-signature", signature),)

    async def verify(self, *, raw_body, headers, received_at):
        self.calls += 1
        self.seen = (raw_body, headers, received_at)
        signatures = [
            value for name, value in headers if name.lower() == b"x-test-signature"
        ]
        expected = self.headers(raw_body)[0][1]
        if len(signatures) != 1 or not hmac.compare_digest(signatures[0], expected):
            raise PaymentNotificationRejected("private test signature detail")
        if self.override is not None:
            return self.override
        value = json.loads(raw_body, parse_float=Decimal)
        return ProviderPaymentNotification(
            provider_event_id=value["event_id"],
            provider_payment_id=value["provider_payment_id"],
            server_payment_id=UUID(value["server_payment_id"]),
            amount=Decimal(str(value["amount"])),
            currency=value["currency"],
            payment_status=value["status"],
            paid_at=datetime.fromisoformat(value["paid_at"]),
            payment_method=value["payment_method"],
            source_reference=value.get("source_reference"),
        )


def body(**changes):
    value = {
        "event_id": "test-event-1",
        "provider_payment_id": "test-payment-1",
        "server_payment_id": "00000000-0000-0000-0000-000000000123",
        "amount": "12.34",
        "currency": "EUR",
        "status": "paid",
        "paid_at": NOW.isoformat(),
        "payment_method": "test-card",
        "source_reference": "https://test.invalid/payments/test-payment-1",
    }
    value.update(changes)
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


@pytest.fixture
def case():
    adapter = SignedTestProvider()
    gateway = PlatformPaymentNotificationGateway(
        providers=(adapter,), now_provider=lambda: NOW,
    )
    return NS(adapter=adapter, gateway=gateway)


async def verify(c, raw=None, headers=None):
    raw = body() if raw is None else raw
    return await c.gateway.verify(
        provider_code=c.adapter.provider_code,
        raw_body=raw,
        headers=c.adapter.headers(raw) if headers is None else headers,
    )


@pytest.mark.asyncio
async def test_signature_verification_issues_bound_opaque_receipt(case):
    raw = body()
    receipt = await verify(case, raw)
    value = case.gateway.require_verified(receipt)
    assert value.provider_code == "test-provider"
    assert value.notification.amount == Decimal("12.34")
    assert isinstance(value.notification.amount, Decimal)
    assert value.notification.server_payment_id == UUID(int=0x123)
    assert value.body_sha256 == sha256(raw).hexdigest()
    assert value.received_at == value.verified_at == NOW
    assert case.adapter.seen == (raw, case.adapter.headers(raw), NOW)
    assert repr(receipt) == "<VerifiedPaymentNotification>"
    assert "12.34" not in repr(receipt)


@pytest.mark.asyncio
async def test_body_tampering_cannot_reuse_signature(case):
    original = body()
    altered = body(amount="99.99")
    with pytest.raises(PaymentNotificationRejected):
        await verify(case, altered, case.adapter.headers(original))


@pytest.mark.asyncio
async def test_success_status_without_signature_is_not_verification(case):
    with pytest.raises(PaymentNotificationRejected):
        await verify(case, body(confirmed=True), ())


@pytest.mark.asyncio
async def test_duplicate_signature_headers_are_preserved_and_rejected(case):
    raw = body()
    headers = case.adapter.headers(raw) + case.adapter.headers(raw)
    with pytest.raises(PaymentNotificationRejected):
        await verify(case, raw, headers)
    assert case.adapter.seen[1] == headers


@pytest.mark.asyncio
async def test_original_bytes_are_not_reserialized_before_verification(case):
    raw = b" \n" + body() + b"\n"
    receipt = await verify(case, raw)
    assert case.adapter.seen[0] == raw
    assert case.gateway.require_verified(receipt).body_sha256 == sha256(raw).hexdigest()


@pytest.mark.asyncio
async def test_unknown_provider_never_calls_adapter(case):
    with pytest.raises(PaymentNotificationUnavailable):
        await case.gateway.verify(
            provider_code="unknown-provider",
            raw_body=body(), headers=(),
        )
    assert case.adapter.calls == 0


@pytest.mark.asyncio
async def test_empty_registry_has_no_default_provider():
    gateway = PlatformPaymentNotificationGateway(now_provider=lambda: NOW)
    with pytest.raises(PaymentNotificationUnavailable):
        await gateway.verify(provider_code="test-provider", raw_body=body(), headers=())


@pytest.mark.asyncio
async def test_raw_json_dto_and_forged_receipt_are_not_verification(case):
    receipt = await verify(case)
    value = case.gateway.require_verified(receipt)
    for unverified in (
        {"verified": True, "status": "paid"},
        value.notification,
        object.__new__(VerifiedPaymentNotification),
    ):
        with pytest.raises(PaymentNotificationRejected):
            case.gateway.require_verified(unverified)
    other = PlatformPaymentNotificationGateway(
        providers=(case.adapter,), now_provider=lambda: NOW,
    )
    with pytest.raises(PaymentNotificationRejected):
        other.require_verified(receipt)


@pytest.mark.asyncio
async def test_callback_fields_do_not_select_organization_plan_or_period(case):
    receipt = await verify(case, body(
        tenant_id="client-selected-tenant",
        plan_id="client-selected-plan",
        quota_limit=999999,
        provider="client-selected-provider",
    ))
    verified = case.gateway.require_verified(receipt)
    assert verified.provider_code == "test-provider"
    fields = asdict(verified.notification)
    assert not {"tenant_id", "plan_id", "quota_limit", "period_start"} & fields.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"amount": 12.34},
    {"amount": True},
    {"amount": Decimal("0")},
    {"amount": Decimal("NaN")},
    {"amount": Decimal("Infinity")},
    {"currency": "ZZZ"},
    {"payment_status": "pending"},
    {"provider_event_id": ""},
    {"provider_payment_id": " id-with-whitespace "},
    {"server_payment_id": "not-a-UUID-object"},
    {"paid_at": datetime(2026, 11, 17)},
])
async def test_malformed_normalized_facts_cannot_issue_receipt(case, changes):
    valid = await verify(case)
    original = case.gateway.require_verified(valid).notification
    case.adapter.override = replace(original, **changes)
    with pytest.raises(PaymentNotificationRejected):
        await verify(case)


@pytest.mark.asyncio
async def test_verification_preserves_precision_without_money_conversion(case):
    receipt = await verify(case, body(amount="1.23456789"))
    assert case.gateway.require_verified(receipt).notification.amount == Decimal("1.23456789")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw, headers", [
    (b"", ()),
    (bytearray(b"body"), ()),
    (b"x" * (MAX_BODY_BYTES + 1), ()),
    (b"body", ((b"x-test", b"line\r\ninjection"),)),
])
async def test_request_bounds_are_checked_before_adapter(case, raw, headers):
    with pytest.raises(PaymentNotificationRejected):
        await verify(case, raw, headers)
    assert case.adapter.calls == 0


@pytest.mark.asyncio
async def test_private_adapter_failure_is_sanitized(case):
    async def fail(**kwargs):
        raise RuntimeError("private provider credential detail")

    case.adapter.verify = fail
    with pytest.raises(PaymentNotificationUnavailable) as caught:
        await verify(case)
    assert "private provider credential detail" not in str(caught.value)


@pytest.mark.asyncio
async def test_cancellation_is_not_converted_to_success(case):
    async def cancel(**kwargs):
        raise asyncio.CancelledError()

    case.adapter.verify = cancel
    with pytest.raises(asyncio.CancelledError):
        await verify(case)


@pytest.mark.asyncio
async def test_invalid_server_clock_precedes_adapter(case):
    case.gateway.clock = lambda: datetime(2026, 11, 17)
    with pytest.raises(PaymentNotificationUnavailable):
        await verify(case)
    assert case.adapter.calls == 0


@pytest.mark.parametrize("providers", [
    (NS(provider_code="test-provider", verify=None),),
    (SignedTestProvider(), SignedTestProvider()),
])
def test_invalid_registry_configuration_is_rejected(providers):
    with pytest.raises(ValueError):
        PlatformPaymentNotificationGateway(providers=providers)
