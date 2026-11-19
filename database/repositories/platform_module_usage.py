"""Locked storage primitives for the initial Construction FREE pool.

No authentication, domain-root resolution, audit creation or commit is supplied
here. A trusted Platform workflow must perform those checks in this transaction.
FREE debits and UNLIMITED events share the same immutable ledger.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, text

from database.models import (
    EventLog, Tenant, PlatformModuleEntitlement, PlatformModuleUsage,
    PlatformSubscriptionPlan,
)

from database.repositories.platform_module_entitlements import effective_non_free_window

UNIT_TYPES = frozenset(("ROOT_ESTIMATE", "CHANGE_ORDER"))
TRIGGERS = frozenset((
    "ESTIMATE_SUBMIT", "OFFER_CREATE", "OFFER_PUBLISH", "CLIENT_EXPORT",
))
POOL_STATUSES = frozenset((
    "FREE", "ACTIVE", "GRACE_PERIOD", "EXPIRED", "SUSPENDED", "CANCELLED",
))
MAX_INTEGER = 2**63 - 1


class ModuleUsageStorageError(RuntimeError):
    pass


class ModuleUsageQuotaExceeded(ModuleUsageStorageError):
    pass


@dataclass(frozen=True)
class ModuleUsageScope:
    tenant_id: UUID
    module_code: str
    transaction: object


@dataclass(frozen=True)
class ModuleUsageFreePoolLock:
    scope: ModuleUsageScope
    id: UUID
    module_id: UUID
    status: str
    valid_from: datetime
    valid_until: datetime | None
    quota_limit: int
    row_version: int
    post_expiry_policy: str


MANUAL_SOURCES = frozenset(("MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL"))
PAID_SOURCES = frozenset(("PAID_OFFLINE", "PAID_AUTOMATIC"))


@dataclass(frozen=True)
class ModuleUsageNonFreeState:
    source_type: str
    status: str
    plan_id: UUID | None
    valid_from: datetime
    valid_until: datetime | None
    row_version: int
    reason: str | None
    post_expiry_policy: str
    quota_mode: str
    quota_limit: int | None


@dataclass(frozen=True)
class _ModuleUsageNonFreeLock:
    scope: ModuleUsageScope
    id: UUID
    module_id: UUID
    state: ModuleUsageNonFreeState
    observed_at: datetime
    grace_period_seconds: int


@dataclass(frozen=True)
class ModuleUsageUnlimitedLock(_ModuleUsageNonFreeLock):
    pass


@dataclass(frozen=True)
class ModuleUsageLimitedLock(_ModuleUsageNonFreeLock):
    pass


@dataclass(frozen=True)
class ModuleUsageRecord:
    id: UUID
    tenant_id: UUID
    module_code: str
    entitlement_id: UUID
    unit_type: str
    unit_id: UUID
    trigger_code: str
    quantity: int
    actor_user_id: UUID
    audit_event_id: UUID
    counted_at: datetime
    trace_id: str | None
    created_at: datetime


def _instant(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise ValueError("A timezone-aware usage instant is required.")
    return value.astimezone(timezone.utc)


def _unit(unit_type, unit_id):
    if type(unit_type) is not str or unit_type not in UNIT_TYPES or not isinstance(unit_id, UUID):
        raise ValueError("A canonical Construction billing unit is required.")


def _trace(value):
    if value is not None and (
        type(value) is not str or not value.strip() or len(value) > 255
    ):
        raise ValueError("Usage trace is invalid.")


class PlatformModuleUsageRepository:
    def __init__(self, session):
        self.session = session
        self.table = PlatformModuleUsage.__table__
        self.entitlement_table = PlatformModuleEntitlement.__table__
        self.tenant_table = Tenant.__table__
        self.audit_table = EventLog.__table__
        self.plan_table = PlatformSubscriptionPlan.__table__
        self._unlimited = None
        self._limited = None
        self._scope = None
        self._pool = None

    def _transaction(self, expected=None):
        transaction = self.session.get_transaction()
        if (
            self.session.in_transaction() is not True
            or transaction is None or transaction.is_active is not True
            or self.session.get_nested_transaction() is not None
            or expected is not None and transaction is not expected
        ):
            raise ModuleUsageStorageError("An unchanged outer transaction is required.")
        return transaction

    async def require_runtime(self):
        transaction = self._transaction()
        if self.session.get_bind().dialect.name != "postgresql":
            raise ModuleUsageStorageError("Usage writes require PostgreSQL.")
        result = await self.session.execute(text(
            "SELECT current_setting('transaction_read_only') AS read_only, "
            "current_setting('transaction_isolation') AS isolation"
        ).execution_options(autoflush=False))
        settings = result.mappings().one()
        self._transaction(transaction)
        if (
            set(settings) != {"read_only", "isolation"}
            or settings["read_only"] != "off"
            or settings["isolation"] != "read committed"
        ):
            raise ModuleUsageStorageError("Usage writes require read-write READ COMMITTED.")
        return transaction

    def _require_scope(self, scope):
        if not isinstance(scope, ModuleUsageScope) or scope is not self._scope:
            raise ModuleUsageStorageError("Repository-owned usage scope is required.")
        self._transaction(scope.transaction)
        return scope

    def _require_pool(self, pool):
        if not isinstance(pool, ModuleUsageFreePoolLock) or pool is not self._pool:
            raise ModuleUsageStorageError("Repository-owned free-pool lock is required.")
        self._require_scope(pool.scope)
        return pool

    async def lock_scope(self, *, tenant_id, module_code):
        if not isinstance(tenant_id, UUID) or module_code != "CONSTRUCTION":
            raise ValueError("Canonical Construction tenant scope is required.")
        transaction = await self.require_runtime()
        self._scope = self._pool = self._unlimited = self._limited = None
        t = self.tenant_table
        result = await self.session.execute(
            select(t.c.id).where(
                t.c.id == tenant_id, t.c.status == "active",
            ).with_for_update().execution_options(autoflush=False)
        )
        actual = result.scalar_one_or_none()
        self._transaction(transaction)
        if not isinstance(actual, UUID) or actual != tenant_id:
            raise ModuleUsageStorageError("Usage organization is unavailable.")
        self._scope = ModuleUsageScope(tenant_id, module_code, transaction)
        return self._scope

    @staticmethod
    def _record(values):
        fields = ModuleUsageRecord.__dataclass_fields__
        if not isinstance(values, Mapping) or set(values) != set(fields):
            raise ModuleUsageStorageError("Usage record shape differs.")
        row = dict(values)
        if (
            any(not isinstance(row[name], UUID) for name in (
                "id", "tenant_id", "entitlement_id", "unit_id",
                "actor_user_id", "audit_event_id",
            ))
            or row["module_code"] != "CONSTRUCTION"
            or type(row["quantity"]) is not int or row["quantity"] not in (0, 1)
            or type(row["trigger_code"]) is not str
            or row["trigger_code"] not in TRIGGERS
        ):
            raise ModuleUsageStorageError("Usage record is invalid.")
        try:
            _unit(row["unit_type"], row["unit_id"])
            _trace(row["trace_id"])
            row["counted_at"] = _instant(row["counted_at"])
            row["created_at"] = _instant(row["created_at"])
        except ValueError:
            raise ModuleUsageStorageError("Usage record values are invalid.") from None
        return ModuleUsageRecord(**row)

    async def find_existing(self, scope, *, unit_type, unit_id):
        self._require_scope(scope)
        _unit(unit_type, unit_id)
        t = self.table
        result = await self.session.execute(
            select(t).where(
                t.c.tenant_id == scope.tenant_id,
                t.c.module_code == scope.module_code,
                t.c.unit_type == unit_type, t.c.unit_id == unit_id,
            ).execution_options(autoflush=False)
        )
        values = result.mappings().one_or_none()
        self._require_scope(scope)
        if values is None:
            return None
        row = self._record(values)
        if (row.tenant_id, row.module_code, row.unit_type, row.unit_id) != (
            scope.tenant_id, scope.module_code, unit_type, unit_id,
        ):
            raise ModuleUsageStorageError("Usage lookup context differs.")
        return row

    async def lock_initial_free_pool(self, scope):
        self._require_scope(scope)
        self._pool = None
        t = self.entitlement_table
        names = (
            "id", "tenant_id", "module_id", "module_code", "source_type",
            "status", "valid_from", "valid_until", "quota_override", "row_version",
            "post_expiry_policy",
        )
        result = await self.session.execute(
            select(*(t.c[name] for name in names)).where(
                t.c.tenant_id == scope.tenant_id,
                t.c.module_code == scope.module_code,
                t.c.source_type == "FREE",
            ).order_by(t.c.id).limit(2).with_for_update()
            .execution_options(autoflush=False)
        )
        rows = result.mappings().all()
        self._require_scope(scope)
        if not rows:
            return None
        if len(rows) != 1:
            raise ModuleUsageStorageError("Initial free pool is ambiguous.")
        row = rows[0]
        if (
            set(row) != set(names)
            or any(not isinstance(row[name], UUID) for name in ("id", "tenant_id", "module_id"))
            or row["tenant_id"] != scope.tenant_id
            or row["module_code"] != scope.module_code or row["source_type"] != "FREE"
            or type(row["status"]) is not str or row["status"] not in POOL_STATUSES
            or type(row["quota_override"]) is not int or row["quota_override"] != 10
            or type(row["row_version"]) is not int
            or not 1 <= row["row_version"] <= MAX_INTEGER
        ):
            raise ModuleUsageStorageError("Initial free-pool context differs.")
        try:
            start = _instant(row["valid_from"])
            end = None if row["valid_until"] is None else _instant(row["valid_until"])
        except ValueError:
            raise ModuleUsageStorageError("Free-pool period is invalid.") from None
        if end is not None and end <= start:
            raise ModuleUsageStorageError("Free-pool period is invalid.")
        self._pool = ModuleUsageFreePoolLock(
            scope, row["id"], row["module_id"], row["status"],
            start, end, 10, row["row_version"], row["post_expiry_policy"],
        )
        return self._pool

    async def used_quantity(self, pool):
        self._require_pool(pool)
        value = await self._used_quantity(pool.scope, pool.id)
        self._require_pool(pool)
        return value

    async def _used_quantity(self, scope, entitlement_id):
        self._require_scope(scope)
        t = self.table
        result = await self.session.execute(
            select(func.coalesce(func.sum(t.c.quantity), 0)).where(
                t.c.tenant_id == scope.tenant_id,
                t.c.module_code == scope.module_code,
                t.c.entitlement_id == entitlement_id,
            ).execution_options(autoflush=False)
        )
        value = result.scalar_one()
        self._require_scope(scope)
        if type(value) is int and 0 <= value <= MAX_INTEGER:
            return value
        if (
            isinstance(value, Decimal) and value.is_finite()
            and 0 <= value <= MAX_INTEGER
            and value == value.to_integral_value()
        ):
            return int(value)
        raise ModuleUsageStorageError("Usage aggregate is invalid.")

    @staticmethod
    def _event_instant(unit_type, unit_id, trigger_code, actor_user_id,
                       audit_event_id, counted_at, trace_id):
        _unit(unit_type, unit_id)
        _trace(trace_id)
        instant = _instant(counted_at)
        if (
            type(trigger_code) is not str or trigger_code not in TRIGGERS
            or not isinstance(actor_user_id, UUID)
            or not isinstance(audit_event_id, UUID)
        ):
            raise ValueError("Canonical usage and audit context is required.")
        return instant

    async def append(
        self, pool, *, unit_type, unit_id, trigger_code,
        actor_user_id, audit_event_id, counted_at, trace_id=None,
    ):
        """Append one fresh unit. Caller resolves replay before creating audit."""
        self._require_pool(pool)
        instant = self._event_instant(
            unit_type, unit_id, trigger_code, actor_user_id,
            audit_event_id, counted_at, trace_id,
        )
        if (
            pool.status != "FREE" or instant < pool.valid_from
            or pool.valid_until is not None and instant >= pool.valid_until
        ):
            raise ModuleUsageStorageError("Initial free pool is not available.")
        if await self.used_quantity(pool) >= pool.quota_limit:
            raise ModuleUsageQuotaExceeded("Initial organization quota is exhausted.")

        return await self._append_event(
            pool.scope, pool.id, quantity=1, verify=lambda: self._require_pool(pool),
            unit_type=unit_type, unit_id=unit_id, trigger_code=trigger_code,
            actor_user_id=actor_user_id, audit_event_id=audit_event_id,
            counted_at=instant, trace_id=trace_id,
        )

    async def _append_event(
        self, scope, entitlement_id, *, quantity, verify, unit_type, unit_id,
        trigger_code, actor_user_id, audit_event_id, counted_at, trace_id,
    ):
        instant = counted_at
        a = self.audit_table
        audit = await self.session.execute(
            select(a.c.id).where(
                a.c.id == audit_event_id,
                a.c.tenant_id == scope.tenant_id,
                a.c.user_id == actor_user_id,
            ).with_for_update(read=True).execution_options(autoflush=False)
        )
        if audit.scalar_one_or_none() != audit_event_id:
            raise ModuleUsageStorageError("Correlated tenant/user audit is unavailable.")
        verify()

        identifier = uuid4()
        t = self.table
        result = await self.session.execute(
            insert(t).values(
                id=identifier, tenant_id=scope.tenant_id,
                module_code=scope.module_code, entitlement_id=entitlement_id,
                unit_type=unit_type, unit_id=unit_id, trigger_code=trigger_code,
                quantity=quantity, actor_user_id=actor_user_id,
                audit_event_id=audit_event_id, counted_at=instant,
                trace_id=trace_id, created_at=instant,
            ).returning(*t.c)
        )
        row = self._record(result.mappings().one())
        verify()
        if (
            row.id != identifier or row.tenant_id != scope.tenant_id
            or row.module_code != scope.module_code or row.entitlement_id != entitlement_id
            or row.unit_type != unit_type or row.unit_id != unit_id
            or row.trigger_code != trigger_code or row.actor_user_id != actor_user_id
            or row.quantity != quantity
            or row.audit_event_id != audit_event_id or row.counted_at != instant
            or row.created_at != instant or row.trace_id != trace_id
        ):
            raise ModuleUsageStorageError("Inserted usage context differs.")
        return row

    async def _non_free_state(self, scope, *, entitlement_id, module_id):
        self._require_scope(scope)
        t = self.entitlement_table
        row = (await self.session.execute(
            select(t.c.id, t.c.source_type, t.c.status, t.c.plan_id,
                   t.c.valid_from, t.c.valid_until, t.c.quota_override,
                   t.c.row_version, t.c.reason, t.c.post_expiry_policy).where(
                t.c.id == entitlement_id,
                t.c.tenant_id == scope.tenant_id,
                t.c.module_code == scope.module_code,
                t.c.module_id == module_id,
            ).with_for_update(of=t).execution_options(autoflush=False)
        )).mappings().one_or_none()
        self._require_scope(scope)
        if (
            row is None or row["id"] != entitlement_id
            or row["source_type"] not in MANUAL_SOURCES | PAID_SOURCES
            or row["status"] not in POOL_STATUSES - {"FREE"}
            or row["post_expiry_policy"] not in (
                "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
            )
            or type(row["row_version"]) is not int
            or not 1 <= row["row_version"] <= MAX_INTEGER
        ):
            raise ModuleUsageStorageError("Selected non-FREE right is unavailable.")

        plan_id = row["plan_id"]
        override = row["quota_override"]
        plan = None
        if plan_id is not None:
            if not isinstance(plan_id, UUID):
                raise ModuleUsageStorageError("Invalid plan reference.")
            p = self.plan_table
            plan = (await self.session.execute(
                select(p.c.quota_mode, p.c.quota_limit).where(
                    p.c.id == plan_id, p.c.module_code == scope.module_code,
                ).with_for_update(read=True, of=p).execution_options(autoflush=False)
            )).one_or_none()
            self._require_scope(scope)
            if plan is None:
                raise ModuleUsageStorageError("Referenced plan is unavailable.")
            mode, limit = plan
            if not (
                mode == "UNLIMITED" and limit is None
                or mode == "LIMITED" and type(limit) is int and 0 <= limit <= MAX_INTEGER
            ):
                raise ModuleUsageStorageError("Referenced plan quota is invalid.")

        if override is not None:
            if type(override) is not int or not 0 <= override <= MAX_INTEGER:
                raise ModuleUsageStorageError("Explicit entitlement quota is invalid.")
            mode, limit = "LIMITED", override
        elif plan is None:
            reason = row["reason"]
            if (
                row["source_type"] not in MANUAL_SOURCES
                or not isinstance(reason, str) or not reason.strip()
                or len(reason) > 4000
            ):
                raise ModuleUsageStorageError("Explicit manual UNLIMITED right required.")
            mode, limit = "UNLIMITED", None

        fields = dict(row)
        fields.pop("id")
        fields.pop("quota_override")
        start = _instant(fields["valid_from"])
        end = fields["valid_until"]
        if end is not None:
            end = _instant(end)
            if end <= start:
                raise ModuleUsageStorageError("Entitlement period is invalid.")
        fields.update(valid_from=start, valid_until=end, quota_mode=mode, quota_limit=limit)
        return ModuleUsageNonFreeState(**fields)

    async def _unlimited_state(self, scope, *, entitlement_id, module_id):
        state = await self._non_free_state(
            scope, entitlement_id=entitlement_id, module_id=module_id,
        )
        if state.quota_mode != "UNLIMITED":
            raise ModuleUsageStorageError("Selected right is not UNLIMITED.")
        return state

    async def read_governing_non_free_usage(self, scope, *, module_id, as_of, grace_period_seconds):
        """Read the applicable non-FREE right while holding the tenant usage lock."""
        self._require_scope(scope)
        if not isinstance(module_id, UUID):
            raise ValueError("A canonical module identifier is required.")
        if type(grace_period_seconds) is not int or grace_period_seconds < 0:
            raise ValueError("Explicit nonnegative grace duration required.")
        now = _instant(as_of)
        try:
            floor = now - timedelta(seconds=grace_period_seconds)
        except OverflowError:
            raise ValueError("Grace boundary is outside the supported range.") from None

        t = self.entitlement_table
        base = select(t.c.id, t.c.module_id, t.c.valid_from).where(
            t.c.tenant_id == scope.tenant_id,
            t.c.module_code == scope.module_code,
            t.c.source_type != "FREE",
        )

        async def candidates(statement):
            result = await self.session.execute(
                statement.limit(2).with_for_update(of=t)
                .execution_options(autoflush=False)
            )
            self._require_scope(scope)
            rows = result.mappings().all()
            if any(row["module_id"] != module_id or not isinstance(row["id"], UUID)
                   for row in rows):
                raise ModuleUsageStorageError("Non-FREE entitlement scope differs.")
            return rows

        started = t.c.valid_from <= now
        rows = await candidates(base.where(
            effective_non_free_window(t, as_of=now, grace_floor=floor),
        ).order_by(t.c.valid_from.desc(), t.c.id))
        if len(rows) > 1:
            raise ModuleUsageStorageError("Multiple effective non-FREE entitlements.")
        if not rows:
            rows = await candidates(
                base.where(started).order_by(t.c.valid_from.desc(), t.c.id)
            )
            if not rows:
                rows = await candidates(
                    base.where(t.c.valid_from > now).order_by(t.c.valid_from, t.c.id)
                )
            if len(rows) > 1 and rows[0]["valid_from"] == rows[1]["valid_from"]:
                raise ModuleUsageStorageError("Non-FREE entitlement history is ambiguous.")
        if not rows:
            return None

        identifier = rows[0]["id"]
        state, used = await self.read_non_free_usage(
            scope, entitlement_id=identifier, module_id=module_id,
        )
        return identifier, state, used

    async def read_non_free_usage(self, scope, *, entitlement_id, module_id):
        """Return the selected right's locked state and exact usage sum."""
        self._require_scope(scope)
        if not isinstance(entitlement_id, UUID) or not isinstance(module_id, UUID):
            raise ValueError("Explicit entitlement and module identifiers required.")
        state = await self._non_free_state(
            scope, entitlement_id=entitlement_id, module_id=module_id,
        )
        return state, await self._used_quantity(scope, entitlement_id)

    @staticmethod
    def _check_non_free_period(state, now, grace):
        try:
            start = _instant(state.valid_from)
            end = None if state.valid_until is None else _instant(state.valid_until)
            upper = None if end is None else end + timedelta(seconds=grace)
        except (ValueError, OverflowError):
            raise ModuleUsageStorageError("Non-FREE period is invalid.") from None
        if (
            state.status not in ("ACTIVE", "GRACE_PERIOD")
            or now < start or end is not None and end <= start
            or upper is not None and now >= upper
        ):
            raise ModuleUsageStorageError("Non-FREE period is unavailable.")

    async def lock_unlimited(
        self, scope, *, entitlement_id, module_id, as_of, grace_period_seconds,
    ):
        self._require_scope(scope)
        self._unlimited = None
        if (
            not isinstance(entitlement_id, UUID) or not isinstance(module_id, UUID)
            or type(grace_period_seconds) is not int or grace_period_seconds < 0
        ):
            raise ValueError("Explicit UNLIMITED context required.")
        now = _instant(as_of)
        timedelta(seconds=grace_period_seconds)
        state = await self._unlimited_state(
            scope, entitlement_id=entitlement_id, module_id=module_id,
        )
        self._check_non_free_period(state, now, grace_period_seconds)
        self._unlimited = ModuleUsageUnlimitedLock(
            scope, entitlement_id, module_id, state, now, grace_period_seconds,
        )
        return self._unlimited

    def _require_unlimited(self, lock):
        if type(lock) is not ModuleUsageUnlimitedLock or lock is not self._unlimited:
            raise ModuleUsageStorageError("Repository-owned UNLIMITED lock required.")
        self._require_scope(lock.scope)

    async def append_unlimited(
        self, lock, *, unit_type, unit_id, trigger_code,
        actor_user_id, audit_event_id, counted_at, trace_id=None,
    ):
        """Record one unit with zero debit. The caller selects the governing right."""
        self._require_unlimited(lock)
        now = self._event_instant(
            unit_type, unit_id, trigger_code, actor_user_id,
            audit_event_id, counted_at, trace_id,
        )
        if now < lock.observed_at:
            raise ValueError("Usage instant precedes the entitlement observation.")

        async def revalidate():
            current = await self._unlimited_state(
                lock.scope, entitlement_id=lock.id, module_id=lock.module_id,
            )
            self._require_unlimited(lock)
            if current != lock.state:
                raise ModuleUsageStorageError("Locked UNLIMITED right changed.")
            self._check_non_free_period(current, now, lock.grace_period_seconds)

        await revalidate()
        row = await self._append_event(
            lock.scope, lock.id, quantity=0, verify=lambda: self._require_unlimited(lock),
            unit_type=unit_type, unit_id=unit_id, trigger_code=trigger_code,
            actor_user_id=actor_user_id, audit_event_id=audit_event_id,
            counted_at=now, trace_id=trace_id,
        )
        await revalidate()
        return row


    async def lock_limited(
        self, scope, *, entitlement_id, module_id, as_of, grace_period_seconds,
    ):
        self._require_scope(scope)
        self._limited = None
        if type(grace_period_seconds) is not int or grace_period_seconds < 0:
            raise ValueError("Explicit nonnegative grace duration required.")
        timedelta(seconds=grace_period_seconds)
        now = _instant(as_of)
        if not isinstance(entitlement_id, UUID) or not isinstance(module_id, UUID):
            raise ValueError("Explicit entitlement and module identifiers required.")
        state = await self._non_free_state(
            scope, entitlement_id=entitlement_id, module_id=module_id,
        )
        if state.quota_mode != "LIMITED":
            raise ModuleUsageStorageError("Selected right is not LIMITED.")
        self._check_non_free_period(state, now, grace_period_seconds)
        self._limited = ModuleUsageLimitedLock(
            scope, entitlement_id, module_id, state, now, grace_period_seconds,
        )
        return self._limited

    def _require_limited(self, lock):
        if type(lock) is not ModuleUsageLimitedLock or lock is not self._limited:
            raise ModuleUsageStorageError("Repository-owned LIMITED lock required.")
        self._require_scope(lock.scope)

    async def append_limited(
        self, lock, *, unit_type, unit_id, trigger_code,
        actor_user_id, audit_event_id, counted_at, trace_id=None,
    ):
        self._require_limited(lock)
        now = self._event_instant(
            unit_type, unit_id, trigger_code, actor_user_id,
            audit_event_id, counted_at, trace_id,
        )
        if now < lock.observed_at:
            raise ValueError("Usage instant precedes the entitlement observation.")

        async def revalidate():
            current = await self._non_free_state(
                lock.scope, entitlement_id=lock.id, module_id=lock.module_id,
            )
            self._require_limited(lock)
            if current != lock.state:
                raise ModuleUsageStorageError("Locked LIMITED right changed.")
            self._check_non_free_period(current, now, lock.grace_period_seconds)

        await revalidate()
        used = await self._used_quantity(lock.scope, lock.id)
        self._require_limited(lock)
        if used >= lock.state.quota_limit:
            raise ModuleUsageQuotaExceeded("Selected entitlement quota is exhausted.")

        row = await self._append_event(
            lock.scope, lock.id, quantity=1, verify=lambda: self._require_limited(lock),
            unit_type=unit_type, unit_id=unit_id, trigger_code=trigger_code,
            actor_user_id=actor_user_id, audit_event_id=audit_event_id,
            counted_at=now, trace_id=trace_id,
        )
        await revalidate()
        return row


# CON_B009_UNLIMITED_LEDGER_V1
# CON_B009_LIMITED_LEDGER_V1
