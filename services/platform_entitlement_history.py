"""Fresh Platform-superadmin history with recorded facts only.

No current entitlement is joined to reconstruct historical values.
Successful reads do not commit, mutate resources or emit audit events.
"""
# CON_B018_ENTITLEMENT_HISTORY_READ_V1
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from database.repositories.platform_entitlement_history import (
    EVENT_TYPES, BOOTSTRAP_EVENT,
)
from services.api_identity import ApiActorContext
from services.platform_module_entitlements import (
    MAX_VERSION, SOURCES, STATUSES, EXPIRY_POLICIES,
)
from services.platform_subscription_admin import (
    PlatformSubscriptionAdminAuthority, SubscriptionAdminDenied,
    build_platform_subscription_admin_policy,
)

GUARD_KEY = "_platform_entitlement_history_read_guard_v1"
AFTER_FIELDS = (
    "status", "source_type", "valid_from", "valid_until",
    "quota_override", "quota_mode", "quota_limit",
    "post_expiry_policy", "row_version", "plan_id", "plan_row_version",
)
BEFORE_FIELDS = {
    "previous_status": "status",
    "previous_row_version": "row_version",
    "previous_valid_until": "valid_until",
}


class EntitlementHistoryValidationError(ValueError):
    pass


class EntitlementHistoryUnavailable(Exception):
    pass


class EntitlementHistoryOperationError(Exception):
    pass


@dataclass(frozen=True)
class EntitlementHistoryItem:
    id: UUID
    tenant_id: UUID
    entitlement_id: UUID
    module_code: str
    module_id: UUID | None
    actor_user_id: UUID | None
    occurred_at: datetime
    event_type: str
    origin: str | None
    reason: str | None
    recorded_before: dict
    recorded_after: dict


@dataclass(frozen=True)
class EntitlementHistoryPage:
    tenant_id: UUID
    user_id: UUID
    module_code: str
    module_id: UUID
    entitlement_id: UUID | None
    items: tuple[EntitlementHistoryItem, ...]
    next_after_id: UUID | None


def identifier(value):
    if type(value) is not str:
        raise ValueError("A recorded identifier is invalid.")
    parsed = UUID(value)
    if str(parsed) != value:
        raise ValueError("A recorded identifier is not canonical.")
    return parsed


def event_time(value):
    if not isinstance(value, datetime):
        raise ValueError("A recorded event timestamp is required.")
    if value.tzinfo is None:
        # Existing EventLog.created_at uses utcnow_naive(): naive storage is UTC.
        return value.replace(tzinfo=timezone.utc)
    if value.utcoffset() is None:
        raise ValueError("A recorded event timezone is invalid.")
    return value.astimezone(timezone.utc)


def recorded_value(name, value):
    enums = {
        "status": STATUSES,
        "source_type": SOURCES,
        "post_expiry_policy": EXPIRY_POLICIES,
        "quota_mode": ("LIMITED", "UNLIMITED"),
    }
    if name in enums:
        if type(value) is not str or value not in enums[name]:
            raise ValueError("A recorded enum is invalid.")
    elif name in ("row_version", "plan_row_version"):
        if type(value) is not int or not 1 <= value <= MAX_VERSION:
            raise ValueError("A recorded version is invalid.")
    elif name in ("quota_limit", "quota_override"):
        if value is not None and (
            type(value) is not int or not 0 <= value <= MAX_VERSION
        ):
            raise ValueError("A recorded quota is invalid.")
    elif name == "plan_id":
        if value is not None:
            identifier(value)
    elif name in ("valid_from", "valid_until"):
        if name == "valid_until" and value is None:
            return value
        if type(value) is not str:
            raise ValueError("A recorded period is invalid.")
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("A recorded period must be timezone-aware.")
    else:
        raise ValueError("An unsupported history field was selected.")
    return value


def project_history(row, *, tenant_id, module_id, entitlement_id):
    if not isinstance(row, Mapping) or set(row) != {
        "id", "tenant_id", "user_id", "event_type", "entity_type", "entity_id",
        "payload", "platform", "trace_id", "created_at",
    }:
        raise ValueError("History record shape differs.")
    if (
        not isinstance(row["id"], UUID)
        or row["tenant_id"] != tenant_id
        or row["user_id"] is not None and not isinstance(row["user_id"], UUID)
        or row["platform"] is not None and (
            type(row["platform"]) is not str or len(row["platform"]) > 32
        )
        or type(row["payload"]) is not dict
    ):
        raise ValueError("History record scope differs.")
    payload = row["payload"]
    reason = payload.get("reason")
    if reason is not None and (
        type(reason) is not str or not reason.strip() or len(reason) > 4000
    ):
        raise ValueError("Recorded reason is invalid.")

    if row["event_type"] == BOOTSTRAP_EVENT:
        codes = payload.get("module_codes")
        if (
            row["entity_type"] != "tenant" or row["entity_id"] != tenant_id
            or payload.get("operation") != "construction_onboarding"
            or payload.get("suite_code") != "construction"
            or type(codes) is not list
            or any(type(code) is not str for code in codes)
            or "construction.core" not in codes
            or type(payload.get("initial_free_quota")) is not int
            or payload["initial_free_quota"] != 10
        ):
            raise ValueError("Initial free-pool history context differs.")
        selected_id = identifier(payload.get("initial_free_pool_id"))
        recorded_module_id = None
        before = {}
        after = {"quota_limit": payload["initial_free_quota"]}
    else:
        if (
            row["event_type"] not in EVENT_TYPES
            or row["entity_type"] != "module_entitlement"
            or not isinstance(row["entity_id"], UUID)
            or payload.get("module_code") != "CONSTRUCTION"
            or identifier(payload.get("module_id")) != module_id
        ):
            raise ValueError("Entitlement history context differs.")
        selected_id = row["entity_id"]
        recorded_module_id = module_id
        before = {
            target: recorded_value(target, payload[source])
            for source, target in BEFORE_FIELDS.items() if source in payload
        }
        after = {
            name: recorded_value(name, payload[name])
            for name in AFTER_FIELDS if name in payload
        }
    if entitlement_id is not None and selected_id != entitlement_id:
        raise ValueError("History entitlement selector differs.")
    return EntitlementHistoryItem(
        id=row["id"], tenant_id=tenant_id, entitlement_id=selected_id,
        module_code="CONSTRUCTION", module_id=recorded_module_id,
        actor_user_id=row["user_id"], occurred_at=event_time(row["created_at"]),
        event_type=row["event_type"], origin=row["platform"], reason=reason,
        recorded_before=before, recorded_after=after,
    )


class PlatformEntitlementHistoryService:
    def __init__(self, *, session, repository, admin_policy):
        sync = getattr(session, "sync_session", None)
        if (
            not isinstance(sync, Session)
            or any(getattr(port, "session", None) is not session for port in (
                repository, admin_policy,
            ))
            or any(not callable(getattr(repository, name, None)) for name in (
                "require_runtime", "history_target", "lock_registration",
                "history_anchor", "list_history",
            ))
            or not callable(getattr(admin_policy, "require_actor", None))
        ):
            raise ValueError("Explicit shared-session history collaborators required.")
        self.session, self.sync = session, sync
        self.repository, self.admin_policy = repository, admin_policy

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
            raise EntitlementHistoryOperationError("An unchanged outer history transaction is required.")

    async def _authorize(self, actor, transaction, frame):
        authority = await self.admin_policy.require_actor(actor=actor)
        self._check(transaction, frame)
        if (
            not isinstance(authority, PlatformSubscriptionAdminAuthority)
            or (authority.user_id, authority.session_tenant_id) != (
                actor.user_id, actor.tenant_id,
            )
            or authority.transaction is not transaction
            or type(authority.role_ids) is not tuple or not authority.role_ids
            or any(not isinstance(value, UUID) for value in authority.role_ids)
        ):
            raise EntitlementHistoryOperationError("History authority context differs.")

    async def _target(self, tenant_id):
        target = await self.repository.history_target(tenant_id=tenant_id)
        if target is None:
            raise EntitlementHistoryUnavailable("Organization history is unavailable.")
        if (
            not isinstance(target, Mapping) or set(target) != {"id", "status"}
            or target["id"] != tenant_id
            or target["status"] not in ("active", "paused", "suspended", "deleted")
        ):
            raise EntitlementHistoryOperationError("History organization context differs.")

    async def _module(self):
        registration = await self.repository.lock_registration()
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
            raise EntitlementHistoryOperationError("History module context differs.")
        return registration["module_id"]

    async def read(
        self, *, actor, tenant_id, entitlement_id=None, after_id=None, limit=20,
    ):
        if self.sync.info.get(GUARD_KEY) is not None:
            raise EntitlementHistoryOperationError("Nested history read unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise EntitlementHistoryOperationError("A history reader cannot commit.")

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            self._check(transaction, frame)
            if (
                not isinstance(tenant_id, UUID)
                or entitlement_id is not None and not isinstance(entitlement_id, UUID)
                or after_id is not None and not isinstance(after_id, UUID)
                or type(limit) is not int or not 1 <= limit <= 100
            ):
                raise EntitlementHistoryValidationError("History selectors are invalid.")
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("An active Platform administrator is required.")

            with self.session.no_autoflush:
                await self.repository.require_runtime()
                self._check(transaction, frame)
                await self._authorize(actor, transaction, frame)
                await self._target(tenant_id)
                self._check(transaction, frame)
                module_id = await self._module()
                self._check(transaction, frame)
                scope = {
                    "tenant_id": tenant_id, "module_id": module_id,
                    "entitlement_id": entitlement_id,
                }
                anchor_key = None
                if after_id is not None:
                    anchor = await self.repository.history_anchor(**scope, after_id=after_id)
                    self._check(transaction, frame)
                    if anchor is None:
                        raise EntitlementHistoryValidationError("History continuation is unavailable.")
                    selected = project_history(anchor, **scope)
                    if selected.id != after_id:
                        raise EntitlementHistoryOperationError("History anchor differs.")
                    anchor_key = (selected.occurred_at, selected.id.int)

                rows = await self.repository.list_history(
                    **scope, after_id=after_id, limit=limit + 1,
                )
                self._check(transaction, frame)
                if not isinstance(rows, (list, tuple)) or len(rows) > limit + 1:
                    raise EntitlementHistoryOperationError("History page size differs.")
                projected = []
                seen = set()
                previous_key = anchor_key
                for row in rows:
                    item = project_history(row, **scope)
                    key = (item.occurred_at, item.id.int)
                    if item.id in seen or previous_key is not None and key >= previous_key:
                        raise EntitlementHistoryOperationError("History ordering differs.")
                    seen.add(item.id)
                    previous_key = key
                    projected.append(item)

                await self._authorize(actor, transaction, frame)
                await self._target(tenant_id)
                self._check(transaction, frame)
                if await self._module() != module_id:
                    raise EntitlementHistoryOperationError("History registration changed.")
                self._check(transaction, frame)
                items = tuple(projected[:limit])
                return EntitlementHistoryPage(
                    tenant_id, actor.user_id, "CONSTRUCTION", module_id,
                    entitlement_id, items,
                    items[-1].id if len(projected) > limit else None,
                )
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise EntitlementHistoryOperationError("History rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                EntitlementHistoryValidationError, EntitlementHistoryUnavailable,
                EntitlementHistoryOperationError, SubscriptionAdminDenied,
            )):
                raise
            raise EntitlementHistoryOperationError("Entitlement history read failed.") from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_entitlement_history_service(session):
    from database.repositories.platform_entitlement_history import (
        PlatformEntitlementHistoryRepository,
    )
    return PlatformEntitlementHistoryService(
        session=session,
        repository=PlatformEntitlementHistoryRepository(session),
        admin_policy=build_platform_subscription_admin_policy(session),
    )
