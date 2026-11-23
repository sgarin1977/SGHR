"""Platform-superadmin suspension; caller owns receipt and final commit."""
# CON_B017_ENTITLEMENT_SUSPEND_V1
# CON_B017_ENTITLEMENT_RESUME_V1
# CON_B017_ENTITLEMENT_REVOKE_V1
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import event

from database.repositories.platform_module_payments import instant
from database.repositories.platform_manual_module_access import EntitlementWindowConflict
from services.api_identity import ApiActorContext
from services.platform_entitlement_expiry import assess_entitlement_expiry
from services.platform_manual_module_access import (
    ManualModuleAccessError, PlatformManualModuleAccessService,
)
from services.platform_module_entitlements import (
    EXPIRY_POLICIES, MAX_VERSION, SOURCES, STATUSES,
    PlatformModuleEntitlementState,
)
from services.platform_subscription_admin import (
    SubscriptionAdminDenied, build_platform_subscription_admin_policy,
)

GUARD_KEY = "_platform_entitlement_lifecycle_guard_v1"


class EntitlementLifecycleError(ManualModuleAccessError):
    pass


class EntitlementLifecycleValidationError(EntitlementLifecycleError):
    pass


class EntitlementLifecycleUnavailable(EntitlementLifecycleError):
    pass


class EntitlementLifecycleConflict(EntitlementLifecycleError):
    pass


class EntitlementLifecycleOperationError(EntitlementLifecycleError):
    pass


@dataclass(frozen=True)
class EntitlementSuspendRequest:
    tenant_id: UUID
    entitlement_id: UUID
    expected_row_version: int
    reason: str = field(repr=False)


@dataclass(frozen=True)
class EntitlementResumeRequest:
    tenant_id: UUID
    entitlement_id: UUID
    expected_row_version: int
    reason: str = field(repr=False)


@dataclass(frozen=True)
class EntitlementRevokeRequest:
    tenant_id: UUID
    entitlement_id: UUID
    expected_row_version: int
    reason: str = field(repr=False)


@dataclass(frozen=True)
class EntitlementLifecycleResult:
    entitlement: PlatformModuleEntitlementState
    audit_event_id: UUID | None
    changed: bool


def request_values(request, *, operation="SUSPEND"):
    expected_type = {
        "SUSPEND": EntitlementSuspendRequest,
        "RESUME": EntitlementResumeRequest,
        "REVOKE": EntitlementRevokeRequest,
    }.get(operation) if type(operation) is str else None
    if (
        expected_type is None or type(request) is not expected_type
        or any(not isinstance(value, UUID) for value in (
            request.tenant_id, request.entitlement_id,
        ))
        or type(request.expected_row_version) is not int
        or not 1 <= request.expected_row_version <= MAX_VERSION
        or type(request.reason) is not str
        or not request.reason.strip() or len(request.reason) > 4000
    ):
        raise EntitlementLifecycleValidationError("Lifecycle parameters are invalid.")
    return request.reason.strip()


def entitlement_state(row, *, tenant_id, module_id, now):
    fields = PlatformModuleEntitlementState.__dataclass_fields__
    if not isinstance(row, Mapping) or set(row) != set(fields):
        raise EntitlementLifecycleOperationError("Entitlement record shape differs.")
    selected = dict(row)
    if (
        any(not isinstance(selected[name], UUID) for name in (
            "id", "tenant_id", "module_id", "created_by_user_id",
        ))
        or selected["tenant_id"] != tenant_id
        or selected["module_id"] != module_id
        or selected["module_code"] != "CONSTRUCTION"
        or selected["plan_id"] is not None
        and not isinstance(selected["plan_id"], UUID)
        or type(selected["status"]) is not str
        or selected["status"] not in STATUSES
        or type(selected["source_type"]) is not str
        or selected["source_type"] not in SOURCES
        or type(selected["post_expiry_policy"]) is not str
        or selected["post_expiry_policy"] not in EXPIRY_POLICIES
        or type(selected["row_version"]) is not int
        or not 1 <= selected["row_version"] <= MAX_VERSION
        or selected["quota_override"] is not None and (
            type(selected["quota_override"]) is not int
            or not 0 <= selected["quota_override"] <= MAX_VERSION
        )
        or selected["source_type"] == "FREE"
        and selected["quota_override"] != 10
    ):
        raise EntitlementLifecycleOperationError("Entitlement context differs.")
    for name in ("reason", "notes"):
        value = selected[name]
        if value is not None and (
            type(value) is not str or len(value) > 4000
            or name == "reason" and not value.strip()
        ):
            raise EntitlementLifecycleOperationError("Entitlement text is invalid.")
    for name in ("valid_from", "valid_until", "created_at", "updated_at"):
        if name == "valid_until" and selected[name] is None:
            continue
        selected[name] = instant(selected[name])
    if (
        not selected["created_at"] <= selected["updated_at"] <= now
        or selected["valid_until"] is not None
        and selected["valid_until"] <= selected["valid_from"]
    ):
        raise EntitlementLifecycleOperationError("Entitlement dates differ.")
    return PlatformModuleEntitlementState(**selected)


class PlatformEntitlementLifecycleService:
    def __init__(
        self, *, session, repository, admin_policy, events, now_provider=None,
        grace_period_seconds=0,
    ):
        if any(not callable(getattr(repository, name, None)) for name in (
            "get_for_update", "suspend", "resume", "revoke",
            "assert_non_free_window_available",
        )):
            raise ValueError("Explicit lifecycle storage is required.")
        if type(grace_period_seconds) is not int or grace_period_seconds < 0:
            raise ValueError("A nonnegative integer server grace duration is required.")
        try:
            timedelta(seconds=grace_period_seconds)
        except OverflowError:
            raise ValueError("Server grace duration is not representable.") from None
        # Reuse the existing fresh Platform-superadmin authorization.
        self.authorization = PlatformManualModuleAccessService(
            session=session, repository=repository,
            admin_policy=admin_policy, events=events,
            now_provider=now_provider,
            grace_period_seconds=grace_period_seconds,
        )
        self.session = session
        self.sync = self.authorization.sync
        self.repository, self.events = repository, events
        self.clock = self.authorization.clock
        self.grace_period_seconds = grace_period_seconds
        self._configured_grace_period_seconds = grace_period_seconds

    def _check(self, transaction, frame):
        self.authorization._check(transaction, frame)
        if (
            type(self.grace_period_seconds) is not int
            or self.grace_period_seconds != self._configured_grace_period_seconds
        ):
            raise EntitlementLifecycleOperationError("Server grace configuration changed.")

    async def _authorize(self, actor, transaction, frame):
        await self.authorization._authorize(actor, transaction, frame)

    async def _require_non_free_window(
        self, *, actor, before, target_status, valid_until,
        transaction, frame,
    ):
        """Check a capacity-enabling mutation in the existing outer transaction."""
        self._check(transaction, frame)
        if before.source_type == "FREE" or target_status not in (
            "ACTIVE", "GRACE_PERIOD",
        ):
            return
        try:
            available = await self.repository.assert_non_free_window_available(
                tenant_id=before.tenant_id, module_id=before.module_id,
                valid_from=before.valid_from, valid_until=valid_until,
                as_of=instant(self.clock()),
                grace_period_seconds=self.grace_period_seconds,
                exclude_id=before.id,
            )
        except EntitlementWindowConflict:
            raise EntitlementLifecycleConflict(
                "Another non-FREE entitlement overlaps this period."
            ) from None
        self._check(transaction, frame)
        if available is not True:
            raise EntitlementLifecycleOperationError(
                "Non-FREE window was not verified."
            )
        await self._authorize(actor, transaction, frame)

    def _resume_target(self, entitlement):
        expiry = assess_entitlement_expiry(
            valid_from=entitlement.valid_from,
            valid_until=entitlement.valid_until,
            as_of=instant(self.clock()),
            post_expiry_policy=entitlement.post_expiry_policy,
            grace_period_seconds=self.grace_period_seconds,
        )
        if expiry.post_expiry_applies:
            raise EntitlementLifecycleConflict(
                "The entitlement period and grace window have ended."
            )
        if expiry.within_grace:
            return "GRACE_PERIOD"
        return "FREE" if entitlement.source_type == "FREE" else "ACTIVE"

    async def suspend(self, *, actor, request, trace_id=None):
        return await self._change_status(
            actor=actor, request=request, operation="SUSPEND", trace_id=trace_id,
        )

    async def resume(self, *, actor, request, trace_id=None):
        return await self._change_status(
            actor=actor, request=request, operation="RESUME", trace_id=trace_id,
        )

    async def revoke(self, *, actor, request, trace_id=None):
        return await self._change_status(
            actor=actor, request=request, operation="REVOKE", trace_id=trace_id,
        )

    async def _change_status(self, *, actor, request, operation, trace_id=None):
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
            reason = request_values(request, operation=operation)
            event_type = {
                "SUSPEND": "platform_module_access_suspended",
                "RESUME": "platform_module_access_resumed",
                "REVOKE": "platform_module_access_revoked",
            }[operation]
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
                now = instant(self.clock())
                before = entitlement_state(
                    row, tenant_id=request.tenant_id, module_id=module_id, now=now,
                )
                await self._authorize(actor, transaction, frame)

                # A stale no-op is still a version conflict.
                if before.row_version != request.expected_row_version:
                    raise EntitlementLifecycleConflict("Entitlement version changed.")
                target_status = (
                    self._resume_target(before) if operation == "RESUME"
                    else {"SUSPEND": "SUSPENDED", "REVOKE": "CANCELLED"}[operation]
                )
                if before.status == target_status:
                    current = await self.repository.get_for_update(**selectors)
                    self._check(transaction, frame)
                    if current is None or dict(current) != asdict(before):
                        raise EntitlementLifecycleConflict("Entitlement changed.")
                    if operation == "RESUME" and self._resume_target(before) != target_status:
                        raise EntitlementLifecycleConflict("Entitlement time boundary changed.")
                    return EntitlementLifecycleResult(before, None, False)
                allowed = {
                    "SUSPEND": ("FREE", "ACTIVE", "GRACE_PERIOD"),
                    "RESUME": ("SUSPENDED",),
                    "REVOKE": (
                        "FREE", "ACTIVE", "GRACE_PERIOD", "SUSPENDED", "EXPIRED",
                    ),
                }[operation]
                if before.status not in allowed:
                    raise EntitlementLifecycleConflict("Entitlement transition is unavailable.")
                if before.row_version == MAX_VERSION:
                    raise EntitlementLifecycleConflict("Entitlement version is exhausted.")

                if operation == "RESUME":
                    await self._require_non_free_window(
                        actor=actor, before=before, target_status=target_status,
                        valid_until=before.valid_until,
                        transaction=transaction, frame=frame,
                    )
                    if self._resume_target(before) != target_status:
                        raise EntitlementLifecycleConflict(
                            "Entitlement time boundary changed."
                        )

                if operation == "SUSPEND":
                    changed = await self.repository.suspend(
                        before=asdict(before), as_of=now,
                    )
                elif operation == "RESUME":
                    changed = await self.repository.resume(
                        before=asdict(before), status=target_status, as_of=now,
                    )
                else:
                    changed = await self.repository.revoke(
                        before=asdict(before), as_of=now,
                    )
                self._check(transaction, frame)
                if changed is None:
                    raise EntitlementLifecycleConflict("Entitlement changed.")
                after = entitlement_state(
                    changed, tenant_id=request.tenant_id,
                    module_id=module_id, now=instant(self.clock()),
                )
                expected = {
                    **asdict(before),
                    "status": target_status,
                    "row_version": before.row_version + 1,
                    "updated_at": after.updated_at,
                }
                if (
                    asdict(after) != expected
                    or after.updated_at < before.updated_at
                ):
                    raise EntitlementLifecycleOperationError("Lifecycle changed other fields.")
                await self._authorize(actor, transaction, frame)
                payload = {
                    "action": operation,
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
                    "valid_until": (
                        after.valid_until.isoformat()
                        if after.valid_until is not None else None
                    ),
                    "quota_override": after.quota_override,
                    "post_expiry_policy": after.post_expiry_policy,
                }
                if operation == "RESUME":
                    payload["grace_period_seconds"] = self.grace_period_seconds
                audit = await self.events.create_event(
                    event_type=event_type,
                    tenant_id=after.tenant_id, user_id=actor.user_id,
                    entity_type="module_entitlement", entity_id=after.id,
                    payload=payload, platform="api", trace_id=trace_id,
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
                    raise EntitlementLifecycleOperationError("Mandatory lifecycle audit differs.")
                audit_id = audit.id
                await self._authorize(actor, transaction, frame)
                current = await self.repository.get_for_update(**selectors)
                self._check(transaction, frame)
                if current is None or dict(current) != asdict(after):
                    raise EntitlementLifecycleConflict("Entitlement changed before completion.")
                if operation == "RESUME" and self._resume_target(after) != target_status:
                    raise EntitlementLifecycleConflict("Entitlement time boundary changed.")
                return EntitlementLifecycleResult(after, audit_id, True)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise EntitlementLifecycleOperationError("Lifecycle rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                EntitlementLifecycleError, SubscriptionAdminDenied,
            )):
                raise
            raise EntitlementLifecycleOperationError("Entitlement lifecycle operation failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_entitlement_lifecycle_service(
    session, *, now_provider=None, grace_period_seconds=0,
):
    from database.repositories.event import EventRepository
    from database.repositories.platform_entitlement_lifecycle import (
        PlatformEntitlementLifecycleRepository,
    )
    return PlatformEntitlementLifecycleService(
        session=session,
        repository=PlatformEntitlementLifecycleRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
        events=EventRepository(session),
        now_provider=now_provider,
        grace_period_seconds=grace_period_seconds,
    )

# CON_B017_WINDOW_INTEGRATION_20261118_V1


class EntitlementManagementReader:
    """Read current entitlement versions for a Platform super-admin's selected organization."""

    def __init__(self, *, repository, admin_policy, clock=None):
        if repository.session is not admin_policy.session:
            raise ValueError("Entitlement management requires one Platform session.")
        self.repository = repository
        self.admin_policy = admin_policy
        self.clock = clock or (lambda: datetime.now(UTC))

    async def read(self, *, actor, tenant_id, after_id=None, limit=10):
        if (
            not isinstance(tenant_id, UUID)
            or after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 20
        ):
            raise EntitlementLifecycleValidationError("Entitlement page selectors are invalid.")

        authority = await self.admin_policy.require_actor(actor=actor)
        target = await self.repository.lock_target(tenant_id=tenant_id)
        if target is None:
            raise EntitlementLifecycleUnavailable("Organization is unavailable.")
        if not isinstance(target, Mapping) or target.get("id") != tenant_id:
            raise EntitlementLifecycleOperationError("Organization context differs.")

        registration = await self.repository.lock_registration()
        if (
            not isinstance(registration, Mapping)
            or not isinstance(registration.get("module_id"), UUID)
            or registration.get("registry_module_code") != "construction.core"
            or registration.get("suite_code") != "construction"
        ):
            raise EntitlementLifecycleOperationError("Construction registration differs.")

        module_id = registration["module_id"]
        rows = await self.repository.list_for_management(
            tenant_id=tenant_id, module_id=module_id, after_id=after_id, limit=limit + 1,
        )
        fresh = await self.admin_policy.require_actor(actor=actor)
        if authority.transaction is not fresh.transaction or len(rows) > limit + 1:
            raise EntitlementLifecycleOperationError("Entitlement page context differs.")
        now = instant(self.clock())
        items = [
            entitlement_state(row, tenant_id=tenant_id, module_id=module_id, now=now)
            for row in rows
        ]
        ids = [item.id for item in items]
        if ids != sorted(set(ids)) or after_id is not None and any(value <= after_id for value in ids):
            raise EntitlementLifecycleOperationError("Entitlement page ordering differs.")
        return module_id, items[:limit], ids[limit - 1] if len(ids) > limit else None


def build_entitlement_management_reader(session):
    from database.repositories.platform_entitlement_lifecycle import PlatformEntitlementLifecycleRepository

    return EntitlementManagementReader(
        repository=PlatformEntitlementLifecycleRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
    )
