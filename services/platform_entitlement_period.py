"""Authorized extension/shortening of one existing entitlement.

Quota, usage, payment facts and the original start are preserved.
This service does not create a new paid tariff period or commit.
"""
# CON_B017_ENTITLEMENT_PERIOD_V1
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from uuid import UUID

from sqlalchemy import event

from database.repositories.platform_module_payments import instant
from services.api_identity import ApiActorContext
from services.platform_entitlement_expiry import assess_entitlement_expiry
from services.platform_entitlement_lifecycle import (
    GUARD_KEY,
    EntitlementLifecycleError, EntitlementLifecycleResult,
    EntitlementLifecycleValidationError, EntitlementLifecycleUnavailable,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
    PlatformEntitlementLifecycleService, entitlement_state,
)
from services.platform_module_entitlements import MAX_VERSION
from services.platform_subscription_admin import (
    SubscriptionAdminDenied, build_platform_subscription_admin_policy,
)


@dataclass(frozen=True)
class EntitlementPeriodRequest:
    tenant_id: UUID
    entitlement_id: UUID
    expected_row_version: int
    valid_until: datetime | None
    reason: str = field(repr=False)


def period_request_values(request):
    if (
        type(request) is not EntitlementPeriodRequest
        or any(not isinstance(value, UUID) for value in (
            request.tenant_id, request.entitlement_id,
        ))
        or type(request.expected_row_version) is not int
        or not 1 <= request.expected_row_version <= MAX_VERSION
        or type(request.reason) is not str
        or not request.reason.strip() or len(request.reason) > 4000
    ):
        raise EntitlementLifecycleValidationError("Period parameters are invalid.")
    try:
        end = None if request.valid_until is None else instant(request.valid_until)
    except ValueError:
        raise EntitlementLifecycleValidationError(
            "An explicit timezone-aware end date or null is required."
        ) from None
    return end, request.reason.strip()


class PlatformEntitlementPeriodService(PlatformEntitlementLifecycleService):
    def __init__(self, **values):
        if not callable(getattr(values.get("repository"), "change_period", None)):
            raise ValueError("Explicit period storage is required.")
        super().__init__(**values)

    def _period_status(self, entitlement, end):
        expiry = assess_entitlement_expiry(
            valid_from=entitlement.valid_from,
            valid_until=end,
            as_of=instant(self.clock()),
            post_expiry_policy=entitlement.post_expiry_policy,
            grace_period_seconds=self.grace_period_seconds,
        )
        if entitlement.status == "SUSPENDED":
            return "SUSPENDED"
        if expiry.post_expiry_applies:
            return "EXPIRED"
        if expiry.within_grace:
            return "GRACE_PERIOD"
        return "FREE" if entitlement.source_type == "FREE" else "ACTIVE"

    async def change_period(self, *, actor, request, trace_id=None):
        if self.sync.info.get(GUARD_KEY) is not None:
            raise EntitlementLifecycleOperationError("Nested lifecycle operation unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise EntitlementLifecycleOperationError(
                "Only the outer lifecycle workflow may commit."
            )

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            self._check(transaction, frame)
            end, reason = period_request_values(request)
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("An active Platform administrator is required.")
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip()
                or len(trace_id) > 255
            ):
                raise EntitlementLifecycleValidationError("Trace identifier is invalid.")

            with self.session.no_autoflush:
                await self.repository.require_runtime()
                self._check(transaction, frame)
                await self._authorize(actor, transaction, frame)
                target = await self.repository.lock_target(tenant_id=request.tenant_id)
                self._check(transaction, frame)
                if target is None:
                    raise EntitlementLifecycleUnavailable("The entitlement is unavailable.")
                if (
                    not isinstance(target, Mapping)
                    or set(target) != {"id", "status"}
                    or target["id"] != request.tenant_id
                    or target["status"] not in ("active", "paused", "suspended")
                ):
                    raise EntitlementLifecycleOperationError("Organization context differs.")

                registration = await self.repository.lock_registration()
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
                    raise EntitlementLifecycleOperationError("Module registration differs.")
                module_id = registration["module_id"]
                selectors = {
                    "tenant_id": request.tenant_id,
                    "entitlement_id": request.entitlement_id,
                    "module_id": module_id,
                }
                row = await self.repository.get_for_update(**selectors)
                self._check(transaction, frame)
                if row is None:
                    raise EntitlementLifecycleUnavailable("The entitlement is unavailable.")
                before = entitlement_state(
                    row, tenant_id=request.tenant_id, module_id=module_id,
                    now=instant(self.clock()),
                )
                await self._authorize(actor, transaction, frame)
                if before.row_version != request.expected_row_version:
                    raise EntitlementLifecycleConflict("Entitlement version changed.")
                if before.status == "CANCELLED":
                    raise EntitlementLifecycleConflict("A revoked entitlement is immutable.")
                if end is not None and end <= before.valid_from:
                    raise EntitlementLifecycleValidationError(
                        "The end must follow the existing start."
                    )
                if end == before.valid_until:
                    current = await self.repository.get_for_update(**selectors)
                    self._check(transaction, frame)
                    if current is None or dict(current) != asdict(before):
                        raise EntitlementLifecycleConflict("Entitlement changed.")
                    return EntitlementLifecycleResult(before, None, False)
                if before.row_version == MAX_VERSION:
                    raise EntitlementLifecycleConflict("Entitlement version is exhausted.")

                action = (
                    "EXTEND" if end is None or (
                        before.valid_until is not None and end > before.valid_until
                    ) else "SHORTEN"
                )
                status = self._period_status(before, end)
                await self._require_non_free_window(
                    actor=actor, before=before, target_status=status,
                    valid_until=end, transaction=transaction, frame=frame,
                )
                if self._period_status(before, end) != status:
                    raise EntitlementLifecycleConflict(
                        "Entitlement time boundary changed."
                    )
                now = instant(self.clock())
                changed = await self.repository.change_period(
                    before=asdict(before), valid_until=end, status=status, as_of=now,
                )
                self._check(transaction, frame)
                if changed is None:
                    raise EntitlementLifecycleConflict("Entitlement changed.")
                after = entitlement_state(
                    changed, tenant_id=request.tenant_id, module_id=module_id,
                    now=instant(self.clock()),
                )
                expected = {
                    **asdict(before),
                    "valid_until": end,
                    "status": status,
                    "row_version": before.row_version + 1,
                    "updated_at": after.updated_at,
                }
                if asdict(after) != expected or after.updated_at < before.updated_at:
                    raise EntitlementLifecycleOperationError("Period update changed other fields.")
                await self._authorize(actor, transaction, frame)

                event_type = (
                    "platform_module_access_extended" if action == "EXTEND"
                    else "platform_module_access_shortened"
                )
                payload = {
                    "action": action,
                    "reason": reason,
                    "module_code": "CONSTRUCTION",
                    "module_id": str(module_id),
                    "previous_status": before.status,
                    "status": after.status,
                    "previous_row_version": before.row_version,
                    "row_version": after.row_version,
                    "source_type": after.source_type,
                    "plan_id": str(after.plan_id) if after.plan_id is not None else None,
                    "valid_from": after.valid_from.isoformat(),
                    "previous_valid_until": (
                        before.valid_until.isoformat()
                        if before.valid_until is not None else None
                    ),
                    "valid_until": end.isoformat() if end is not None else None,
                    "quota_override": after.quota_override,
                    "post_expiry_policy": after.post_expiry_policy,
                    "grace_period_seconds": self.grace_period_seconds,
                }
                audit = await self.events.create_event(
                    event_type=event_type, tenant_id=after.tenant_id,
                    user_id=actor.user_id, entity_type="module_entitlement",
                    entity_id=after.id, payload=payload, platform="api",
                    trace_id=trace_id,
                )
                self._check(transaction, frame)
                if (
                    not isinstance(getattr(audit, "id", None), UUID)
                    or audit.tenant_id != after.tenant_id
                    or audit.user_id != actor.user_id
                    or audit.event_type != event_type
                    or audit.entity_type != "module_entitlement"
                    or audit.entity_id != after.id
                    or audit.payload != payload or audit.platform != "api"
                    or type(audit.trace_id) is not str or not audit.trace_id
                    or trace_id is not None and audit.trace_id != trace_id
                ):
                    raise EntitlementLifecycleOperationError("Mandatory period audit differs.")
                audit_id = audit.id
                await self._authorize(actor, transaction, frame)
                current = await self.repository.get_for_update(**selectors)
                self._check(transaction, frame)
                if current is None or dict(current) != asdict(after):
                    raise EntitlementLifecycleConflict("Entitlement changed before completion.")
                if self._period_status(after, end) != status:
                    raise EntitlementLifecycleConflict("Entitlement time boundary changed.")
                return EntitlementLifecycleResult(after, audit_id, True)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise EntitlementLifecycleOperationError("Period rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                EntitlementLifecycleError, SubscriptionAdminDenied,
            )):
                raise
            raise EntitlementLifecycleOperationError("Entitlement period change failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_entitlement_period_service(
    session, *, now_provider=None, grace_period_seconds=0,
):
    from database.repositories.event import EventRepository
    from database.repositories.platform_entitlement_period import (
        PlatformEntitlementPeriodRepository,
    )
    return PlatformEntitlementPeriodService(
        session=session,
        repository=PlatformEntitlementPeriodRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
        events=EventRepository(session),
        now_provider=now_provider,
        grace_period_seconds=grace_period_seconds,
    )

# CON_B017_WINDOW_INTEGRATION_20261118_V1
