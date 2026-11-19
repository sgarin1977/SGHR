"""Record a bank payment and activate one explicitly supplied paid period.

The outer workflow owns idempotency and the final commit. This service does
not choose effective access, debit quota, renew another right or change FREE.
"""
# CON_B014_PAID_MODULE_ACTIVATION_SERVICE_V1
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import event

from services.api_identity import ApiActorContext
from services.platform_entitlement_limits import validate_entitlement_quota
from services.platform_module_bank_transfer import (
    ModuleBankTransferRequest, ModuleBankTransferResult, RecordedModulePayment,
    ModuleBankTransferValidationError, ModuleBankTransferUnavailable,
    ModuleBankTransferOperationError, PlatformModuleBankTransferService,
    build_platform_module_bank_transfer_service, request_values,
)
from services.platform_module_entitlements import (
    MAX_VERSION, EXPIRY_POLICIES, PlatformModuleEntitlementState,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from services.platform_subscription_plans import SubscriptionPlanView
from database.repositories.platform_module_payments import instant
# CON_B015_SUBSCRIPTION_CORE_V1
from services.platform_subscription_activation import (
    PlatformSubscriptionService, SubscriptionPaymentFact,
    SubscriptionActivationConflict,
)

GUARD_KEY = "_platform_paid_module_activation_guard_v1"


class PaidModuleActivationValidationError(ModuleBankTransferValidationError):
    pass


class PaidModuleActivationOperationError(ModuleBankTransferOperationError):
    pass


class PaidModuleActivationConflict(PaidModuleActivationOperationError):
    status_code = 409
    code = "ENTITLEMENT_CONFLICT"


@dataclass(frozen=True)
class PaidModuleActivationRequest:
    payment: ModuleBankTransferRequest
    post_expiry_policy: str


@dataclass(frozen=True)
class PaidModuleActivationResult:
    payment_result: ModuleBankTransferResult
    entitlement: PlatformModuleEntitlementState
    access_audit_event_id: UUID


def payment_expectation(result, *, actor, request):
    """Bind a typed bank-service result back to its persisted canonical facts."""
    try:
        if (
            not isinstance(result, ModuleBankTransferResult)
            or not isinstance(result.payment, RecordedModulePayment)
            or not isinstance(result.audit_event_id, UUID)
        ):
            raise ValueError
        payment = result.payment
        plan = payment.plan
        if (
            not isinstance(plan, SubscriptionPlanView)
            or any(not isinstance(value, UUID) for value in (
                payment.payment_id, payment.tenant_id, payment.module_id,
                payment.recorded_by_user_id, plan.id,
            ))
            or payment.tenant_id != request.tenant_id
            or payment.recorded_by_user_id != actor.user_id
            or plan.id != request.plan_id
            or plan.module_code != "CONSTRUCTION"
            or type(plan.row_version) is not int
            or not 1 <= plan.row_version <= MAX_VERSION
        ):
            raise ValueError
        validate_entitlement_quota(
            quota_mode=plan.quota_mode, quota_limit=plan.quota_limit,
        )
        selected, start, end, reference = request_values(
            request, now=payment.created_at,
        )
        if (
            type(payment.amount) is not type(selected["amount"])
            or payment.amount != selected["amount"]
            or payment.currency != selected["currency"]
            or instant(payment.paid_at) != selected["paid_at"]
            or instant(payment.period_start) != start
            or (
                None if payment.period_end is None
                else instant(payment.period_end)
            ) != end
            or payment.payment_reference != reference
        ):
            raise ValueError
        context = {
            "schema_version": 1,
            "module_code": "CONSTRUCTION",
            "module_id": str(payment.module_id),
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
        selected["id"] = payment.payment_id
        selected["metadata"] = {"platform_module_payment": context}
        audit_payload = {
            **context,
            "payment_id": str(payment.payment_id),
            "amount": str(selected["amount"]),
            "currency": selected["currency"],
            "payment_method": "bank_transfer",
            "paid_at": selected["paid_at"].isoformat(),
        }
        return selected, audit_payload
    except Exception:
        raise PaidModuleActivationOperationError(
            "Recorded payment facts do not match the activation command."
        ) from None


class BankTransferSubscriptionSource:
    """Manual-source authorization and native payment provenance."""
    source_type = "PAID_OFFLINE"
    audit_platform = "api"

    def __init__(self, owner):
        self.owner = owner
        self.session = owner.session

    async def revalidate_payment(
        self, *, actor, payment_result, source_request,
        transaction, frame, trace_id, phase,
    ):
        owner = self.owner
        if (
            phase not in ("ADMISSION", "FINALIZE")
            or not isinstance(source_request, PaidModuleActivationRequest)
            or not isinstance(source_request.payment, ModuleBankTransferRequest)
        ):
            raise PaidModuleActivationValidationError("Bank activation context is invalid.")
        await owner._authorize(actor, transaction, frame)
        selected, expected_audit = payment_expectation(
            payment_result, actor=actor, request=source_request.payment,
        )
        payment = payment_result.payment
        row = await owner.bank.payments.get_for_update(
            tenant_id=source_request.payment.tenant_id,
            payment_id=payment.payment_id,
        )
        owner._check(transaction, frame)
        if not isinstance(row, Mapping) or dict(row) != selected:
            raise PaidModuleActivationOperationError(
                "Persisted payment does not match the activation."
            )
        audit = await owner.repository.lock_payment_audit(
            tenant_id=source_request.payment.tenant_id,
            user_id=actor.user_id,
            payment_id=payment.payment_id,
            audit_id=payment_result.audit_event_id,
        )
        owner._check(transaction, frame)
        if (
            not isinstance(audit, Mapping)
            or set(audit) != {
                "id", "tenant_id", "user_id", "event_type",
                "entity_type", "entity_id", "payload", "platform", "trace_id",
            }
            or audit["id"] != payment_result.audit_event_id
            or audit["tenant_id"] != source_request.payment.tenant_id
            or audit["user_id"] != actor.user_id
            or audit["entity_id"] != payment.payment_id
            or audit["entity_type"] != "payment"
            or audit["event_type"] != "platform_module_payment_recorded"
            or audit["payload"] != expected_audit
            or audit["platform"] != "api"
            or type(audit["trace_id"]) is not str or not audit["trace_id"]
            or trace_id is not None and audit["trace_id"] != trace_id
        ):
            raise PaidModuleActivationOperationError(
                "Persisted payment audit does not authorize this activation."
            )
        return SubscriptionPaymentFact(
            payment_id=payment.payment_id,
            payment_audit_event_id=payment_result.audit_event_id,
            tenant_id=payment.tenant_id,
            module_id=payment.module_id,
            plan_id=payment.plan.id,
            plan_row_version=payment.plan.row_version,
            quota_mode=payment.plan.quota_mode,
            quota_limit=payment.plan.quota_limit,
            valid_from=payment.period_start,
            valid_until=payment.period_end,
            post_expiry_policy=source_request.post_expiry_policy,
            created_by_user_id=actor.user_id,
            audit_user_id=actor.user_id,
            reason=payment.payment_reference,
            payment_created_at=payment.created_at,
            transaction=transaction,
        )


class PlatformPaidModuleActivationService:
    def __init__(
        self, *, session, bank_service, repository, events, grace_period_seconds=0,
    ):
        if (
            not isinstance(bank_service, PlatformModuleBankTransferService)
            or bank_service.session is not session
            or getattr(repository, "session", None) is not session
            or getattr(events, "session", None) is not session
            or any(not callable(getattr(repository, name, None)) for name in (
                "require_runtime", "insert_access", "lock_payment_audit",
            ))
            or not callable(getattr(bank_service.payments, "get_for_update", None))
            or not callable(getattr(events, "create_event", None))
        ):
            raise ValueError("Shared-session bank and paid-access collaborators required.")
        self.session, self.bank = session, bank_service
        self.repository, self.events = repository, events
        self.sync, self.clock = bank_service.sync, bank_service.clock
        self.subscription = PlatformSubscriptionService(
            session=session, repository=repository, events=events,
            payment_source=BankTransferSubscriptionSource(self),
            now_provider=lambda: self.clock(),
            grace_period_seconds=grace_period_seconds,
        )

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
            raise PaidModuleActivationOperationError(
                "An unchanged, flushed outer activation transaction is required."
            )

    async def _authorize(self, actor, transaction, frame):
        await self.bank._authorize(actor, transaction, frame)
        self._check(transaction, frame)

    async def record_and_activate(self, *, actor, request, trace_id=None):
        if self.sync.info.get(GUARD_KEY) is not None:
            raise PaidModuleActivationOperationError("Nested paid activation is unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise PaidModuleActivationOperationError(
                "Only the outer workflow may commit after paid activation."
            )

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            self._check(transaction, frame)
            if (
                not isinstance(request, PaidModuleActivationRequest)
                or not isinstance(request.payment, ModuleBankTransferRequest)
                or type(request.post_expiry_policy) is not str
                or request.post_expiry_policy not in EXPIRY_POLICIES
            ):
                raise PaidModuleActivationValidationError(
                    "An explicit payment and post-expiry policy are required."
                )
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("An active Platform administrator is required.")

            with self.session.no_autoflush:
                bank_result = await self.bank.record(
                    actor=actor, request=request.payment, trace_id=trace_id,
                )
                self._check(transaction, frame)
                activated = await self.subscription.activate(
                    actor=actor, payment_result=bank_result,
                    source_request=request, trace_id=trace_id,
                )
                self._check(transaction, frame)
                return PaidModuleActivationResult(
                    bank_result, activated.entitlement, activated.audit_event_id,
                )
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise PaidModuleActivationOperationError(
                    "Paid activation rollback failed."
                ) from None
            if isinstance(error, SubscriptionActivationConflict):
                raise PaidModuleActivationConflict(
                    "Another non-FREE entitlement overlaps this period."
                ) from None
            if not isinstance(error, Exception) or isinstance(error, (
                SubscriptionAdminDenied,
                ModuleBankTransferValidationError,
                ModuleBankTransferUnavailable,
                PaidModuleActivationOperationError,
            )):
                raise
            raise PaidModuleActivationOperationError("Paid activation failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_paid_module_activation_service(
    session, *, now_provider=None, grace_period_seconds=0,
):
    from database.repositories.platform_paid_module_access import (
        PlatformPaidModuleAccessRepository,
    )
    bank = build_platform_module_bank_transfer_service(
        session, now_provider=now_provider,
    )
    return PlatformPaidModuleActivationService(
        session=session,
        bank_service=bank,
        repository=PlatformPaidModuleAccessRepository(session),
        events=bank.events,
        grace_period_seconds=grace_period_seconds,
    )

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
