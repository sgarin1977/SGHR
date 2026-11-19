"""Transactional admission for Construction usage.

The caller owns the domain operation, its mandatory audit, optional receipt and
the final commit after this context exits successfully. No public endpoint,
default domain authorizer or cross-session transaction fallback is provided.
"""
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import re
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from database.repositories.platform_membership_serialization import (
    PlatformMembershipSerializationReceipt,
)
from database.repositories.platform_module_usage import (
    UNIT_TYPES, TRIGGERS,
    ModuleUsageQuotaExceeded, ModuleUsageRecord,
)
from services.api_identity import ApiActorContext, ApiIdentityAccessError
from services.platform_entitlement_resolution import (
    EntitlementFreePoolMismatch, resolve_locked_construction_usage,
)

GUARD_KEY = "_platform_usage_admission_guard_v1"


class UsageAdmissionError(Exception):
    pass


class UsageValidationError(UsageAdmissionError, ValueError):
    pass


class UsageAuthorizationDenied(UsageAdmissionError):
    pass


class UsageModuleDisabled(UsageAuthorizationDenied):
    pass


class UsagePoolUnavailable(UsageAuthorizationDenied):
    pass


class UsageQuotaExhausted(UsageAuthorizationDenied):
    pass


class UsageNonFreeQuotaExhausted(UsageAuthorizationDenied):
    pass


class UsageNonFreeUnavailable(UsagePoolUnavailable):
    pass


class UsageSubscriptionExpired(UsageNonFreeUnavailable):
    pass


class UsageProtocolError(UsageAdmissionError):
    pass


class UsageOperationError(UsageAdmissionError):
    pass


@dataclass(frozen=True)
class UsageResource:
    kind: str
    id: UUID

    def __post_init__(self):
        if (
            type(self.kind) is not str
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", self.kind) is None
            or not isinstance(self.id, UUID)
        ):
            raise UsageValidationError("A typed domain resource is required.")


@dataclass(frozen=True)
class UsageAuthority:
    tenant_id: UUID
    user_id: UUID
    module_code: str
    module_id: UUID
    resource_kind: str
    resource_id: UUID
    trigger_code: str
    unit_type: str
    unit_id: UUID
    authorized: bool
    transaction: object = field(repr=False, compare=False)


class _UsageAdmission:
    def __init__(self, owner, actor, resource, trigger, authority, scope, previous, trace):
        self._owner, self._actor = owner, actor
        self._resource, self._trigger = resource, trigger
        self._authority, self._scope = authority, scope
        self._decision, self._pool = None, None
        self._previous, self._usage, self._trace = previous, previous, trace
        self._active, self._successful = True, False

    def _usable(self):
        if not self._active and not self._successful:
            raise UsageProtocolError("Usage admission did not complete successfully.")

    @property
    def requires_record(self):
        self._usable()
        return self._previous is None and self._usage is None

    @property
    def already_counted(self):
        self._usable()
        return self._previous is not None

    @property
    def usage(self):
        self._usable()
        return self._usage

    async def record(self, *, audit_event_id):
        return await self._owner._record(self, audit_event_id=audit_event_id)


class PlatformModuleUsageAdmissionService:
    def __init__(
        self, *, session, repository, identity, modules,
        serializer, domain_adapter, now_provider=None, grace_period_seconds=0,
    ):
        ports = (
            (repository, (
                "lock_scope", "find_existing", "lock_initial_free_pool",
                "used_quantity", "append", "read_governing_non_free_usage",
                "lock_limited", "append_limited", "lock_unlimited", "append_unlimited",
            )),
            (identity, ("require_actor",)),
            (modules, ("is_suite_enabled", "is_module_enabled")),
            (serializer, ("lock_member",)),
            (domain_adapter, ("authorize_usage", "revalidate_usage")),
        )
        sync = getattr(session, "sync_session", None)
        if (
            session is None or not isinstance(sync, Session)
            or any(
                getattr(port, "session", None) is not session
                or any(not callable(getattr(port, name, None)) for name in methods)
                for port, methods in ports
            )
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("Explicit single-session domain and Platform collaborators are required.")
        if type(grace_period_seconds) is not int or grace_period_seconds < 0:
            raise ValueError("Explicit nonnegative grace duration required.")
        timedelta(seconds=grace_period_seconds)
        self.grace_period_seconds = grace_period_seconds
        self.session, self.sync_session = session, sync
        self.repository, self.identity, self.modules = repository, identity, modules
        self.serializer, self.domain_adapter = serializer, domain_adapter
        self.clock = now_provider or (lambda: datetime.now(timezone.utc))
        self._admission = None
        self._commit_attempted = False

    def _now(self):
        value = self.clock()
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None or value.utcoffset() is None
        ):
            raise UsageProtocolError("Usage clock is invalid.")
        return value.astimezone(timezone.utc)

    def _check(self, transaction=None):
        actual = self.session.get_transaction()
        if (
            self._commit_attempted
            or actual is None or actual.is_active is not True
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or transaction is not None and actual is not transaction
            or any(bool(getattr(self.session, name)) for name in ("new", "dirty", "deleted"))
        ):
            raise UsageProtocolError("An unchanged, flushed outer transaction is required.")
        return actual

    async def _fresh_actor(self, actor, transaction):
        self._check(transaction)
        self.session.expire_all()
        fresh = await self.identity.require_actor(
            user_id=actor.user_id, tenant_id=actor.tenant_id,
        )
        self._check(transaction)
        if (
            not isinstance(fresh, ApiActorContext) or fresh.status != "active"
            or (fresh.user_id, fresh.tenant_id) != (actor.user_id, actor.tenant_id)
        ):
            raise UsageAuthorizationDenied("Current organization identity is unavailable.")
        return fresh

    async def _module_gate(self, actor, transaction):
        suite = await self.modules.is_suite_enabled(
            tenant_id=actor.tenant_id, suite_code="construction", now=self._now(),
        )
        self._check(transaction)
        if suite is not True:
            raise UsageModuleDisabled("Construction Suite is disabled.")
        core = await self.modules.is_module_enabled(
            tenant_id=actor.tenant_id, module_code="construction.core", now=self._now(),
        )
        self._check(transaction)
        if core is not True:
            raise UsageModuleDisabled("Construction Core is disabled.")

    @staticmethod
    def _authority(value, *, actor, resource, trigger, transaction, original=None):
        if (
            not isinstance(value, UsageAuthority) or value.authorized is not True
            or any(not isinstance(identifier, UUID) for identifier in (
                value.tenant_id, value.user_id, value.module_id,
                value.resource_id, value.unit_id,
            ))
            or (value.tenant_id, value.user_id) != (actor.tenant_id, actor.user_id)
            or value.module_code != "CONSTRUCTION"
            or (value.resource_kind, value.resource_id) != (resource.kind, resource.id)
            or value.trigger_code != trigger
            or type(value.unit_type) is not str or value.unit_type not in UNIT_TYPES
            or value.transaction is not transaction
        ):
            raise UsageAuthorizationDenied("Canonical domain authorization is unavailable.")
        if original is not None and (
            value.module_id, value.unit_type, value.unit_id
        ) != (
            original.module_id, original.unit_type, original.unit_id
        ):
            raise UsageAuthorizationDenied("Canonical billing unit changed.")
        return value

    async def _resolve(self, admission):
        try:
            decision, pool = await resolve_locked_construction_usage(
                self.repository, admission._scope,
                module_id=admission._authority.module_id, as_of=self._now(),
                grace_period_seconds=self.grace_period_seconds,
                recorded_usage=admission._usage,
            )
        except EntitlementFreePoolMismatch:
            raise UsagePoolUnavailable("Initial organization FREE pool is unavailable.") from None
        self._check(admission._scope.transaction)
        if not decision.allowed:
            if decision.reason == "FREE_QUOTA_EXHAUSTED":
                raise UsageQuotaExhausted("Initial organization quota is exhausted.")
            if decision.reason == "FREE_POOL_UNAVAILABLE":
                raise UsagePoolUnavailable("Initial organization FREE pool is unavailable.")
            if decision.reason == "NON_FREE_QUOTA_EXHAUSTED":
                raise UsageNonFreeQuotaExhausted("Selected non-FREE quota is exhausted.")
            if decision.reason == "NON_FREE_EXPIRED":
                raise UsageSubscriptionExpired(decision.reason)
            if decision.reason in ("NON_FREE_INACTIVE", "NON_FREE_NOT_STARTED"):
                raise UsageNonFreeUnavailable(decision.reason)
            raise UsageProtocolError("Unknown entitlement decision.")
        if not decision.usage_event_required:
            raise UsageProtocolError("A new billable unit must be recorded.")
        previous = admission._decision
        if previous is not None and replace(decision, as_of=previous.as_of) != previous:
            raise UsageProtocolError("Entitlement decision changed during the operation.")
        admission._decision, admission._pool = decision, pool

    async def _revalidate(self, admission, *, phase, audit_event_id):
        transaction = admission._scope.transaction
        fresh = await self._fresh_actor(admission._actor, transaction)
        await self._module_gate(fresh, transaction)
        proof = await self.domain_adapter.revalidate_usage(
            authority=admission._authority, actor=fresh,
            resource=admission._resource, trigger_code=admission._trigger,
            transaction=transaction, as_of=self._now(),
            phase=phase, audit_event_id=audit_event_id,
        )
        self._check(transaction)
        self._authority(
            proof, actor=fresh, resource=admission._resource,
            trigger=admission._trigger, transaction=transaction,
            original=admission._authority,
        )
        if admission._previous is None:
            await self._resolve(admission)
        return fresh

    async def _record(self, admission, *, audit_event_id):
        if (
            admission is not self._admission or not admission._active
            or admission._previous is not None or admission._usage is not None
        ):
            raise UsageProtocolError("A new unit may be recorded once inside its admission.")
        if not isinstance(audit_event_id, UUID):
            raise UsageValidationError("A canonical business audit identifier is required.")
        fresh = await self._revalidate(
            admission, phase="RECORD", audit_event_id=audit_event_id,
        )
        decision = admission._decision
        pool = admission._pool
        now = self._now()
        uses_free = pool is not None and pool.id == decision.entitlement_id
        if uses_free:
            selected, append = pool, self.repository.append
        else:
            if decision.quota_mode == "UNLIMITED":
                lock, append = self.repository.lock_unlimited, self.repository.append_unlimited
            else:
                lock, append = self.repository.lock_limited, self.repository.append_limited
            selected = await lock(
                admission._scope, entitlement_id=decision.entitlement_id,
                module_id=admission._authority.module_id, as_of=now,
                grace_period_seconds=self.grace_period_seconds,
            )
        self._check(admission._scope.transaction)
        version = selected.row_version if uses_free else selected.state.row_version
        if (selected.id, version) != (decision.entitlement_id, decision.row_version):
            raise UsageProtocolError("Locked entitlement differs from the billing decision.")
        try:
            row = await append(
                selected, unit_type=admission._authority.unit_type,
                unit_id=admission._authority.unit_id, trigger_code=admission._trigger,
                actor_user_id=fresh.user_id, audit_event_id=audit_event_id,
                counted_at=now, trace_id=admission._trace,
            )
        except ModuleUsageQuotaExceeded:
            if uses_free:
                raise UsageQuotaExhausted("Initial organization quota is exhausted.") from None
            raise UsageNonFreeQuotaExhausted("Selected non-FREE quota is exhausted.") from None
        self._check(admission._scope.transaction)
        if (
            not isinstance(row, ModuleUsageRecord)
            or (row.tenant_id, row.module_code, row.unit_type, row.unit_id) != (
                fresh.tenant_id, "CONSTRUCTION",
                admission._authority.unit_type, admission._authority.unit_id,
            )
            or row.entitlement_id != decision.entitlement_id
            or row.audit_event_id != audit_event_id
            or row.actor_user_id != fresh.user_id
            or type(row.quantity) is not int or row.quantity != decision.quota_units
            or row.trigger_code != admission._trigger or row.trace_id != admission._trace
            or row.counted_at != now
        ):
            raise UsageProtocolError("Recorded usage context differs.")
        admission._usage = row
        return row

    @asynccontextmanager
    async def admit(self, *, actor, resource, trigger_code, trace_id=None):
        """Flush domain writes/audit, record if required, then commit after exit.

        The mandatory domain adapter resolves real persisted roots and verifies
        the action's existing permission/scope. RECORD/FINALIZE revalidation
        receives the new business audit ID when a new debit is being recorded.
        It must validate the domain action/audit binding, not just the UUID type.
        """
        if self.sync_session.info.get(GUARD_KEY) is not None:
            raise UsageProtocolError("Nested usage admission is unavailable.")
        token = object()
        admission = None
        listener_installed = False
        self._commit_attempted = False

        def deny_commit(_session):
            self._commit_attempted = True
            raise UsageProtocolError("Only the outer workflow may commit after usage admission.")

        self.sync_session.info[GUARD_KEY] = token
        try:
            event.listen(self.sync_session, "before_commit", deny_commit)
            listener_installed = True
            transaction = self._check()
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or not isinstance(actor.user_id, UUID) or not isinstance(actor.tenant_id, UUID)
                or not isinstance(resource, UsageResource)
                or type(trigger_code) is not str or trigger_code not in TRIGGERS
                or trace_id is not None and (
                    type(trace_id) is not str or not trace_id.strip() or len(trace_id) > 255
                )
            ):
                raise UsageValidationError("Usage admission input is invalid.")

            with self.session.no_autoflush:
                fresh = await self._fresh_actor(actor, transaction)
                barrier = await self.serializer.lock_member(
                    tenant_id=fresh.tenant_id, user_id=fresh.user_id,
                )
                self._check(transaction)
                if (
                    not isinstance(barrier, PlatformMembershipSerializationReceipt)
                    or (barrier.tenant_id, barrier.user_id) != (fresh.tenant_id, fresh.user_id)
                    or barrier.transaction is not transaction
                ):
                    raise UsageProtocolError("Membership serialization receipt differs.")
                fresh = await self._fresh_actor(actor, transaction)
                await self._module_gate(fresh, transaction)
                scope = await self.repository.lock_scope(
                    tenant_id=fresh.tenant_id, module_code="CONSTRUCTION",
                )
                self._check(transaction)
                if scope.transaction is not transaction:
                    raise UsageProtocolError("Usage transaction differs.")

                authority = await self.domain_adapter.authorize_usage(
                    actor=fresh, resource=resource, trigger_code=trigger_code,
                    transaction=transaction, as_of=self._now(),
                )
                self._check(transaction)
                authority = self._authority(
                    authority, actor=fresh, resource=resource,
                    trigger=trigger_code, transaction=transaction,
                )
                previous = await self.repository.find_existing(
                    scope, unit_type=authority.unit_type, unit_id=authority.unit_id,
                )
                self._check(transaction)
                if previous is not None:
                    if (
                        not isinstance(previous, ModuleUsageRecord)
                        or (previous.tenant_id, previous.module_code,
                            previous.unit_type, previous.unit_id) != (
                            fresh.tenant_id, "CONSTRUCTION",
                            authority.unit_type, authority.unit_id,
                        )
                    ):
                        raise UsageProtocolError("Previous usage context differs.")

                admission = _UsageAdmission(
                    self, fresh, resource, trigger_code, authority,
                    scope, previous, trace_id,
                )
                self._admission = admission
                await self._revalidate(admission, phase="ADMISSION", audit_event_id=None)

                yield admission

                self._check(transaction)
                if admission.requires_record:
                    raise UsageProtocolError("The new billing unit has not been recorded.")
                await self._revalidate(
                    admission, phase="FINALIZE",
                    audit_event_id=admission._usage.audit_event_id
                    if admission._previous is None else None,
                )
                self._check(transaction)
                admission._successful = True
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise UsageOperationError("Usage transaction rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, UsageAdmissionError):
                raise
            if isinstance(error, ApiIdentityAccessError):
                raise UsageAuthorizationDenied("Current organization identity is unavailable.") from None
            raise UsageOperationError("Usage admission failed.") from None
        finally:
            if admission is not None:
                admission._active = False
            self._admission = None
            try:
                if listener_installed:
                    event.remove(self.sync_session, "before_commit", deny_commit)
            finally:
                if self.sync_session.info.get(GUARD_KEY) is token:
                    self.sync_session.info.pop(GUARD_KEY)


def build_platform_construction_usage_service(
    session, *, domain_adapter, now_provider=None, grace_period_seconds=0,
):
    """No default adapter; no connections opened and no routes activated."""
    from database.repositories.platform_module_usage import PlatformModuleUsageRepository
    from database.repositories.platform_membership_serialization import (
        PlatformMembershipSerializationRepository,
    )
    from database.repositories.white_label import WhiteLabelRepository
    from services.api_identity import ApiIdentityService
    return PlatformModuleUsageAdmissionService(
        session=session,
        repository=PlatformModuleUsageRepository(session),
        identity=ApiIdentityService(session),
        modules=WhiteLabelRepository(session),
        serializer=PlatformMembershipSerializationRepository(session),
        domain_adapter=domain_adapter,
        now_provider=now_provider,
        grace_period_seconds=grace_period_seconds,
    )


build_platform_construction_free_usage_service = build_platform_construction_usage_service

# CON_B009_ATOMIC_USAGE_V1
