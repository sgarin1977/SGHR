"""Internal expiration batch with atomic status changes and system audit."""
# CON_B011_ENTITLEMENT_EXPIRATION_BATCH_V1
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from services.platform_entitlement_expiry import assess_entitlement_expiry
from services.platform_module_entitlements import (
    MAX_VERSION, SOURCES, PlatformModuleEntitlementState,
)

GUARD_KEY = "_platform_entitlement_expiration_guard_v1"


class EntitlementExpirationOperationError(Exception):
    pass


@dataclass(frozen=True)
class EntitlementExpirationResult:
    previous_status: str
    entitlement: PlatformModuleEntitlementState
    audit_event_id: UUID


def instant(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise EntitlementExpirationOperationError(
            "A timezone-aware expiration clock is required."
        )
    return value.astimezone(timezone.utc)


class PlatformEntitlementExpirationService:
    """No HTTP entry, actor impersonation, quota allocation or entitlement selection."""

    def __init__(
        self, *, session, repository, events,
        grace_period_seconds=0, now_provider=None,
    ):
        sync = getattr(session, "sync_session", None)
        if (
            not isinstance(sync, Session)
            or getattr(repository, "session", None) is not session
            or getattr(events, "session", None) is not session
            or any(not callable(getattr(repository, name, None)) for name in (
                "require_runtime", "claim_due", "transition",
            ))
            or not callable(getattr(events, "create_event", None))
            or type(grace_period_seconds) is not int
            or grace_period_seconds < 0
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("Explicit shared-session expiration collaborators required.")
        try:
            timedelta(seconds=grace_period_seconds)
        except OverflowError:
            raise ValueError("Expiration grace duration is not representable.") from None
        self.session, self.sync = session, sync
        self.repository, self.events = repository, events
        self.grace_period_seconds = grace_period_seconds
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
            raise EntitlementExpirationOperationError(
                "An unchanged, flushed outer expiration transaction is required."
            )

    def _state(self, row, as_of):
        fields = PlatformModuleEntitlementState.__dataclass_fields__
        if not isinstance(row, Mapping) or set(row) != set(fields):
            raise EntitlementExpirationOperationError("Expiration record shape differs.")
        values = dict(row)
        if (
            any(not isinstance(values[name], UUID) for name in (
                "id", "tenant_id", "module_id", "created_by_user_id",
            ))
            or values["plan_id"] is not None
            and not isinstance(values["plan_id"], UUID)
            or values["module_code"] != "CONSTRUCTION"
            or values["status"] not in ("FREE", "ACTIVE", "GRACE_PERIOD")
            or values["source_type"] not in SOURCES
            or type(values["row_version"]) is not int
            or not 1 <= values["row_version"] < MAX_VERSION
            or values["quota_override"] is not None and (
                type(values["quota_override"]) is not int
                or not 0 <= values["quota_override"] <= MAX_VERSION
            )
            or values["source_type"] == "FREE"
            and values["quota_override"] != 10
        ):
            raise EntitlementExpirationOperationError("Expiration record context differs.")
        for name in ("valid_from", "valid_until", "created_at", "updated_at"):
            if name == "valid_until" and values[name] is None:
                continue
            values[name] = instant(values[name])
        if not values["created_at"] <= values["updated_at"] <= as_of:
            raise EntitlementExpirationOperationError("Expiration timestamps differ.")
        return PlatformModuleEntitlementState(**values)

    async def run_batch(self, *, limit=100):
        """Mutate and audit; the internal outer worker commits after return."""
        if self.sync.info.get(GUARD_KEY) is not None:
            raise EntitlementExpirationOperationError("Nested expiration is unavailable.")
        transaction = self.session.get_transaction()
        frame = {"commit_attempted": False}
        token = object()
        installed = False

        def deny_commit(_session):
            frame["commit_attempted"] = True
            raise EntitlementExpirationOperationError(
                "Only the outer worker may commit after the expiration batch."
            )

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", deny_commit)
            installed = True
            self._check(transaction, frame)
            as_of = instant(self.clock())
            with self.session.no_autoflush:
                await self.repository.require_runtime()
                self._check(transaction, frame)
                rows = await self.repository.claim_due(
                    as_of=as_of,
                    grace_period_seconds=self.grace_period_seconds,
                    limit=limit,
                )
                self._check(transaction, frame)
                if (
                    type(limit) is not int or not 1 <= limit <= 100
                    or not isinstance(rows, (list, tuple)) or len(rows) > limit
                ):
                    raise EntitlementExpirationOperationError("Expiration batch differs.")

                results, seen = [], set()
                for row in rows:
                    before = self._state(row, as_of)
                    if before.id in seen:
                        raise EntitlementExpirationOperationError("Duplicate expiration row.")
                    seen.add(before.id)
                    expiry = assess_entitlement_expiry(
                        valid_from=before.valid_from,
                        valid_until=before.valid_until,
                        as_of=as_of,
                        post_expiry_policy=before.post_expiry_policy,
                        grace_period_seconds=self.grace_period_seconds,
                    )
                    if not expiry.period_ended:
                        raise EntitlementExpirationOperationError("Non-due expiration row.")
                    target = "EXPIRED" if expiry.post_expiry_applies else "GRACE_PERIOD"
                    if target == before.status:
                        raise EntitlementExpirationOperationError("Unchanged expiration candidate.")

                    changed = await self.repository.transition(
                        before=before, status=target, as_of=as_of,
                    )
                    self._check(transaction, frame)
                    expected = {
                        **asdict(before), "status": target,
                        "row_version": before.row_version + 1,
                        "updated_at": as_of,
                    }
                    if not isinstance(changed, Mapping) or dict(changed) != expected:
                        raise EntitlementExpirationOperationError(
                            "Conditional expiration update differs."
                        )
                    after = PlatformModuleEntitlementState(**expected)
                    payload = {
                        "module_code": "CONSTRUCTION",
                        "module_id": str(after.module_id),
                        "previous_status": before.status,
                        "status": target,
                        "previous_row_version": before.row_version,
                        "row_version": after.row_version,
                        "as_of": as_of.isoformat(),
                        "valid_until": expiry.valid_until.isoformat(),
                        "grace_period_seconds": self.grace_period_seconds,
                        "grace_until": expiry.grace_until.isoformat(),
                        "post_expiry_policy": expiry.post_expiry_policy,
                    }
                    event_type = (
                        "platform_module_access_expired"
                        if target == "EXPIRED"
                        else "platform_module_access_grace_period_started"
                    )
                    audit = await self.events.create_event(
                        event_type=event_type,
                        tenant_id=after.tenant_id,
                        user_id=None,
                        entity_type="module_entitlement",
                        entity_id=after.id,
                        payload=payload,
                        platform="worker",
                    )
                    self._check(transaction, frame)
                    if (
                        not isinstance(getattr(audit, "id", None), UUID)
                        or audit.tenant_id != after.tenant_id
                        or audit.user_id is not None
                        or audit.event_type != event_type
                        or audit.entity_type != "module_entitlement"
                        or audit.entity_id != after.id
                        or audit.platform != "worker"
                        or audit.payload != payload
                        or type(audit.trace_id) is not str or not audit.trace_id
                    ):
                        raise EntitlementExpirationOperationError(
                            "Mandatory expiration audit context differs."
                        )
                    results.append(EntitlementExpirationResult(
                        before.status, after, audit.id,
                    ))
                self._check(transaction, frame)
                return tuple(results)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise EntitlementExpirationOperationError(
                    "Expiration rollback failed."
                ) from None
            if not isinstance(error, Exception) or isinstance(
                error, EntitlementExpirationOperationError,
            ):
                raise
            raise EntitlementExpirationOperationError(
                "Entitlement expiration failed."
            ) from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", deny_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_entitlement_expiration_service(
    session, *, grace_period_seconds=0, now_provider=None,
):
    from database.repositories.event import EventRepository
    from database.repositories.platform_entitlement_expiration import (
        PlatformEntitlementExpirationRepository,
    )
    return PlatformEntitlementExpirationService(
        session=session,
        repository=PlatformEntitlementExpirationRepository(session),
        events=EventRepository(session),
        grace_period_seconds=grace_period_seconds,
        now_provider=now_provider,
    )
