"""Provider-neutral verification boundary for incoming payment notifications.

Adapters authenticate exact request bytes using their provider's documented
verification mechanism. Tenant, plan, period and quota are not notification
authority: the processor must load them from the referenced server payment.

Opaque receipts are local verification capabilities, not durable deduplication.
Durable payment/activation processing belongs to the payment transaction.
"""
# CON_B016_PAYMENT_NOTIFICATION_VERIFICATION_V1
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import re
from types import MappingProxyType
from uuid import UUID
from weakref import WeakKeyDictionary

from services.platform_currency_catalog import require_platform_currency

MAX_BODY_BYTES = 1024 * 1024
MAX_HEADERS = 128
MAX_HEADER_BYTES = 65536
PROVIDER_CODE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
HEADER_NAME = re.compile(rb"[A-Za-z0-9!#$%&'*+.^_`|~-]+")


class PaymentNotificationRejected(Exception):
    pass


class PaymentNotificationUnavailable(Exception):
    pass


@dataclass(frozen=True, repr=False)
class ProviderPaymentNotification:
    provider_event_id: str
    provider_payment_id: str
    server_payment_id: UUID
    amount: Decimal
    currency: str
    payment_status: str
    paid_at: datetime
    payment_method: str
    source_reference: str | None = field(repr=False)


@dataclass(frozen=True, repr=False)
class VerifiedPaymentData:
    provider_code: str
    notification: ProviderPaymentNotification
    body_sha256: str
    received_at: datetime
    verified_at: datetime


class VerifiedPaymentNotification:
    """Only a gateway-issued instance can be resolved by that same gateway."""
    __slots__ = ("__weakref__",)

    def __new__(cls, *args, **kwargs):
        raise TypeError("Verified notifications are issued by the configured gateway.")

    def __repr__(self):
        return "<VerifiedPaymentNotification>"


def utc(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise ValueError("A timezone-aware timestamp is required.")
    return value.astimezone(timezone.utc)


def exact_text(value, maximum):
    if (
        type(value) is not str or not value
        or value != value.strip() or len(value) > maximum
    ):
        raise ValueError("A bounded exact notification identifier is required.")
    return value


def normalized_notification(value):
    if type(value) is not ProviderPaymentNotification:
        raise ValueError("A normalized provider notification is required.")
    exact_text(value.provider_event_id, 255)
    exact_text(value.provider_payment_id, 255)
    exact_text(value.payment_method, 64)
    if (
        not isinstance(value.server_payment_id, UUID)
        or not isinstance(value.amount, Decimal)
        or not value.amount.is_finite()
        or value.amount <= 0
        or value.payment_status != "paid"
        or value.source_reference is not None and (
            type(value.source_reference) is not str
            or not value.source_reference.strip()
            or len(value.source_reference) > 8192
        )
    ):
        raise ValueError("Verified payment facts are invalid.")
    require_platform_currency(value.currency)
    # Preserve verified monetary precision. Storage validation must reject
    # unsupported values explicitly rather than silently rounding them.
    return replace(value, paid_at=utc(value.paid_at))


def request_material(raw_body, headers):
    if (
        type(raw_body) is not bytes
        or not 1 <= len(raw_body) <= MAX_BODY_BYTES
        or type(headers) not in (tuple, list)
        or len(headers) > MAX_HEADERS
    ):
        raise PaymentNotificationRejected("Payment notification request is invalid.")
    copied = []
    total = 0
    for pair in headers:
        if type(pair) not in (tuple, list) or len(pair) != 2:
            raise PaymentNotificationRejected("Payment notification headers are invalid.")
        name, value = pair
        if (
            type(name) is not bytes or type(value) is not bytes
            or HEADER_NAME.fullmatch(name) is None
            or any(mark in value for mark in (b"\r", b"\n", b"\x00"))
        ):
            raise PaymentNotificationRejected("Payment notification headers are invalid.")
        total += len(name) + len(value)
        if total > MAX_HEADER_BYTES:
            raise PaymentNotificationRejected("Payment notification headers are too large.")
        copied.append((name, value))
    return tuple(copied)


class PlatformPaymentNotificationGateway:
    """Explicit configured adapters only; an empty registry accepts no provider."""

    def __init__(self, *, providers=(), now_provider=None):
        if type(providers) not in (tuple, list):
            raise ValueError("Explicit provider adapters are required.")
        configured = {}
        for adapter in providers:
            code = getattr(adapter, "provider_code", None)
            if (
                type(code) is not str or PROVIDER_CODE.fullmatch(code) is None
                or code in configured
                or not callable(getattr(adapter, "verify", None))
            ):
                raise ValueError("Provider adapter configuration is invalid.")
            configured[code] = adapter
        if now_provider is not None and not callable(now_provider):
            raise ValueError("A server clock is required.")
        self.providers = MappingProxyType(configured)
        self.clock = now_provider or (lambda: datetime.now(timezone.utc))
        self._accepted = WeakKeyDictionary()

    def _adapter(self, provider_code):
        if (
            type(provider_code) is not str
            or PROVIDER_CODE.fullmatch(provider_code) is None
        ):
            raise PaymentNotificationUnavailable("Payment provider is unavailable.")
        adapter = self.providers.get(provider_code)
        if (
            adapter is None
            or getattr(adapter, "provider_code", None) != provider_code
        ):
            raise PaymentNotificationUnavailable("Payment provider is unavailable.")
        return adapter

    async def verify(self, *, provider_code, raw_body, headers):
        adapter = self._adapter(provider_code)
        selected_headers = request_material(raw_body, headers)
        try:
            received_at = utc(self.clock())
        except Exception:
            raise PaymentNotificationUnavailable(
                "Payment verification clock is unavailable."
            ) from None

        try:
            notification = await adapter.verify(
                raw_body=raw_body,
                headers=selected_headers,
                received_at=received_at,
            )
        except PaymentNotificationRejected:
            raise PaymentNotificationRejected(
                "Payment notification could not be verified."
            ) from None
        except Exception:
            raise PaymentNotificationUnavailable(
                "Payment verification is unavailable."
            ) from None

        self._adapter(provider_code)
        try:
            notification = normalized_notification(notification)
        except Exception:
            raise PaymentNotificationRejected(
                "Verified payment notification is invalid."
            ) from None
        try:
            verified_at = utc(self.clock())
            if verified_at < received_at:
                raise ValueError
        except Exception:
            raise PaymentNotificationUnavailable(
                "Payment verification clock is unavailable."
            ) from None

        receipt = object.__new__(VerifiedPaymentNotification)
        self._accepted[receipt] = VerifiedPaymentData(
            provider_code=provider_code,
            notification=notification,
            body_sha256=sha256(raw_body).hexdigest(),
            received_at=received_at,
            verified_at=verified_at,
        )
        return receipt

    def require_verified(self, receipt):
        if not isinstance(receipt, VerifiedPaymentNotification):
            raise PaymentNotificationRejected("A verified notification is required.")
        value = self._accepted.get(receipt)
        if value is None:
            raise PaymentNotificationRejected("A verified notification is required.")
        self._adapter(value.provider_code)
        return value
