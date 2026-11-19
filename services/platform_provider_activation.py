"""Verified provider payment -> shared subscription activation.

Requires a pre-existing server-created pending payment with an explicit
server-owned checkout snapshot. Notification JSON never selects quota,
plan, period, organization or creator. Caller owns the final commit.
"""
# CON_B016_PROVIDER_ACTIVATION_SERVICE_V1
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import re
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from database.repositories.platform_provider_payments import (
    ACTIVATION_KEY, NOTIFICATION_KEY,
    PlatformProviderPaymentRepository, provider_payment_values,
)
from database.repositories.platform_provider_subscription import (
    PlatformProviderSubscriptionRepository,
)
from services.platform_currency_catalog import require_platform_currency
from services.platform_entitlement_limits import (
    validate_entitlement_period, validate_entitlement_quota,
)
from services.platform_module_entitlements import (
    EXPIRY_POLICIES, MAX_VERSION, PlatformModuleEntitlementState,
)
from services.platform_payment_notifications import (
    PaymentNotificationRejected, PaymentNotificationUnavailable,
    PlatformPaymentNotificationGateway, exact_text, utc,
)
from services.platform_subscription_activation import (
    PlatformSubscriptionService, SubscriptionPaymentFact,
    SubscriptionActivationConflict,
)

CHECKOUT_KEY = "platform_module_checkout"
GUARD_KEY = "_platform_provider_activation_guard_v1"
CONTEXT_FIELDS = frozenset((
    "schema_version", "module_code", "module_id", "plan_id",
    "plan_row_version", "quota_mode", "quota_limit",
    "valid_from", "valid_until", "post_expiry_policy",
    "created_by_user_id", "reason",
))
NOTE_FIELDS = frozenset((
    "schema_version", "provider_event_id", "payment_audit_event_id",
    "source_reference", "body_sha256", "received_at", "verified_at",
))


class ProviderActivationOperationError(Exception):
    pass


class ProviderActivationConflict(ProviderActivationOperationError):
    status_code = 409
    code = "ENTITLEMENT_CONFLICT"


@dataclass(frozen=True, repr=False)
class ProviderActivationResult:
    payment_id: UUID
    entitlement: PlatformModuleEntitlementState
    payment_audit_event_id: UUID
    access_audit_event_id: UUID
    replayed: bool


@dataclass(frozen=True, repr=False)
class _Confirmed:
    row: dict
    notification: object
    transaction: object


def canonical_uuid(value):
    if type(value) is not str:
        raise ValueError("A canonical stored identifier is required.")
    parsed = UUID(value)
    if str(parsed) != value:
        raise ValueError("Stored identifier representation differs.")
    return parsed


def canonical_time(value):
    if type(value) is not str:
        raise ValueError("An explicit stored timestamp is required.")
    parsed = utc(datetime.fromisoformat(value))
    if parsed.isoformat() != value:
        raise ValueError("Stored timestamp representation differs.")
    return parsed


def schema_one(value):
    if type(value) is not int or value != 1:
        raise ValueError("Stored schema version differs.")


def checkout(row):
    raw = row["metadata"].get(CHECKOUT_KEY)
    if type(raw) is not dict or set(raw) != CONTEXT_FIELDS:
        raise ValueError("An explicit server checkout snapshot is required.")
    schema_one(raw["schema_version"])
    if (
        raw["module_code"] != "CONSTRUCTION"
        or type(raw["plan_row_version"]) is not int
        or not 1 <= raw["plan_row_version"] <= MAX_VERSION
        or type(raw["post_expiry_policy"]) is not str
        or raw["post_expiry_policy"] not in EXPIRY_POLICIES
        or type(raw["reason"]) is not str
        or not raw["reason"].strip() or len(raw["reason"]) > 4000
    ):
        raise ValueError("Server checkout context is invalid.")
    selected = dict(raw)
    for name in ("module_id", "plan_id", "created_by_user_id"):
        selected[name] = canonical_uuid(raw[name])
    selected["valid_from"] = canonical_time(raw["valid_from"])
    selected["valid_until"] = (
        None if raw["valid_until"] is None
        else canonical_time(raw["valid_until"])
    )
    validate_entitlement_period(
        valid_from=selected["valid_from"], valid_until=selected["valid_until"],
    )
    validate_entitlement_quota(
        quota_mode=selected["quota_mode"], quota_limit=selected["quota_limit"],
    )
    return selected


def notification_note(row):
    note = row["metadata"].get(NOTIFICATION_KEY)
    if type(note) is not dict or set(note) != NOTE_FIELDS:
        raise ValueError("Persisted notification provenance differs.")
    schema_one(note["schema_version"])
    exact_text(note["provider_event_id"], 255)
    canonical_uuid(note["payment_audit_event_id"])
    if (
        type(note["body_sha256"]) is not str
        or re.fullmatch(r"[0-9a-f]{64}", note["body_sha256"]) is None
        or note["source_reference"] is not None and (
            type(note["source_reference"]) is not str
            or not note["source_reference"].strip()
            or len(note["source_reference"]) > 8192
        )
        or canonical_time(note["verified_at"]) < canonical_time(note["received_at"])
    ):
        raise ValueError("Persisted notification provenance is invalid.")
    return note


def payment_payload(row, note):
    # Provider source URLs remain separate private payment metadata.
    # Raw request bodies, headers and signatures are never copied to audit.
    return {
        "payment_id": str(row["id"]),
        "checkout": row["metadata"][CHECKOUT_KEY],
        "provider": row["provider"],
        "provider_payment_id": row["provider_payment_id"],
        "provider_event_id": note["provider_event_id"],
        "amount": format(row["amount"], ".2f"),
        "currency": row["currency"],
        "paid_at": row["paid_at"].isoformat(),
        "payment_method": row["payment_method"],
    }


def payment_fact(row, transaction):
    context = checkout(row)
    note = notification_note(row)
    return SubscriptionPaymentFact(
        payment_id=row["id"],
        payment_audit_event_id=canonical_uuid(note["payment_audit_event_id"]),
        tenant_id=row["tenant_id"],
        module_id=context["module_id"],
        plan_id=context["plan_id"],
        plan_row_version=context["plan_row_version"],
        quota_mode=context["quota_mode"],
        quota_limit=context["quota_limit"],
        valid_from=context["valid_from"],
        valid_until=context["valid_until"],
        post_expiry_policy=context["post_expiry_policy"],
        created_by_user_id=context["created_by_user_id"],
        audit_user_id=None,
        reason=context["reason"],
        payment_created_at=row["created_at"],
        transaction=transaction,
    )


def access_payload(fact):
    return {
        "payment_id": str(fact.payment_id),
        "payment_audit_event_id": str(fact.payment_audit_event_id),
        "module_code": "CONSTRUCTION",
        "module_id": str(fact.module_id),
        "plan_id": str(fact.plan_id),
        "plan_row_version": fact.plan_row_version,
        "source_type": "PAID_AUTOMATIC",
        "status": "ACTIVE",
        "valid_from": fact.valid_from.isoformat(),
        "valid_until": (
            None if fact.valid_until is None else fact.valid_until.isoformat()
        ),
        "quota_mode": fact.quota_mode,
        "quota_limit": fact.quota_limit,
        "post_expiry_policy": fact.post_expiry_policy,
        "reason": fact.reason,
        "row_version": 1,
    }


def encode_entitlement(state):
    return {
        name: value.isoformat() if isinstance(value, datetime)
        else str(value) if isinstance(value, UUID) else value
        for name, value in asdict(state).items()
    }


def decode_result(row, *, now):
    raw = row["metadata"].get(ACTIVATION_KEY)
    if type(raw) is not dict or set(raw) != {
        "schema_version", "payment_id", "payment_audit_event_id",
        "access_audit_event_id", "entitlement",
    }:
        raise ValueError("A complete persisted activation result is required.")
    schema_one(raw["schema_version"])
    fact = payment_fact(row, None)
    if canonical_uuid(raw["payment_id"]) != row["id"]:
        raise ValueError("Activation payment differs.")
    payment_audit = canonical_uuid(raw["payment_audit_event_id"])
    access_audit = canonical_uuid(raw["access_audit_event_id"])
    if payment_audit != fact.payment_audit_event_id or payment_audit == access_audit:
        raise ValueError("Activation audit correlation differs.")

    saved = raw["entitlement"]
    if (
        type(saved) is not dict
        or set(saved) != set(PlatformModuleEntitlementState.__dataclass_fields__)
    ):
        raise ValueError("Persisted entitlement shape differs.")
    parsed = dict(saved)
    for name in ("id", "tenant_id", "module_id", "plan_id", "created_by_user_id"):
        parsed[name] = canonical_uuid(saved[name])
    for name in ("valid_from", "valid_until", "created_at", "updated_at"):
        parsed[name] = (
            None if name == "valid_until" and saved[name] is None
            else canonical_time(saved[name])
        )
    if (
        type(parsed["row_version"]) is not int
        or parsed["row_version"] != 1
        or parsed["quota_override"] is not None
        and type(parsed["quota_override"]) is not int
        or not row["created_at"] <= parsed["created_at"] <= now
    ):
        raise ValueError("Persisted entitlement values differ.")

    expected = {
        "id": parsed["id"],
        "tenant_id": fact.tenant_id,
        "module_id": fact.module_id,
        "module_code": "CONSTRUCTION",
        "plan_id": fact.plan_id,
        "status": "ACTIVE",
        "source_type": "PAID_AUTOMATIC",
        "valid_from": fact.valid_from,
        "valid_until": fact.valid_until,
        "quota_override": (
            fact.quota_limit if fact.quota_mode == "LIMITED" else None
        ),
        "post_expiry_policy": fact.post_expiry_policy,
        "created_by_user_id": fact.created_by_user_id,
        "reason": fact.reason,
        "notes": None,
        "row_version": 1,
        "created_at": parsed["created_at"],
        "updated_at": parsed["created_at"],
    }
    if parsed != expected:
        raise ValueError("Persisted activation differs from purchased terms.")
    state = PlatformModuleEntitlementState(**parsed)
    if encode_entitlement(state) != saved:
        raise ValueError("Persisted activation representation differs.")
    return ProviderActivationResult(
        row["id"], state, payment_audit, access_audit, True,
    )


class PlatformProviderActivationService:
    source_type = "PAID_AUTOMATIC"
    audit_platform = "webhook"

    def __init__(
        self, *, session, payments, repository, events, gateway, now_provider=None,
        grace_period_seconds=0,
    ):
        sync = getattr(session, "sync_session", None)
        if (
            not isinstance(sync, Session)
            or not isinstance(payments, PlatformProviderPaymentRepository)
            or not isinstance(repository, PlatformProviderSubscriptionRepository)
            or not isinstance(gateway, PlatformPaymentNotificationGateway)
            or any(getattr(port, "session", None) is not session for port in (
                payments, repository, events,
            ))
            or not callable(getattr(events, "create_event", None))
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("Explicit shared-session provider activation ports required.")
        self.session, self.sync = session, sync
        self.payments, self.repository, self.events = payments, repository, events
        self.gateway = gateway
        self.clock = now_provider or (lambda: datetime.now(timezone.utc))
        self.subscription = PlatformSubscriptionService(
            session=session, repository=repository, events=events,
            payment_source=self, now_provider=self.clock,
            grace_period_seconds=grace_period_seconds,
        )

    def _check(self, transaction, frame, notification):
        if (
            frame["commit_attempted"]
            or transaction is None or transaction.is_active is not True
            or self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or self.source_type != "PAID_AUTOMATIC"
            or self.audit_platform != "webhook"
            or any(bool(getattr(self.session, name)) for name in (
                "new", "dirty", "deleted",
            ))
        ):
            raise ProviderActivationOperationError(
                "A clean unchanged outer notification transaction is required."
            )
        data = self.gateway.require_verified(notification)
        now = utc(self.clock())
        if data.verified_at > now or data.notification.paid_at > now:
            raise PaymentNotificationRejected("Payment notification time is invalid.")
        return data

    def _match(self, row, data):
        selected = provider_payment_values(dict(row))
        n = data.notification
        require_platform_currency(selected["currency"])
        if (
            selected["id"] != n.server_payment_id
            or selected["provider"] != data.provider_code
            or selected["provider_payment_id"] != n.provider_payment_id
            or selected["amount"] != n.amount
            or selected["currency"] != n.currency
            or selected["created_at"] > utc(self.clock())
            or selected["status"] == "paid" and (
                selected["paid_at"] != n.paid_at
                or selected["payment_method"] != n.payment_method
            )
        ):
            raise PaymentNotificationRejected("Notification does not match its payment.")
        checkout(selected)
        return selected

    async def _target(self, row):
        target = await self.repository.lock_target(tenant_id=row["tenant_id"])
        if (
            not isinstance(target, Mapping)
            or target.get("id") != row["tenant_id"]
            or target.get("status") not in ("active", "paused", "suspended")
        ):
            raise ProviderActivationOperationError("Payment organization is unavailable.")

    async def _audit(
        self, *, tenant_id, audit_id, event_type, entity_type,
        entity_id, payload, trace_id=None,
    ):
        audit = await self.repository.lock_notification_audit(
            tenant_id=tenant_id, audit_id=audit_id,
        )
        if (
            not isinstance(audit, Mapping)
            or set(audit) != {
                "id", "tenant_id", "user_id", "event_type", "entity_type",
                "entity_id", "payload", "platform", "trace_id",
            }
            or audit["id"] != audit_id or audit["tenant_id"] != tenant_id
            or audit["user_id"] is not None
            or audit["event_type"] != event_type
            or audit["entity_type"] != entity_type
            or audit["entity_id"] != entity_id
            or audit["payload"] != payload
            or audit["platform"] != "webhook"
            or type(audit["trace_id"]) is not str
            or not audit["trace_id"] or len(audit["trace_id"]) > 255
            or trace_id is not None and audit["trace_id"] != trace_id
        ):
            raise ProviderActivationOperationError("Persisted payment audit differs.")

    async def _read_result(self, row):
        result = decode_result(row, now=utc(self.clock()))
        note = notification_note(row)
        if canonical_time(note["verified_at"]) > utc(self.clock()):
            raise ProviderActivationOperationError("Stored verification time differs.")
        await self._audit(
            tenant_id=row["tenant_id"], audit_id=result.payment_audit_event_id,
            event_type="platform_module_payment_recorded",
            entity_type="payment", entity_id=row["id"],
            payload=payment_payload(row, note),
        )
        await self._audit(
            tenant_id=row["tenant_id"], audit_id=result.access_audit_event_id,
            event_type="platform_module_access_activated",
            entity_type="module_entitlement", entity_id=result.entitlement.id,
            payload=access_payload(payment_fact(row, None)),
        )
        return result

    async def revalidate_payment(
        self, *, actor, payment_result, source_request,
        transaction, frame, trace_id, phase,
    ):
        if (
            actor is not None or type(payment_result) is not _Confirmed
            or source_request is not payment_result.notification
            or payment_result.transaction is not transaction
            or phase not in ("ADMISSION", "FINALIZE")
        ):
            raise ProviderActivationOperationError("Verified provider source is required.")
        data = self._check(transaction, frame, source_request)
        n = data.notification
        row = await self.payments.get_for_notification(
            payment_id=n.server_payment_id, provider_code=data.provider_code,
            provider_payment_id=n.provider_payment_id,
        )
        self._check(transaction, frame, source_request)
        if row is None:
            raise ProviderActivationOperationError("Confirmed payment is unavailable.")
        selected = self._match(row, data)
        if selected != payment_result.row or selected["status"] != "paid":
            raise ProviderActivationOperationError("Confirmed payment changed.")
        await self._target(selected)
        self._check(transaction, frame, source_request)
        fact = payment_fact(selected, transaction)
        await self._audit(
            tenant_id=selected["tenant_id"], audit_id=fact.payment_audit_event_id,
            event_type="platform_module_payment_recorded",
            entity_type="payment", entity_id=selected["id"],
            payload=payment_payload(selected, notification_note(selected)),
            trace_id=trace_id,
        )
        self._check(transaction, frame, source_request)
        return fact

    async def process(self, *, notification, trace_id=None):
        if self.sync.info.get(GUARD_KEY) is not None:
            raise ProviderActivationOperationError("Nested provider activation unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise ProviderActivationOperationError(
                "Only the outer notification workflow may commit."
            )

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            data = self._check(transaction, frame, notification)
            if trace_id is not None:
                exact_text(trace_id, 255)
            n = data.notification
            with self.session.no_autoflush:
                row = await self.payments.get_for_notification(
                    payment_id=n.server_payment_id,
                    provider_code=data.provider_code,
                    provider_payment_id=n.provider_payment_id,
                )
                self._check(transaction, frame, notification)
                if row is None:
                    raise PaymentNotificationRejected("Matching server payment is unavailable.")
                selected = self._match(row, data)
                await self._target(selected)
                self._check(transaction, frame, notification)

                if selected["status"] == "paid":
                    result = await self._read_result(selected)
                else:
                    if (
                        NOTIFICATION_KEY in selected["metadata"]
                        or ACTIVATION_KEY in selected["metadata"]
                    ):
                        raise ProviderActivationOperationError(
                            "Pending payment already contains completion metadata."
                        )
                    note = {
                        "schema_version": 1,
                        "provider_event_id": n.provider_event_id,
                        "source_reference": n.source_reference,
                        "body_sha256": data.body_sha256,
                        "received_at": data.received_at.isoformat(),
                        "verified_at": data.verified_at.isoformat(),
                    }
                    prospective = {
                        **selected, "status": "paid",
                        "paid_at": n.paid_at, "payment_method": n.payment_method,
                    }
                    audit = await self.events.create_event(
                        event_type="platform_module_payment_recorded",
                        tenant_id=selected["tenant_id"], user_id=None,
                        entity_type="payment", entity_id=selected["id"],
                        payload=payment_payload(prospective, note),
                        platform="webhook", trace_id=trace_id,
                    )
                    self._check(transaction, frame, notification)
                    audit_id = getattr(audit, "id", None)
                    if not isinstance(audit_id, UUID):
                        raise ProviderActivationOperationError("Payment audit is missing.")
                    note["payment_audit_event_id"] = str(audit_id)
                    paid = await self.payments.confirm(
                        expected=selected, paid_at=n.paid_at,
                        payment_method=n.payment_method,
                        notification_record=note, updated_at=utc(self.clock()),
                    )
                    self._check(transaction, frame, notification)
                    paid = self._match(paid, data)
                    shared = await self.subscription.activate(
                        actor=None,
                        payment_result=_Confirmed(paid, notification, transaction),
                        source_request=notification,
                        trace_id=trace_id,
                    )
                    self._check(transaction, frame, notification)
                    receipt = {
                        "schema_version": 1,
                        "payment_id": str(paid["id"]),
                        "payment_audit_event_id": str(audit_id),
                        "access_audit_event_id": str(shared.audit_event_id),
                        "entitlement": encode_entitlement(shared.entitlement),
                    }
                    completed = await self.payments.attach_activation(
                        expected=paid, activation_record=receipt,
                        updated_at=utc(self.clock()),
                    )
                    self._check(transaction, frame, notification)
                    selected = self._match(completed, data)
                    result = replace(
                        await self._read_result(selected), replayed=False,
                    )

                self._check(transaction, frame, notification)
                current = await self.payments.get_for_notification(
                    payment_id=n.server_payment_id,
                    provider_code=data.provider_code,
                    provider_payment_id=n.provider_payment_id,
                )
                self._check(transaction, frame, notification)
                if current is None or dict(current) != selected:
                    raise ProviderActivationOperationError("Final payment context changed.")
                return result
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ProviderActivationOperationError(
                    "Provider activation rollback failed."
                ) from None
            if isinstance(error, SubscriptionActivationConflict):
                raise ProviderActivationConflict(
                    "Another non-FREE entitlement overlaps this period."
                ) from None
            if not isinstance(error, Exception):
                raise
            if isinstance(error, (
                PaymentNotificationRejected, PaymentNotificationUnavailable,
                ProviderActivationOperationError,
            )):
                raise
            raise ProviderActivationOperationError(
                "Provider payment activation failed."
            ) from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_provider_activation_service(
    *, session, gateway, now_provider=None, grace_period_seconds=0,
):
    from database.repositories.event import EventRepository

    return PlatformProviderActivationService(
        session=session,
        payments=PlatformProviderPaymentRepository(session),
        repository=PlatformProviderSubscriptionRepository(session),
        events=EventRepository(session),
        gateway=gateway,
        now_provider=now_provider,
        grace_period_seconds=grace_period_seconds,
    )

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
