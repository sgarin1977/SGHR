"""Manual non-payment access grant with mandatory transactional audit."""
# CON_B007_MANUAL_MODULE_ACCESS_SERVICE_V1
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.orm import Session

from database.repositories.platform_manual_module_access import (
    EntitlementWindowConflict, MANUAL_TARGET_STATUSES,
)

from services.api_identity import ApiActorContext
# CON_B009_ENTITLEMENT_LIMITS_V1
from services.platform_entitlement_limits import (
    EntitlementLimitsValidationError,
    validate_entitlement_period, validate_entitlement_quota,
)
from services.platform_module_entitlements import PlatformModuleEntitlementState
from services.platform_subscription_admin import (
    PlatformSubscriptionAdminAuthority,
    SubscriptionAdminDenied,
    build_platform_subscription_admin_policy,
)

MAX_INTEGER = 2**63 - 1
GUARD_KEY = "_platform_manual_module_access_guard_v1"
MANUAL_SOURCES = frozenset((
    "MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL",
))
EXPIRY_POLICIES = frozenset((
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
))


class ManualModuleAccessError(Exception):
    pass


class ManualModuleAccessValidationError(ManualModuleAccessError):
    pass


class ManualModuleAccessTargetUnavailable(ManualModuleAccessError):
    pass


class ManualModuleAccessOperationError(ManualModuleAccessError):
    pass


class ManualModuleAccessConflict(ManualModuleAccessError):
    status_code = 409
    code = "ENTITLEMENT_CONFLICT"


@dataclass(frozen=True)
class ManualModuleAccessRequest:
    tenant_id: UUID
    source_type: str
    valid_from: datetime
    valid_until: datetime | None
    quota_mode: str
    quota_limit: int | None
    post_expiry_policy: str
    reason: str
    notes: str | None = None


@dataclass(frozen=True)
class ManualModuleAccessResult:
    entitlement: PlatformModuleEntitlementState
    audit_event_id: UUID


def _instant(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise ManualModuleAccessValidationError("An explicit timezone-aware date is required.")
    return value.astimezone(timezone.utc)


def _request_values(request):
    if (
        not isinstance(request, ManualModuleAccessRequest)
        or not isinstance(request.tenant_id, UUID)
        or type(request.source_type) is not str
        or request.source_type not in MANUAL_SOURCES
        or type(request.quota_mode) is not str
        or request.quota_mode not in ("LIMITED", "UNLIMITED")
        or type(request.post_expiry_policy) is not str
        or request.post_expiry_policy not in EXPIRY_POLICIES
        or type(request.reason) is not str
        or not request.reason.strip() or len(request.reason) > 4000
        or request.notes is not None and (
            type(request.notes) is not str or len(request.notes) > 4000
        )
    ):
        raise ManualModuleAccessValidationError("Manual access parameters are invalid.")
    try:
        validate_entitlement_quota(
            quota_mode=request.quota_mode, quota_limit=request.quota_limit,
        )
        start, end = validate_entitlement_period(
            valid_from=request.valid_from, valid_until=request.valid_until,
        )
    except EntitlementLimitsValidationError as error:
        raise ManualModuleAccessValidationError(str(error)) from None
    return {
        "tenant_id": request.tenant_id,
        "source_type": request.source_type,
        "valid_from": start, "valid_until": end,
        "quota_override": request.quota_limit,
        "post_expiry_policy": request.post_expiry_policy,
        "reason": request.reason.strip(),
        "notes": request.notes,
    }


class PlatformManualModuleAccessService:
    def __init__(
        self, *, session, repository, admin_policy, events, now_provider=None,
        grace_period_seconds=0,
    ):
        sync = getattr(session, "sync_session", None)
        ports = (
            (repository, (
                "require_runtime", "lock_target", "lock_registration", "insert_access",
                "assert_non_free_window_available",
            )),
            (admin_policy, ("require_actor",)),
            (events, ("create_event",)),
        )
        if (
            session is None or not isinstance(sync, Session)
            or any(
                getattr(port, "session", None) is not session
                or any(not callable(getattr(port, name, None)) for name in methods)
                for port, methods in ports
            )
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("Explicit single-session manual access collaborators required.")
        if type(grace_period_seconds) is not int or grace_period_seconds < 0:
            raise ValueError("A nonnegative server grace duration is required.")
        try:
            timedelta(seconds=grace_period_seconds)
        except OverflowError:
            raise ValueError("Server grace duration is not representable.") from None
        self.grace_period_seconds = grace_period_seconds
        self._configured_grace_period_seconds = grace_period_seconds
        self.session, self.sync = session, sync
        self.repository, self.admin_policy, self.events = repository, admin_policy, events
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
            or any(bool(getattr(self.session, name)) for name in (
                "new", "dirty", "deleted",
            ))
        ):
            raise ManualModuleAccessOperationError(
                "An unchanged, flushed outer transaction is required."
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
            raise ManualModuleAccessOperationError("Administrator authority context differs.")

    async def create(self, *, actor, request, trace_id=None):
        """Create access and audit; the outer workflow commits after return.

        The command explicitly selects LIMITED/UNLIMITED. With no attached plan,
        its selected limit maps to quota_override and is recorded in the audit.
        This operation does not select effective access or consume quota.
        """
        if self.sync.info.get(GUARD_KEY) is not None:
            raise ManualModuleAccessOperationError("Nested manual access creation is unavailable.")
        token = object()
        frame = {"commit_attempted": False}
        transaction = self.session.get_transaction()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise ManualModuleAccessOperationError(
                "Only the outer workflow may commit after manual access creation."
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
                raise SubscriptionAdminDenied("An authenticated Platform administrator is required.")
            selected = _request_values(request)
            if trace_id is not None and (
                type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
            ):
                raise ManualModuleAccessValidationError("The trace identifier is invalid.")

            with self.session.no_autoflush:
                await self.repository.require_runtime()
                self._check(transaction, frame)
                await self._authorize(actor, transaction, frame)

                target = await self.repository.lock_target(tenant_id=request.tenant_id)
                self._check(transaction, frame)
                if target is None:
                    raise ManualModuleAccessTargetUnavailable("The organization is unavailable.")
                if (
                    not isinstance(target, Mapping) or set(target) != {"id", "status"}
                    or target["id"] != request.tenant_id
                    or target["status"] not in ("active", "paused", "suspended")
                ):
                    raise ManualModuleAccessOperationError("Organization lock context differs.")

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
                    raise ManualModuleAccessOperationError("Canonical Construction registration differs.")
                await self._authorize(actor, transaction, frame)
                now = _instant(self.clock())
                values = {
                    **selected,
                    "id": uuid4(),
                    "module_id": registration["module_id"],
                    "module_code": "CONSTRUCTION",
                    "plan_id": None,
                    "status": "ACTIVE",
                    "created_by_user_id": actor.user_id,
                    "row_version": 1,
                    "created_at": now, "updated_at": now,
                }
                try:
                    available = await self.repository.assert_non_free_window_available(
                        tenant_id=values["tenant_id"], module_id=values["module_id"],
                        valid_from=values["valid_from"], valid_until=values["valid_until"],
                        as_of=_instant(self.clock()),
                        grace_period_seconds=self.grace_period_seconds,
                    )
                except EntitlementWindowConflict:
                    raise ManualModuleAccessConflict(
                        "Another non-FREE entitlement overlaps this period."
                    ) from None
                self._check(transaction, frame)
                if available is not True:
                    raise ManualModuleAccessOperationError("Non-FREE window was not verified.")
                await self._authorize(actor, transaction, frame)
                row = await self.repository.insert_access(values=values)
                self._check(transaction, frame)
                if (
                    not isinstance(row, Mapping)
                    or set(row) != set(values) or dict(row) != values
                ):
                    raise ManualModuleAccessOperationError("Created entitlement context differs.")
                entitlement = PlatformModuleEntitlementState(**dict(row))

                await self._authorize(actor, transaction, frame)
                payload = {
                    "module_code": "CONSTRUCTION",
                    "module_id": str(entitlement.module_id),
                    "status": entitlement.status,
                    "source_type": entitlement.source_type,
                    "valid_from": entitlement.valid_from.isoformat(),
                    "valid_until": (
                        entitlement.valid_until.isoformat()
                        if entitlement.valid_until is not None else None
                    ),
                    "quota_mode": request.quota_mode,
                    "quota_limit": request.quota_limit,
                    "post_expiry_policy": entitlement.post_expiry_policy,
                    "reason": entitlement.reason,
                    "notes": entitlement.notes,
                }
                audit = await self.events.create_event(
                    event_type="platform_module_access_granted",
                    tenant_id=entitlement.tenant_id,
                    user_id=actor.user_id,
                    entity_type="module_entitlement",
                    entity_id=entitlement.id,
                    payload=payload, platform="api", trace_id=trace_id,
                )
                self._check(transaction, frame)
                if (
                    not isinstance(getattr(audit, "id", None), UUID)
                    or audit.tenant_id != entitlement.tenant_id
                    or audit.user_id != actor.user_id
                    or audit.event_type != "platform_module_access_granted"
                    or audit.entity_type != "module_entitlement"
                    or audit.entity_id != entitlement.id
                    or audit.platform != "api" or audit.payload != payload
                    or type(audit.trace_id) is not str or not audit.trace_id
                    or trace_id is not None and audit.trace_id != trace_id
                ):
                    raise ManualModuleAccessOperationError("Mandatory access audit context differs.")
                audit_id = audit.id
                await self._authorize(actor, transaction, frame)
                self._check(transaction, frame)
                return ManualModuleAccessResult(entitlement, audit_id)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ManualModuleAccessOperationError("Manual access rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                ManualModuleAccessError, SubscriptionAdminDenied,
            )):
                raise
            raise ManualModuleAccessOperationError("Manual access creation failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_manual_module_access_service(
    session, *, now_provider=None, grace_period_seconds=0,
):
    from database.repositories.event import EventRepository
    from database.repositories.platform_manual_module_access import (
        PlatformManualModuleAccessRepository,
    )
    return PlatformManualModuleAccessService(
        session=session,
        repository=PlatformManualModuleAccessRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
        events=EventRepository(session),
        now_provider=now_provider,
        grace_period_seconds=grace_period_seconds,
    )

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1


class ManualAccessTargetsReader:
    """Read organizations eligible for manual access under the existing Platform policy."""

    def __init__(self, *, repository, admin_policy):
        if repository.session is not admin_policy.session:
            raise ValueError("Organization selection requires a shared Platform session.")
        self.repository = repository
        self.admin_policy = admin_policy

    async def read(self, *, actor, after_id=None, limit=10):
        if (
            after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 20
        ):
            raise ManualModuleAccessValidationError("Organization page selectors are invalid.")
        authority = await self.admin_policy.require_actor(actor=actor)
        rows = await self.repository.list_targets(after_id=after_id, limit=limit + 1)
        fresh = await self.admin_policy.require_actor(actor=actor)
        if authority.transaction is not fresh.transaction or len(rows) > limit + 1:
            raise ManualModuleAccessOperationError("Organization page context differs.")

        items = []
        previous = after_id
        for row in rows:
            if (
                not isinstance(row, Mapping) or set(row) != {"id", "name", "status"}
                or not isinstance(row["id"], UUID)
                or not isinstance(row["name"], str)
                or row["status"] not in MANUAL_TARGET_STATUSES
                or previous is not None and row["id"] <= previous
            ):
                raise ManualModuleAccessOperationError("Organization page item differs.")
            items.append(dict(row))
            previous = row["id"]
        return items[:limit], items[limit - 1]["id"] if len(items) > limit else None


def build_manual_access_targets_reader(session):
    from database.repositories.platform_manual_module_access import PlatformManualModuleAccessRepository

    return ManualAccessTargetsReader(
        repository=PlatformManualModuleAccessRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
    )
