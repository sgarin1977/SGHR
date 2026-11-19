"""Authorized received-payment recording in the canonical Platform table."""
# CON_B013_AUTHORIZED_BANK_TRANSFER_V1
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.orm import Session

from database.repositories.platform_module_payments import (
    bank_transfer_values, instant,
)
from services.api_identity import ApiActorContext
from services.platform_currency_catalog import require_platform_currency
from services.platform_entitlement_limits import validate_entitlement_period
from services.platform_subscription_admin import (
    PlatformSubscriptionAdminAuthority, SubscriptionAdminDenied,
    build_platform_subscription_admin_policy,
)
from services.platform_subscription_plans import (
    SubscriptionPlanView,
    _state as validate_subscription_plan,
)

GUARD_KEY = "_platform_module_bank_transfer_guard_v1"


class ModuleBankTransferError(Exception):
    pass


class ModuleBankTransferValidationError(ModuleBankTransferError, ValueError):
    pass


class ModuleBankTransferUnavailable(ModuleBankTransferError):
    pass


class ModuleBankTransferOperationError(ModuleBankTransferError):
    pass


@dataclass(frozen=True)
class ModuleBankTransferRequest:
    tenant_id: UUID
    plan_id: UUID
    amount: Decimal
    currency: str
    paid_at: datetime
    period_start: datetime
    period_end: datetime | None
    payment_reference: str = field(repr=False)


@dataclass(frozen=True)
class RecordedModulePayment:
    payment_id: UUID
    tenant_id: UUID
    module_id: UUID
    plan: SubscriptionPlanView
    amount: Decimal
    currency: str
    paid_at: datetime
    period_start: datetime
    period_end: datetime | None
    payment_reference: str = field(repr=False)
    recorded_by_user_id: UUID
    created_at: datetime


@dataclass(frozen=True)
class ModuleBankTransferResult:
    payment: RecordedModulePayment
    audit_event_id: UUID


def request_values(request, *, now):
    try:
        if (
            not isinstance(request, ModuleBankTransferRequest)
            or not isinstance(request.tenant_id, UUID)
            or not isinstance(request.plan_id, UUID)
            or type(request.payment_reference) is not str
            or not request.payment_reference.strip()
            or len(request.payment_reference) > 4000
        ):
            raise ValueError
        require_platform_currency(request.currency)
        start, end = validate_entitlement_period(
            valid_from=request.period_start,
            valid_until=request.period_end,
        )
        values = bank_transfer_values({
            "id": uuid4(),
            "tenant_id": request.tenant_id,
            "invoice_id": None,
            "amount": request.amount,
            "currency": request.currency,
            "payment_method": "bank_transfer",
            "provider": None,
            "provider_payment_id": None,
            "status": "paid",
            "paid_at": request.paid_at,
            "metadata": {},
            "created_at": now,
            "user_id": None,
            "subscription_id": None,
            "updated_at": now,
            "failed_at": None,
            "failure_reason": None,
        })
        return values, start, end, request.payment_reference.strip()
    except ValueError:
        raise ModuleBankTransferValidationError(
            "The received bank-transfer request is invalid."
        ) from None


class PlatformModuleBankTransferService:
    def __init__(
        self, *, session, payments, targets, plans, admin_policy, events,
        now_provider=None,
    ):
        sync = getattr(session, "sync_session", None)
        ports = (
            (payments, ("require_runtime", "insert_bank_transfer")),
            (targets, ("lock_target", "lock_registration")),
            (plans, ("lock_active",)),
            (admin_policy, ("require_actor",)),
            (events, ("create_event",)),
        )
        if (
            not isinstance(sync, Session)
            or any(
                getattr(port, "session", None) is not session
                or any(not callable(getattr(port, name, None)) for name in methods)
                for port, methods in ports
            )
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("Explicit shared-session payment collaborators required.")
        self.session, self.sync = session, sync
        self.payments, self.targets, self.plans = payments, targets, plans
        self.admin_policy, self.events = admin_policy, events
        self.clock = now_provider or (lambda: datetime.now(timezone.utc))

    def _check(self, transaction, frame):
        if (
            frame["commit_attempted"]
            or transaction is None or transaction.is_active is not True
            or self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or any(bool(getattr(self.session, name)) for name in (
                "new", "dirty", "deleted",
            ))
        ):
            raise ModuleBankTransferOperationError(
                "An unchanged, flushed outer payment transaction is required."
            )

    async def _authorize(self, actor, transaction, frame):
        authority = await self.admin_policy.require_actor(actor=actor)
        self._check(transaction, frame)
        if (
            not isinstance(authority, PlatformSubscriptionAdminAuthority)
            or (authority.user_id, authority.session_tenant_id) != (
                actor.user_id, actor.tenant_id,
            )
            or authority.transaction is not transaction
            or not isinstance(authority.role_ids, tuple)
            or not authority.role_ids
            or any(not isinstance(value, UUID) for value in authority.role_ids)
        ):
            raise ModuleBankTransferOperationError(
                "Payment administrator authority context differs."
            )

    async def record(self, *, actor, request, trace_id=None):
        """Record payment and audit; caller commits after this method returns.

        No invoice, legacy personal subscription or module entitlement is created.
        Payment facts stay separate from the later activation command.
        """
        if self.sync.info.get(GUARD_KEY) is not None:
            raise ModuleBankTransferOperationError("Nested payment recording is unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise ModuleBankTransferOperationError(
                "Only the outer workflow may commit after payment recording."
            )

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            self._check(transaction, frame)
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("An active Platform administrator is required.")
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
            ):
                raise ModuleBankTransferValidationError("Payment trace identifier is invalid.")
            try:
                now = instant(self.clock())
            except ValueError:
                raise ModuleBankTransferOperationError("Payment clock is invalid.") from None
            selected, start, end, reference = request_values(request, now=now)

            with self.session.no_autoflush:
                await self.payments.require_runtime()
                self._check(transaction, frame)
                await self._authorize(actor, transaction, frame)

                target = await self.targets.lock_target(tenant_id=request.tenant_id)
                self._check(transaction, frame)
                if target is None:
                    raise ModuleBankTransferUnavailable("The payment target is unavailable.")
                if (
                    not isinstance(target, Mapping)
                    or set(target) != {"id", "status"}
                    or target["id"] != request.tenant_id
                    or target["status"] not in ("active", "paused", "suspended")
                ):
                    raise ModuleBankTransferOperationError("Payment organization context differs.")

                registration = await self.targets.lock_registration()
                self._check(transaction, frame)
                if (
                    not isinstance(registration, Mapping)
                    or set(registration) != {
                        "module_id", "registry_module_code",
                        "suite_id", "suite_code", "suite_module_id",
                    }
                    or any(not isinstance(registration[name], UUID) for name in (
                        "module_id", "suite_id", "suite_module_id",
                    ))
                    or registration["registry_module_code"] != "construction.core"
                    or registration["suite_code"] != "construction"
                ):
                    raise ModuleBankTransferOperationError("Payment module registration differs.")

                plan_row = await self.plans.lock_active(plan_id=request.plan_id)
                self._check(transaction, frame)
                if plan_row is None:
                    raise ModuleBankTransferUnavailable("The payment target is unavailable.")
                plan = validate_subscription_plan(plan_row, "CONSTRUCTION")
                if plan.id != request.plan_id:
                    raise ModuleBankTransferOperationError("Payment plan identity differs.")

                context = {
                    "schema_version": 1,
                    "module_code": "CONSTRUCTION",
                    "module_id": str(registration["module_id"]),
                    "plan": {
                        "id": str(plan.id),
                        "row_version": plan.row_version,
                        "code": plan.code,
                        "name": plan.name,
                        "price": str(plan.price),
                        "currency": plan.currency,
                        "billing_period": plan.billing_period,
                        "quota_mode": plan.quota_mode,
                        "quota_limit": plan.quota_limit,
                    },
                    "period_start": start.isoformat(),
                    "period_end": end.isoformat() if end is not None else None,
                    "payment_reference": reference,
                    "recorded_by_user_id": str(actor.user_id),
                }
                selected["metadata"] = {"platform_module_payment": context}
                await self._authorize(actor, transaction, frame)
                payment_row = await self.payments.insert_bank_transfer(values=selected)
                self._check(transaction, frame)
                if not isinstance(payment_row, Mapping) or dict(payment_row) != selected:
                    raise ModuleBankTransferOperationError("Recorded payment context differs.")

                payload = {
                    **context,
                    "payment_id": str(selected["id"]),
                    "amount": str(selected["amount"]),
                    "currency": selected["currency"],
                    "payment_method": "bank_transfer",
                    "paid_at": selected["paid_at"].isoformat(),
                }
                audit = await self.events.create_event(
                    event_type="platform_module_payment_recorded",
                    tenant_id=request.tenant_id,
                    user_id=actor.user_id,
                    entity_type="payment",
                    entity_id=selected["id"],
                    payload=payload,
                    platform="api",
                    trace_id=trace_id,
                )
                self._check(transaction, frame)
                if (
                    not isinstance(getattr(audit, "id", None), UUID)
                    or audit.tenant_id != request.tenant_id
                    or audit.user_id != actor.user_id
                    or audit.event_type != "platform_module_payment_recorded"
                    or audit.entity_type != "payment"
                    or audit.entity_id != selected["id"]
                    or audit.platform != "api" or audit.payload != payload
                    or type(audit.trace_id) is not str or not audit.trace_id
                    or trace_id is not None and audit.trace_id != trace_id
                ):
                    raise ModuleBankTransferOperationError("Mandatory payment audit context differs.")
                audit_id = audit.id
                await self._authorize(actor, transaction, frame)
                self._check(transaction, frame)
                return ModuleBankTransferResult(
                    RecordedModulePayment(
                        payment_id=selected["id"],
                        tenant_id=request.tenant_id,
                        module_id=registration["module_id"],
                        plan=plan,
                        amount=selected["amount"],
                        currency=selected["currency"],
                        paid_at=selected["paid_at"],
                        period_start=start,
                        period_end=end,
                        payment_reference=reference,
                        recorded_by_user_id=actor.user_id,
                        created_at=now,
                    ),
                    audit_id,
                )
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ModuleBankTransferOperationError("Payment rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                ModuleBankTransferError, SubscriptionAdminDenied,
            )):
                raise
            raise ModuleBankTransferOperationError("Bank-transfer recording failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_module_bank_transfer_service(session, *, now_provider=None):
    from database.repositories.event import EventRepository
    from database.repositories.platform_manual_module_access import (
        PlatformManualModuleAccessRepository,
    )
    from database.repositories.platform_module_payment_plans import (
        PlatformModulePaymentPlanRepository,
    )
    from database.repositories.platform_module_payments import (
        PlatformModulePaymentRepository,
    )
    return PlatformModuleBankTransferService(
        session=session,
        payments=PlatformModulePaymentRepository(session),
        targets=PlatformManualModuleAccessRepository(session),
        plans=PlatformModulePaymentPlanRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
        events=EventRepository(session),
        now_provider=now_provider,
    )
