"""One commit for payment, paid access, audits and encrypted idempotency receipt."""
# CON_B014_PAID_ACTIVATION_WORKFLOW_V1
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from sqlalchemy import event

from database.repositories.platform_module_payments import instant
from services.api_idempotency import (
    ApiIdempotencyKeyReusedError, ApiIdempotencyReservation,
    build_api_idempotency_service, hash_request_payload,
)
from services.api_identity import ApiActorContext
from services.platform_module_bank_transfer import (
    ModuleBankTransferError, ModuleBankTransferValidationError, request_values,
)
from services.platform_module_entitlements import EXPIRY_POLICIES
from services.platform_paid_module_activation import (
    PaidModuleActivationRequest, PaidModuleActivationOperationError,
    PaidModuleActivationValidationError, PlatformPaidModuleActivationService,
    build_platform_paid_module_activation_service,
)
from services.platform_paid_activation_receipt import (
    encode_activation_result, decode_activation_result,
)
from services.platform_subscription_admin import SubscriptionAdminDenied

OPERATION = "platform.module_entitlement.paid.bank_transfer.activate"
GUARD_KEY = "_platform_paid_activation_workflow_guard_v1"


class PaidModuleActivationInProgress(PaidModuleActivationOperationError):
    status_code = 409
    code = "idempotency_in_progress"


def activation_payload(request, *, as_of):
    if (
        not isinstance(request, PaidModuleActivationRequest)
        or type(request.post_expiry_policy) is not str
        or request.post_expiry_policy not in EXPIRY_POLICIES
    ):
        raise PaidModuleActivationValidationError(
            "An explicit paid activation request is required."
        )
    selected, start, end, reference = request_values(request.payment, now=as_of)
    return {
        "schema_version": 1,
        "module_code": "CONSTRUCTION",
        "payment": {
            "tenant_id": str(selected["tenant_id"]),
            "plan_id": str(request.payment.plan_id),
            "amount": format(selected["amount"], ".2f"),
            "currency": selected["currency"],
            "paid_at": selected["paid_at"].isoformat(),
            "period_start": start.isoformat(),
            "period_end": end.isoformat() if end is not None else None,
            "payment_reference": reference,
        },
        "post_expiry_policy": request.post_expiry_policy,
    }


class PlatformPaidModuleActivationWorkflow:
    def __init__(self, *, session, activation_service, idempotency_service):
        records = getattr(idempotency_service, "repository", None)
        codec = getattr(idempotency_service, "response_codec", None)
        if (
            not isinstance(activation_service, PlatformPaidModuleActivationService)
            or activation_service.session is not session
            or getattr(records, "session", None) is not session
            or any(not callable(getattr(records, name, None)) for name in (
                "reserve_record", "get_active_record_for_update",
            ))
            or any(not callable(getattr(idempotency_service, name, None))
                   for name in ("reserve", "complete"))
            or any(not callable(getattr(codec, name, None))
                   for name in ("encrypt", "decrypt"))
            or any(not callable(getattr(session, name, None))
                   for name in ("commit", "rollback"))
        ):
            raise ValueError("Shared paid activation and encrypted atomic receipts required.")
        self.session, self.service = session, activation_service
        self.idempotency = idempotency_service

    def _now(self):
        return instant(self.service.clock())

    def _record(self, record, *, actor, key, payload):
        values = {name: getattr(record, name, None) for name in (
            "id", "tenant_id", "principal_type", "principal_id", "operation",
            "key_hash", "request_hash", "status", "created_at", "expires_at",
            "response_status",
        )}
        now = self._now()
        if (
            not isinstance(values["id"], UUID)
            or values["tenant_id"] != actor.tenant_id
            or values["principal_type"] != "user"
            or values["principal_id"] != actor.user_id
            or values["operation"] != OPERATION
            or values["key_hash"] != sha256(key.encode("utf-8")).hexdigest()
            or values["request_hash"] != hash_request_payload(payload)
            or values["status"] not in ("processing", "completed")
            or instant(values["created_at"]) > now
            or instant(values["expires_at"]) <= now
        ):
            raise PaidModuleActivationOperationError("Paid activation receipt context differs.")
        return values

    async def create(self, *, actor, request, idempotency_key, trace_id=None):
        sync = self.service.sync
        if sync.info.get(GUARD_KEY) is not None:
            raise PaidModuleActivationOperationError("Nested paid workflow is unavailable.")
        token = object()
        frame = {"commit_attempted": False, "allow_commit": False}
        transaction = self.session.get_transaction()
        installed = False

        def guard_commit(_session):
            if not frame["allow_commit"]:
                frame["commit_attempted"] = True
                raise PaidModuleActivationOperationError(
                    "Only the completed paid activation workflow may commit."
                )

        sync.info[GUARD_KEY] = token
        try:
            event.listen(sync, "before_commit", guard_commit)
            installed = True
            self.service._check(transaction, frame)
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("An active Platform administrator is required.")
            if (
                type(idempotency_key) is not str
                or not idempotency_key.strip() or len(idempotency_key) > 255
            ):
                raise PaidModuleActivationValidationError("A valid idempotency key is required.")
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
            ):
                raise PaidModuleActivationValidationError("The trace identifier is invalid.")
            payload = activation_payload(request, as_of=self._now())

            with self.session.no_autoflush:
                await self.service.repository.require_runtime()
                self.service._check(transaction, frame)
                await self.service._authorize(actor, transaction, frame)
                reservation = await self.idempotency.reserve(
                    tenant_id=actor.tenant_id,
                    principal_type="user", principal_id=actor.user_id,
                    operation=OPERATION, idempotency_key=idempotency_key,
                    payload=payload, now=self._now(),
                )
                self.service._check(transaction, frame)
                if (
                    not isinstance(reservation, ApiIdempotencyReservation)
                    or type(reservation.is_replay) is not bool
                ):
                    raise PaidModuleActivationOperationError("Paid reservation type differs.")
                saved = self._record(
                    reservation.record, actor=actor, key=idempotency_key, payload=payload,
                )
                await self.service._authorize(actor, transaction, frame)

                if reservation.is_replay:
                    if saved["status"] == "processing" and reservation.response_status is None:
                        raise PaidModuleActivationInProgress("Paid activation is processing.")
                    if (
                        saved["status"] != "completed"
                        or type(reservation.response_status) is not int
                        or reservation.response_status != 201
                        or type(saved["response_status"]) is not int
                        or saved["response_status"] != 201
                    ):
                        raise PaidModuleActivationOperationError("Completed paid receipt differs.")
                    result = decode_activation_result(
                        reservation.response_payload,
                        actor=actor, request=request, now=self._now(),
                    )
                else:
                    if saved["status"] != "processing" or saved["response_status"] is not None:
                        raise PaidModuleActivationOperationError("Fresh paid receipt differs.")
                    result = await self.service.record_and_activate(
                        actor=actor, request=request, trace_id=trace_id,
                    )
                    self.service._check(transaction, frame)
                    snapshot = encode_activation_result(result)
                    result = decode_activation_result(
                        snapshot, actor=actor, request=request, now=self._now(),
                    )

                    # Fresh policy checks expire ORM instances. Reload the
                    # receipt through awaited SQL before completing it.
                    await self.service._authorize(actor, transaction, frame)
                    fresh = await self.idempotency.repository.get_active_record_for_update(
                        tenant_id=actor.tenant_id,
                        principal_type="user", principal_id=actor.user_id,
                        operation=OPERATION, key_hash=saved["key_hash"], now=self._now(),
                    )
                    self.service._check(transaction, frame)
                    checked = self._record(
                        fresh, actor=actor, key=idempotency_key, payload=payload,
                    )
                    if checked["id"] != saved["id"] or checked["status"] != "processing":
                        raise PaidModuleActivationOperationError("Locked paid receipt differs.")
                    completed = await self.idempotency.complete(
                        reservation=replace(reservation, record=fresh),
                        response_status=201, response_payload=snapshot, now=self._now(),
                    )
                    self.service._check(transaction, frame)
                    finished = self._record(
                        completed, actor=actor, key=idempotency_key, payload=payload,
                    )
                    if (
                        finished["id"] != saved["id"]
                        or finished["status"] != "completed"
                        or type(finished["response_status"]) is not int
                        or finished["response_status"] != 201
                        or self.idempotency.response_codec.decrypt(
                            completed.response_ciphertext
                        ) != snapshot
                    ):
                        raise PaidModuleActivationOperationError("Saved paid receipt differs.")

                await self.service._authorize(actor, transaction, frame)
                self.service._check(transaction, frame)
                frame["allow_commit"] = True
                await self.session.commit()
                if self.session.in_transaction():
                    raise PaidModuleActivationOperationError("Paid workflow did not complete.")
                return result
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise PaidModuleActivationOperationError("Paid workflow rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                ModuleBankTransferError, SubscriptionAdminDenied,
                ApiIdempotencyKeyReusedError,
            )):
                raise
            raise PaidModuleActivationOperationError("Paid activation workflow failed.") from None
        finally:
            try:
                if installed:
                    event.remove(sync, "before_commit", guard_commit)
            finally:
                if sync.info.get(GUARD_KEY) is token:
                    sync.info.pop(GUARD_KEY)


def build_platform_paid_module_activation_workflow(
    session, *, idempotency_encryption_key, now_provider=None,
    grace_period_seconds=0,
):
    return PlatformPaidModuleActivationWorkflow(
        session=session,
        activation_service=build_platform_paid_module_activation_service(
            session, now_provider=now_provider,
            grace_period_seconds=grace_period_seconds,
        ),
        idempotency_service=build_api_idempotency_service(
            session, encryption_key=idempotency_encryption_key,
        ),
    )

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
