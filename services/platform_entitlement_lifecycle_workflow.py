"""Atomic Platform entitlement lifecycle with optional encrypted replay."""
# CON_B017_LIFECYCLE_WORKFLOW_V1
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import event

from database.repositories.platform_module_payments import instant
from services.api_identity import ApiActorContext
from services.api_idempotency import (
    ApiIdempotencyKeyReusedError, ApiIdempotencyReservation,
    build_api_idempotency_service, hash_request_payload,
)
from services.platform_entitlement_lifecycle import (
    EntitlementLifecycleError, EntitlementLifecycleResult,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
    EntitlementLifecycleValidationError, entitlement_state, request_values,
)
from services.platform_entitlement_period import (
    PlatformEntitlementPeriodService, period_request_values,
)
from services.platform_module_entitlements import PlatformModuleEntitlementState
from services.platform_subscription_admin import (
    SubscriptionAdminDenied, build_platform_subscription_admin_policy,
)

OPERATION = "platform.module_entitlement.lifecycle.update"
GUARD_KEY = "_platform_entitlement_lifecycle_workflow_guard_v1"
METHODS = {
    "SUSPEND": "suspend",
    "RESUME": "resume",
    "REVOKE": "revoke",
    "PERIOD": "change_period",
}


class EntitlementLifecycleInProgress(EntitlementLifecycleConflict):
    status_code = 409
    code = "idempotency_in_progress"


class EntitlementLifecycleWorkflowUnavailable(EntitlementLifecycleOperationError):
    status_code = 503
    code = "service_unavailable"


def invalid():
    return EntitlementLifecycleOperationError("Lifecycle workflow state is invalid.")


def identifier(value):
    if type(value) is not str:
        raise invalid()
    parsed = UUID(value)
    if str(parsed) != value:
        raise invalid()
    return parsed


def stored_time(value):
    if type(value) is not str:
        raise invalid()
    parsed = instant(datetime.fromisoformat(value))
    if parsed.isoformat() != value:
        raise invalid()
    return parsed


def lifecycle_payload(action, request):
    if type(action) is not str or action not in METHODS:
        raise EntitlementLifecycleValidationError("Lifecycle action is invalid.")
    if action == "PERIOD":
        end, reason = period_request_values(request)
    else:
        reason = request_values(request, operation=action)
    payload = {
        "module_code": "CONSTRUCTION",
        "action": action,
        "tenant_id": str(request.tenant_id),
        "entitlement_id": str(request.entitlement_id),
        "expected_row_version": request.expected_row_version,
        "reason": reason,
    }
    if action == "PERIOD":
        payload["valid_until"] = None if end is None else end.isoformat()
    return payload


def encode_result(result, command):
    if (
        type(result) is not EntitlementLifecycleResult
        or type(result.entitlement) is not PlatformModuleEntitlementState
        or type(result.changed) is not bool
        or result.changed and not isinstance(result.audit_event_id, UUID)
        or not result.changed and result.audit_event_id is not None
    ):
        raise invalid()
    fields = {}
    for name, value in asdict(result.entitlement).items():
        if isinstance(value, UUID):
            fields[name] = str(value)
        elif isinstance(value, datetime):
            fields[name] = instant(value).isoformat()
        elif value is None or type(value) in (str, int, bool):
            fields[name] = value
        else:
            raise invalid()
    return {
        "schema_version": 1,
        "command": dict(command),
        "result": {
            "entitlement": fields,
            "audit_event_id": (
                str(result.audit_event_id) if result.audit_event_id is not None else None
            ),
            "changed": result.changed,
        },
    }


class PlatformEntitlementLifecycleWorkflow:
    def __init__(self, *, session, period_service, idempotency_service=None):
        if (
            not isinstance(period_service, PlatformEntitlementPeriodService)
            or period_service.session is not session
            or not callable(getattr(period_service.repository, "lock_lifecycle_audit", None))
            or any(not callable(getattr(session, name, None)) for name in (
                "commit", "rollback",
            ))
        ):
            raise ValueError("An explicit shared-session lifecycle service is required.")
        if idempotency_service is not None:
            records = getattr(idempotency_service, "repository", None)
            codec = getattr(idempotency_service, "response_codec", None)
            if (
                getattr(records, "session", None) is not session
                or any(not callable(getattr(records, name, None)) for name in (
                    "reserve_record", "get_active_record_for_update",
                ))
                or any(not callable(getattr(idempotency_service, name, None)) for name in (
                    "reserve", "complete",
                ))
                or any(not callable(getattr(codec, name, None)) for name in (
                    "encrypt", "decrypt",
                ))
            ):
                raise ValueError("Shared-session encrypted lifecycle receipts are required.")
        self.session, self.service = session, period_service
        self.sync = period_service.sync
        self.idempotency = idempotency_service

    def _now(self):
        return instant(self.service.clock())

    def _check(self, transaction, frame):
        self.service._check(transaction, frame)
        if (
            self.service.session is not self.session
            or self.service.authorization.repository is not self.service.repository
            or any(getattr(port, "session", None) is not self.session for port in (
                self.service.repository, self.service.events,
            ))
            or self.idempotency is not None
            and self.idempotency.repository.session is not self.session
        ):
            raise invalid()

    async def _module(self):
        registration = await self.service.repository.lock_registration()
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
            raise invalid()
        return registration["module_id"]

    def _decode(self, payload, *, command, module_id):
        try:
            if (
                type(payload) is not dict
                or set(payload) != {"schema_version", "command", "result"}
                or type(payload["schema_version"]) is not int
                or payload["schema_version"] != 1
                or type(payload["command"]) is not dict
                or hash_request_payload(payload["command"]) != hash_request_payload(command)
                or type(payload["result"]) is not dict
                or set(payload["result"]) != {"entitlement", "audit_event_id", "changed"}
            ):
                raise invalid()
            saved = payload["result"]
            raw = saved["entitlement"]
            if (
                type(raw) is not dict
                or set(raw) != set(PlatformModuleEntitlementState.__dataclass_fields__)
                or type(saved["changed"]) is not bool
            ):
                raise invalid()
            fields = dict(raw)
            for name in ("id", "tenant_id", "module_id", "created_by_user_id"):
                fields[name] = identifier(raw[name])
            fields["plan_id"] = (
                None if raw["plan_id"] is None else identifier(raw["plan_id"])
            )
            for name in ("valid_from", "valid_until", "created_at", "updated_at"):
                fields[name] = (
                    None if name == "valid_until" and raw[name] is None
                    else stored_time(raw[name])
                )
            state = entitlement_state(
                fields, tenant_id=identifier(command["tenant_id"]),
                module_id=module_id, now=self._now(),
            )
            changed = saved["changed"]
            audit_id = (
                None if saved["audit_event_id"] is None
                else identifier(saved["audit_event_id"])
            )
            if (
                state.id != identifier(command["entitlement_id"])
                or changed != (audit_id is not None)
                or state.row_version != command["expected_row_version"] + int(changed)
                or state.status == "FREE" and state.source_type != "FREE"
                or state.status == "ACTIVE" and state.source_type == "FREE"
            ):
                raise invalid()
            action = command["action"]
            if action == "SUSPEND" and state.status != "SUSPENDED":
                raise invalid()
            if action == "REVOKE" and state.status != "CANCELLED":
                raise invalid()
            if action == "RESUME" and state.status not in ("FREE", "ACTIVE", "GRACE_PERIOD"):
                raise invalid()
            if action == "PERIOD":
                end = (
                    None if command["valid_until"] is None
                    else stored_time(command["valid_until"])
                )
                if state.status == "CANCELLED" or state.valid_until != end:
                    raise invalid()
            result = EntitlementLifecycleResult(state, audit_id, changed)
            if hash_request_payload(encode_result(result, command)) != hash_request_payload(payload):
                raise invalid()
            return result
        except EntitlementLifecycleOperationError:
            raise
        except Exception:
            raise invalid() from None

    def _record(self, record, *, actor, key, command):
        fields = {name: getattr(record, name, None) for name in (
            "id", "tenant_id", "principal_type", "principal_id", "operation",
            "key_hash", "request_hash", "status", "created_at", "expires_at",
            "response_status",
        )}
        if (
            not isinstance(fields["id"], UUID)
            or fields["tenant_id"] != actor.tenant_id
            or fields["principal_type"] != "user"
            or fields["principal_id"] != actor.user_id
            or fields["operation"] != OPERATION
            or fields["key_hash"] != sha256(key.encode("utf-8")).hexdigest()
            or fields["request_hash"] != hash_request_payload(command)
            or fields["status"] not in ("processing", "completed")
            or instant(fields["created_at"]) > self._now()
            or instant(fields["expires_at"]) <= self._now()
        ):
            raise invalid()
        return fields

    async def _fresh_proof(self, *, result, command, actor, module_id, trace_id):
        state = result.entitlement
        current = await self.service.repository.get_for_update(
            tenant_id=state.tenant_id, entitlement_id=state.id, module_id=module_id,
        )
        if current is None or dict(current) != asdict(state):
            raise invalid()
        action = command["action"]
        if action == "RESUME" and self.service._resume_target(state) != state.status:
            raise EntitlementLifecycleConflict("Entitlement time boundary changed.")
        if action == "PERIOD" and result.changed:
            if self.service._period_status(state, state.valid_until) != state.status:
                raise EntitlementLifecycleConflict("Entitlement time boundary changed.")
        if not result.changed:
            return

        audit = await self.service.repository.lock_lifecycle_audit(
            tenant_id=state.tenant_id, user_id=actor.user_id,
            entitlement_id=state.id, audit_id=result.audit_event_id,
        )
        if (
            not isinstance(audit, Mapping)
            or set(audit) != {
                "id", "tenant_id", "user_id", "event_type", "entity_type",
                "entity_id", "payload", "platform", "trace_id",
            }
            or audit["id"] != result.audit_event_id
            or audit["tenant_id"] != state.tenant_id
            or audit["user_id"] != actor.user_id
            or audit["entity_type"] != "module_entitlement"
            or audit["entity_id"] != state.id
            or audit["platform"] != "api"
            or type(audit["trace_id"]) is not str or not audit["trace_id"]
            or trace_id is not None and audit["trace_id"] != trace_id
            or type(audit["payload"]) is not dict
        ):
            raise invalid()
        saved = audit["payload"]
        previous_status = saved.get("previous_status")
        allowed = {
            "SUSPEND": ("FREE", "ACTIVE", "GRACE_PERIOD"),
            "RESUME": ("SUSPENDED",),
            "REVOKE": ("FREE", "ACTIVE", "GRACE_PERIOD", "SUSPENDED", "EXPIRED"),
            "PERIOD": ("FREE", "ACTIVE", "GRACE_PERIOD", "SUSPENDED", "EXPIRED"),
        }[action]
        if type(previous_status) is not str or previous_status not in allowed:
            raise invalid()
        expected = {
            "action": action,
            "reason": command["reason"],
            "module_code": "CONSTRUCTION",
            "module_id": str(module_id),
            "previous_status": previous_status,
            "status": state.status,
            "previous_row_version": command["expected_row_version"],
            "row_version": state.row_version,
            "source_type": state.source_type,
            "plan_id": str(state.plan_id) if state.plan_id is not None else None,
            "valid_from": state.valid_from.isoformat(),
            "valid_until": (
                state.valid_until.isoformat() if state.valid_until is not None else None
            ),
            "quota_override": state.quota_override,
            "post_expiry_policy": state.post_expiry_policy,
        }
        event_type = {
            "SUSPEND": "platform_module_access_suspended",
            "RESUME": "platform_module_access_resumed",
            "REVOKE": "platform_module_access_revoked",
        }.get(action)
        if action in ("RESUME", "PERIOD"):
            expected["grace_period_seconds"] = self.service.grace_period_seconds
        if action == "PERIOD":
            if "previous_valid_until" not in saved:
                raise invalid()
            previous_end = (
                None if saved["previous_valid_until"] is None
                else stored_time(saved["previous_valid_until"])
            )
            if (
                previous_end == state.valid_until
                or previous_end is not None and previous_end <= state.valid_from
            ):
                raise invalid()
            period_action = (
                "EXTEND" if state.valid_until is None or (
                    previous_end is not None and state.valid_until > previous_end
                ) else "SHORTEN"
            )
            expected["action"] = period_action
            expected["previous_valid_until"] = (
                previous_end.isoformat() if previous_end is not None else None
            )
            event_type = (
                "platform_module_access_extended" if period_action == "EXTEND"
                else "platform_module_access_shortened"
            )
        if (
            audit["event_type"] != event_type
            or hash_request_payload(saved) != hash_request_payload(expected)
        ):
            raise invalid()

    async def execute(
        self, *, actor, action, request, idempotency_key=None, trace_id=None,
    ):
        if self.sync.info.get(GUARD_KEY) is not None:
            raise EntitlementLifecycleOperationError("Nested lifecycle workflow unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False, "allow_commit": False, "commit_events": 0}
        token = object()
        installed = False

        def guard_commit(_session):
            if not frame["allow_commit"] or frame["commit_events"] != 0:
                frame["commit_attempted"] = True
                raise EntitlementLifecycleOperationError(
                    "Only the completed lifecycle workflow may commit."
                )
            frame["commit_events"] += 1

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", guard_commit)
            installed = True
            self._check(transaction, frame)
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("An active Platform administrator is required.")
            keyed = idempotency_key is not None
            if keyed and (
                type(idempotency_key) is not str
                or not idempotency_key.strip() or len(idempotency_key) > 255
            ):
                raise EntitlementLifecycleValidationError("Idempotency key is invalid.")
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
            ):
                raise EntitlementLifecycleValidationError("Trace identifier is invalid.")
            command = lifecycle_payload(action, request)

            with self.session.no_autoflush:
                await self.service.repository.require_runtime()
                self._check(transaction, frame)
                await self.service._authorize(actor, transaction, frame)
                if keyed and self.idempotency is None:
                    raise EntitlementLifecycleWorkflowUnavailable(
                        "Encrypted lifecycle replay is unavailable."
                    )
                module_id = await self._module()
                self._check(transaction, frame)
                reservation = None
                saved = None
                replay = False

                if keyed:
                    reservation = await self.idempotency.reserve(
                        tenant_id=actor.tenant_id,
                        principal_type="user", principal_id=actor.user_id,
                        operation=OPERATION, idempotency_key=idempotency_key,
                        payload=command, now=self._now(),
                    )
                    self._check(transaction, frame)
                    if (
                        type(reservation) is not ApiIdempotencyReservation
                        or type(reservation.is_replay) is not bool
                    ):
                        raise invalid()
                    saved = self._record(
                        reservation.record, actor=actor,
                        key=idempotency_key, command=command,
                    )
                    await self.service._authorize(actor, transaction, frame)
                    replay = reservation.is_replay

                if replay:
                    if saved["status"] == "processing" and reservation.response_status is None:
                        raise EntitlementLifecycleInProgress("Lifecycle request is processing.")
                    if (
                        saved["status"] != "completed"
                        or type(saved["response_status"]) is not int
                        or saved["response_status"] != 200
                        or type(reservation.response_status) is not int
                        or reservation.response_status != 200
                    ):
                        raise invalid()
                    result = self._decode(
                        reservation.response_payload, command=command, module_id=module_id,
                    )
                else:
                    if keyed and (
                        saved["status"] != "processing" or saved["response_status"] is not None
                    ):
                        raise invalid()
                    result = await getattr(self.service, METHODS[action])(
                        actor=actor, request=request, trace_id=trace_id,
                    )
                    self._check(transaction, frame)
                    snapshot = encode_result(result, command)
                    result = self._decode(snapshot, command=command, module_id=module_id)
                    await self._fresh_proof(
                        result=result, command=command, actor=actor,
                        module_id=module_id, trace_id=trace_id,
                    )
                    self._check(transaction, frame)

                    if keyed:
                        # Fresh authority expires ORM receipt instances.
                        await self.service._authorize(actor, transaction, frame)
                        fresh = await self.idempotency.repository.get_active_record_for_update(
                            tenant_id=actor.tenant_id,
                            principal_type="user", principal_id=actor.user_id,
                            operation=OPERATION, key_hash=saved["key_hash"], now=self._now(),
                        )
                        self._check(transaction, frame)
                        checked = self._record(
                            fresh, actor=actor, key=idempotency_key, command=command,
                        )
                        if checked["id"] != saved["id"] or checked["status"] != "processing":
                            raise invalid()
                        completed = await self.idempotency.complete(
                            reservation=replace(reservation, record=fresh),
                            response_status=200, response_payload=snapshot, now=self._now(),
                        )
                        self._check(transaction, frame)
                        finished = self._record(
                            completed, actor=actor, key=idempotency_key, command=command,
                        )
                        if (
                            finished["id"] != saved["id"]
                            or finished["status"] != "completed"
                            or type(finished["response_status"]) is not int
                            or finished["response_status"] != 200
                            or hash_request_payload(self.idempotency.response_codec.decrypt(
                                completed.response_ciphertext
                            )) != hash_request_payload(snapshot)
                        ):
                            raise invalid()

                await self.service._authorize(actor, transaction, frame)
                self._check(transaction, frame)
                frame["allow_commit"] = True
                await self.session.commit()
                if (
                    self.session.in_transaction()
                    or frame["commit_events"] != 1 or frame["commit_attempted"]
                ):
                    raise invalid()
                return result
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise EntitlementLifecycleOperationError("Lifecycle workflow rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                EntitlementLifecycleError, SubscriptionAdminDenied,
                ApiIdempotencyKeyReusedError,
            )):
                raise
            raise EntitlementLifecycleOperationError("Lifecycle workflow failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", guard_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_entitlement_lifecycle_workflow(
    session, *, idempotency_encryption_key=None,
    now_provider=None, grace_period_seconds=0,
):
    from database.repositories.event import EventRepository
    from database.repositories.platform_entitlement_lifecycle_workflow import (
        PlatformEntitlementWorkflowRepository,
    )
    service = PlatformEntitlementPeriodService(
        session=session,
        repository=PlatformEntitlementWorkflowRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
        events=EventRepository(session), now_provider=now_provider,
        grace_period_seconds=grace_period_seconds,
    )
    return PlatformEntitlementLifecycleWorkflow(
        session=session, period_service=service,
        idempotency_service=(
            None if idempotency_encryption_key is None
            else build_api_idempotency_service(
                session, encryption_key=idempotency_encryption_key,
            )
        ),
    )
