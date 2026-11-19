"""Atomic manual access, audit and shared encrypted idempotency receipt."""
# CON_B007_MANUAL_ACCESS_WORKFLOW_V1
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID

from sqlalchemy import event

from services.api_idempotency import (
    ApiIdempotencyKeyReusedError, ApiIdempotencyReservation,
    build_api_idempotency_service, hash_request_payload,
)
from services.api_identity import ApiActorContext
from services.platform_module_entitlements import PlatformModuleEntitlementState
from services.platform_manual_module_access import (
    ManualModuleAccessError, ManualModuleAccessValidationError,
    ManualModuleAccessOperationError, ManualModuleAccessResult,
    PlatformManualModuleAccessService,
    build_platform_manual_module_access_service, _request_values,
)
from services.platform_subscription_admin import SubscriptionAdminDenied

OPERATION = "platform.module_entitlement.manual.create"
GUARD_KEY = "_platform_manual_access_workflow_guard_v1"


class ManualModuleAccessInProgress(ManualModuleAccessOperationError):
    status_code = 409
    code = "idempotency_in_progress"


def manual_access_payload(request):
    values = _request_values(request)
    return {
        "module_code": "CONSTRUCTION",
        "tenant_id": str(values["tenant_id"]),
        "source_type": values["source_type"],
        "valid_from": values["valid_from"].isoformat(),
        "valid_until": (
            values["valid_until"].isoformat()
            if values["valid_until"] is not None else None
        ),
        "quota_mode": request.quota_mode,
        "quota_limit": request.quota_limit,
        "post_expiry_policy": values["post_expiry_policy"],
        "reason": values["reason"],
        "notes": values["notes"],
    }


def _error():
    return ManualModuleAccessOperationError("Manual access workflow state is invalid.")


def _uuid(value):
    if type(value) is not str:
        raise _error()
    try:
        identifier = UUID(value)
    except ValueError:
        raise _error() from None
    if str(identifier) != value:
        raise _error()
    return identifier


def _time(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise _error()
    return value.astimezone(timezone.utc)


class PlatformManualModuleAccessWorkflow:
    def __init__(self, *, session, manual_service, idempotency_service, now_provider=None):
        records = getattr(idempotency_service, "repository", None)
        codec = getattr(idempotency_service, "response_codec", None)
        if (
            not isinstance(manual_service, PlatformManualModuleAccessService)
            or manual_service.session is not session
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
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("Shared-session manual service and encrypted atomic receipts required.")
        self.session, self.service = session, manual_service
        self.idempotency = idempotency_service
        self.clock = now_provider or manual_service.clock

    def _now(self):
        return _time(self.clock())

    def _encode(self, result):
        if (
            not isinstance(result, ManualModuleAccessResult)
            or not isinstance(result.entitlement, PlatformModuleEntitlementState)
            or not isinstance(result.audit_event_id, UUID)
        ):
            raise _error()
        fields = asdict(result.entitlement)
        for name in ("id", "tenant_id", "module_id", "created_by_user_id"):
            if not isinstance(fields[name], UUID):
                raise _error()
            fields[name] = str(fields[name])
        if fields["plan_id"] is not None:
            raise _error()
        for name in ("valid_from", "valid_until", "created_at", "updated_at"):
            if name == "valid_until" and fields[name] is None:
                continue
            fields[name] = _time(fields[name]).isoformat()
        return {
            "schema_version": 1,
            "entitlement": fields,
            "audit_event_id": str(result.audit_event_id),
        }

    def _decode(self, payload, *, actor, request):
        try:
            if (
                not isinstance(payload, dict)
                or set(payload) != {"schema_version", "entitlement", "audit_event_id"}
                or type(payload["schema_version"]) is not int
                or payload["schema_version"] != 1
                or not isinstance(payload["entitlement"], dict)
                or set(payload["entitlement"])
                    != set(PlatformModuleEntitlementState.__dataclass_fields__)
            ):
                raise _error()
            fields = dict(payload["entitlement"])
            for name in ("id", "tenant_id", "module_id", "created_by_user_id"):
                fields[name] = _uuid(fields[name])
            for name in ("valid_from", "valid_until", "created_at", "updated_at"):
                if name == "valid_until" and fields[name] is None:
                    continue
                if type(fields[name]) is not str:
                    raise _error()
                fields[name] = _time(datetime.fromisoformat(fields[name]))

            expected = {
                **_request_values(request),
                "module_code": "CONSTRUCTION",
                "plan_id": None,
                "status": "ACTIVE",
                "created_by_user_id": actor.user_id,
            }
            if (
                any(fields[name] != value for name, value in expected.items())
                or type(fields["row_version"]) is not int or fields["row_version"] != 1
                or fields["quota_override"] is not None
                    and type(fields["quota_override"]) is not int
                or fields["created_at"] != fields["updated_at"]
                or fields["created_at"] > self._now()
            ):
                raise _error()
            result = ManualModuleAccessResult(
                PlatformModuleEntitlementState(**fields),
                _uuid(payload["audit_event_id"]),
            )
            if self._encode(result) != payload:
                raise _error()
            return result
        except ManualModuleAccessOperationError:
            raise
        except Exception:
            raise _error() from None

    def _record(self, record, *, actor, key, payload):
        fields = {name: getattr(record, name, None) for name in (
            "id", "tenant_id", "principal_type", "principal_id", "operation",
            "key_hash", "request_hash", "status", "created_at", "expires_at",
            "response_status",
        )}
        now = self._now()
        if (
            not isinstance(fields["id"], UUID)
            or fields["tenant_id"] != actor.tenant_id
            or fields["principal_type"] != "user"
            or fields["principal_id"] != actor.user_id
            or fields["operation"] != OPERATION
            or fields["key_hash"] != sha256(key.encode("utf-8")).hexdigest()
            or fields["request_hash"] != hash_request_payload(payload)
            or fields["status"] not in ("processing", "completed")
            or _time(fields["created_at"]) > now
            or _time(fields["expires_at"]) <= now
        ):
            raise _error()
        return fields

    async def create(self, *, actor, request, idempotency_key, trace_id=None):
        sync = self.service.sync
        if sync.info.get(GUARD_KEY) is not None:
            raise ManualModuleAccessOperationError("Nested manual access workflow is unavailable.")
        token = object()
        frame = {"commit_attempted": False, "allow_commit": False}
        transaction = self.session.get_transaction()
        installed = False

        def guard_commit(_session):
            if not frame["allow_commit"]:
                frame["commit_attempted"] = True
                raise ManualModuleAccessOperationError(
                    "Only the completed manual access workflow may commit."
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
                raise SubscriptionAdminDenied("An authenticated Platform administrator is required.")
            if (
                type(idempotency_key) is not str
                or not idempotency_key.strip() or len(idempotency_key) > 255
            ):
                raise ManualModuleAccessValidationError("A valid idempotency key is required.")
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
            ):
                raise ManualModuleAccessValidationError("The trace identifier is invalid.")
            payload = manual_access_payload(request)

            with self.session.no_autoflush:
                await self.service.repository.require_runtime()
                self.service._check(transaction, frame)
                await self.service._authorize(actor, transaction, frame)

                # Standard current-session principal namespace. The managed
                # organization is part of the canonical request hash.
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
                    raise _error()
                saved = self._record(
                    reservation.record, actor=actor, key=idempotency_key, payload=payload,
                )
                await self.service._authorize(actor, transaction, frame)

                if reservation.is_replay:
                    if saved["status"] == "processing" and reservation.response_status is None:
                        raise ManualModuleAccessInProgress("Manual access creation is processing.")
                    if (
                        saved["status"] != "completed"
                        or type(reservation.response_status) is not int
                        or reservation.response_status != 201
                        or saved["response_status"] != 201
                    ):
                        raise _error()
                    result = self._decode(
                        reservation.response_payload, actor=actor, request=request,
                    )
                else:
                    if saved["status"] != "processing" or saved["response_status"] is not None:
                        raise _error()
                    result = await self.service.create(
                        actor=actor, request=request, trace_id=trace_id,
                    )
                    self.service._check(transaction, frame)
                    snapshot = self._encode(result)
                    result = self._decode(snapshot, actor=actor, request=request)

                    # Authorization expires ORM instances. Reload the receipt
                    # through awaited SQL before completing it.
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
                        raise _error()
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
                    ):
                        raise _error()

                await self.service._authorize(actor, transaction, frame)
                self.service._check(transaction, frame)
                frame["allow_commit"] = True
                await self.session.commit()
                if self.session.in_transaction():
                    raise _error()
                return result
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ManualModuleAccessOperationError("Manual access workflow rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                ManualModuleAccessError, SubscriptionAdminDenied, ApiIdempotencyKeyReusedError,
            )):
                raise
            raise ManualModuleAccessOperationError("Manual access workflow failed.") from None
        finally:
            try:
                if installed:
                    event.remove(sync, "before_commit", guard_commit)
            finally:
                if sync.info.get(GUARD_KEY) is token:
                    sync.info.pop(GUARD_KEY)


def build_platform_manual_module_access_workflow(
    session, *, idempotency_encryption_key, now_provider=None,
    grace_period_seconds=0,
):
    return PlatformManualModuleAccessWorkflow(
        session=session,
        manual_service=build_platform_manual_module_access_service(
            session, now_provider=now_provider,
            grace_period_seconds=grace_period_seconds,
        ),
        idempotency_service=build_api_idempotency_service(
            session, encryption_key=idempotency_encryption_key,
        ),
        now_provider=now_provider,
    )

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
