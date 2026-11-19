"""Provider-independent activation from an explicitly configured payment source.

A source must authorize the caller and verify persisted payment provenance in
the same transaction. Raw JSON, UUIDs or a payment DTO are not authorization.
Sources retain their serialization locks until the outer workflow completes.
"""
# CON_B015_SUBSCRIPTION_CORE_V1
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.orm import Session

from database.repositories.platform_manual_module_access import EntitlementWindowConflict

from database.repositories.platform_module_payments import instant
from services.platform_entitlement_limits import (
    validate_entitlement_period, validate_entitlement_quota,
)
from services.platform_module_entitlements import (
    MAX_VERSION, EXPIRY_POLICIES, PlatformModuleEntitlementState,
)

GUARD_KEY = "_platform_subscription_activation_guard_v1"


class SubscriptionActivationOperationError(Exception):
    pass


class SubscriptionActivationConflict(SubscriptionActivationOperationError):
    status_code = 409
    code = "ENTITLEMENT_CONFLICT"


@dataclass(frozen=True)
class SubscriptionPaymentFact:
    payment_id: UUID
    payment_audit_event_id: UUID
    tenant_id: UUID
    module_id: UUID
    plan_id: UUID
    plan_row_version: int
    quota_mode: str
    quota_limit: int | None
    valid_from: datetime
    valid_until: datetime | None
    post_expiry_policy: str
    created_by_user_id: UUID
    audit_user_id: UUID | None
    reason: str = field(repr=False)
    payment_created_at: datetime
    transaction: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class SubscriptionActivationResult:
    entitlement: PlatformModuleEntitlementState
    audit_event_id: UUID


class PlatformSubscriptionService:
    def __init__(
        self, *, session, repository, events, payment_source, now_provider=None,
        grace_period_seconds=0,
    ):
        sync = getattr(session, "sync_session", None)
        if (
            not isinstance(sync, Session)
            or any(getattr(port, "session", None) is not session for port in (
                repository, events, payment_source,
            ))
            or any(not callable(getattr(repository, name, None)) for name in (
                "require_runtime", "lock_registration", "insert_access",
                "assert_non_free_window_available",
            ))
            or not callable(getattr(events, "create_event", None))
            or not callable(getattr(payment_source, "revalidate_payment", None))
            or getattr(payment_source, "source_type", None) not in (
                "PAID_OFFLINE", "PAID_AUTOMATIC",
            )
            or type(getattr(payment_source, "audit_platform", None)) is not str
            or not 1 <= len(payment_source.audit_platform) <= 32
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("An explicit shared-session payment source is required.")
        if type(grace_period_seconds) is not int or grace_period_seconds < 0:
            raise ValueError("A nonnegative server grace duration is required.")
        try:
            timedelta(seconds=grace_period_seconds)
        except OverflowError:
            raise ValueError("Server grace duration is not representable.") from None
        self.grace_period_seconds = grace_period_seconds
        self._configured_grace_period_seconds = grace_period_seconds
        self.session, self.sync = session, sync
        self.repository, self.events, self.source = repository, events, payment_source
        self.source_type = payment_source.source_type
        self.audit_platform = payment_source.audit_platform
        self.clock = now_provider or (lambda: datetime.now(timezone.utc))

    def _check(self, transaction, frame):
        if (
            frame["commit_attempted"]
            or type(self.grace_period_seconds) is not int
            or self.grace_period_seconds != self._configured_grace_period_seconds
            or transaction is None or transaction.is_active is not True
            or self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or self.source.source_type != self.source_type
            or self.source.audit_platform != self.audit_platform
            or any(bool(getattr(self.session, name)) for name in (
                "new", "dirty", "deleted",
            ))
        ):
            raise SubscriptionActivationOperationError(
                "An unchanged, flushed outer subscription transaction is required."
            )

    def _fact(self, value, transaction, now):
        if (
            not isinstance(value, SubscriptionPaymentFact)
            or value.transaction is not transaction
            or any(not isinstance(getattr(value, name), UUID) for name in (
                "payment_id", "payment_audit_event_id", "tenant_id",
                "module_id", "plan_id", "created_by_user_id",
            ))
            or value.audit_user_id is not None
            and not isinstance(value.audit_user_id, UUID)
            or type(value.plan_row_version) is not int
            or not 1 <= value.plan_row_version <= MAX_VERSION
            or type(value.post_expiry_policy) is not str
            or value.post_expiry_policy not in EXPIRY_POLICIES
            or type(value.reason) is not str
            or not value.reason.strip() or len(value.reason) > 4000
        ):
            raise SubscriptionActivationOperationError(
                "Verified subscription payment context differs."
            )
        validate_entitlement_quota(
            quota_mode=value.quota_mode, quota_limit=value.quota_limit,
        )
        start, end = validate_entitlement_period(
            valid_from=value.valid_from, valid_until=value.valid_until,
        )
        created = instant(value.payment_created_at)
        if created > now:
            raise SubscriptionActivationOperationError("Payment follows activation time.")
        return replace(
            value, valid_from=start, valid_until=end, payment_created_at=created,
        )

    async def activate(
        self, *, actor, payment_result, source_request, trace_id=None,
    ):
        """Insert access and audit; the outer workflow owns receipt and commit."""
        if self.sync.info.get(GUARD_KEY) is not None:
            raise SubscriptionActivationOperationError("Nested subscription activation unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise SubscriptionActivationOperationError(
                "Only the outer workflow may commit after subscription activation."
            )

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            self._check(transaction, frame)
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
            ):
                raise SubscriptionActivationOperationError("Activation trace is invalid.")
            now = instant(self.clock())
            with self.session.no_autoflush:
                await self.repository.require_runtime()
                self._check(transaction, frame)
                verified = await self.source.revalidate_payment(
                    actor=actor,
                    payment_result=payment_result,
                    source_request=source_request,
                    transaction=transaction, frame=frame,
                    trace_id=trace_id, phase="ADMISSION",
                )
                self._check(transaction, frame)
                fact = self._fact(verified, transaction, now)

                registration = await self.repository.lock_registration()
                self._check(transaction, frame)
                if (
                    not isinstance(registration, Mapping)
                    or set(registration) != {
                        "module_id", "registry_module_code",
                        "suite_id", "suite_code", "suite_module_id",
                    }
                    or registration["module_id"] != fact.module_id
                    or any(not isinstance(registration[name], UUID) for name in (
                        "module_id", "suite_id", "suite_module_id",
                    ))
                    or registration["registry_module_code"] != "construction.core"
                    or registration["suite_code"] != "construction"
                ):
                    raise SubscriptionActivationOperationError(
                        "Canonical subscription module registration differs."
                    )

                values = {
                    "id": uuid4(),
                    "tenant_id": fact.tenant_id,
                    "module_id": fact.module_id,
                    "module_code": "CONSTRUCTION",
                    "plan_id": fact.plan_id,
                    "status": "ACTIVE",
                    "source_type": self.source_type,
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
                    "created_at": now,
                    "updated_at": now,
                }
                try:
                    available = await self.repository.assert_non_free_window_available(
                        tenant_id=fact.tenant_id, module_id=fact.module_id,
                        valid_from=fact.valid_from, valid_until=fact.valid_until,
                        as_of=instant(self.clock()),
                        grace_period_seconds=self.grace_period_seconds,
                    )
                except EntitlementWindowConflict:
                    raise SubscriptionActivationConflict(
                        "Another non-FREE entitlement overlaps this period."
                    ) from None
                self._check(transaction, frame)
                if available is not True:
                    raise SubscriptionActivationOperationError("Non-FREE window was not verified.")
                refreshed = await self.source.revalidate_payment(
                    actor=actor, payment_result=payment_result,
                    source_request=source_request, transaction=transaction,
                    frame=frame, trace_id=trace_id, phase="ADMISSION",
                )
                self._check(transaction, frame)
                if self._fact(refreshed, transaction, instant(self.clock())) != fact:
                    raise SubscriptionActivationOperationError(
                        "Payment context changed while checking the access window."
                    )
                changed = await self.repository.insert_access(values=values)
                self._check(transaction, frame)
                if not isinstance(changed, Mapping) or dict(changed) != values:
                    raise SubscriptionActivationOperationError(
                        "Created subscription entitlement context differs."
                    )
                entitlement = PlatformModuleEntitlementState(**dict(changed))
                payload = {
                    "payment_id": str(fact.payment_id),
                    "payment_audit_event_id": str(fact.payment_audit_event_id),
                    "module_code": "CONSTRUCTION",
                    "module_id": str(fact.module_id),
                    "plan_id": str(fact.plan_id),
                    "plan_row_version": fact.plan_row_version,
                    "source_type": self.source_type,
                    "status": "ACTIVE",
                    "valid_from": fact.valid_from.isoformat(),
                    "valid_until": (
                        fact.valid_until.isoformat()
                        if fact.valid_until is not None else None
                    ),
                    "quota_mode": fact.quota_mode,
                    "quota_limit": fact.quota_limit,
                    "post_expiry_policy": fact.post_expiry_policy,
                    "reason": fact.reason,
                    "row_version": 1,
                }
                audit = await self.events.create_event(
                    event_type="platform_module_access_activated",
                    tenant_id=fact.tenant_id,
                    user_id=fact.audit_user_id,
                    entity_type="module_entitlement",
                    entity_id=entitlement.id,
                    payload=payload,
                    platform=self.audit_platform,
                    trace_id=trace_id,
                )
                self._check(transaction, frame)
                if (
                    not isinstance(getattr(audit, "id", None), UUID)
                    or audit.tenant_id != fact.tenant_id
                    or audit.user_id != fact.audit_user_id
                    or audit.event_type != "platform_module_access_activated"
                    or audit.entity_type != "module_entitlement"
                    or audit.entity_id != entitlement.id
                    or audit.payload != payload
                    or audit.platform != self.audit_platform
                    or type(audit.trace_id) is not str or not audit.trace_id
                    or trace_id is not None and audit.trace_id != trace_id
                ):
                    raise SubscriptionActivationOperationError(
                        "Mandatory subscription audit context differs."
                    )
                audit_id = audit.id
                final = await self.source.revalidate_payment(
                    actor=actor,
                    payment_result=payment_result,
                    source_request=source_request,
                    transaction=transaction, frame=frame,
                    trace_id=trace_id, phase="FINALIZE",
                )
                self._check(transaction, frame)
                if self._fact(final, transaction, instant(self.clock())) != fact:
                    raise SubscriptionActivationOperationError(
                        "Confirmed payment changed during activation."
                    )
                return SubscriptionActivationResult(entitlement, audit_id)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise SubscriptionActivationOperationError(
                    "Subscription activation rollback failed."
                ) from None
            raise
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
