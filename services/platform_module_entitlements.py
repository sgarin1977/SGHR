"""Authorized entitlement inspection using canonical Platform module storage.

Stored status and nullable quota_override are returned without inventing an
effective entitlement, a free allocation or an unlimited quota. This read
result is not an authorization receipt for a billable mutation.
"""
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from uuid import UUID

from services.api_identity import ApiActorContext, ApiIdentityAccessError

MAX_VERSION = 2**63 - 1
STATUSES = frozenset((
    "FREE", "ACTIVE", "GRACE_PERIOD", "EXPIRED", "SUSPENDED", "CANCELLED",
))
SOURCES = frozenset((
    "FREE", "MANUAL_FREE", "BARTER", "PARTNER", "PROMO",
    "PAID_OFFLINE", "PAID_AUTOMATIC", "INTERNAL",
))
EXPIRY_POLICIES = frozenset((
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
))


class EntitlementReadValidationError(ValueError):
    pass


class EntitlementReadDenied(Exception):
    pass


class EntitlementReadOperationError(Exception):
    pass


@dataclass(frozen=True)
class PlatformModuleBinding:
    module_code: str
    suite_code: str
    registry_module_code: str

    def __post_init__(self):
        patterns = (
            (self.module_code, r"[A-Z][A-Z0-9_]{0,63}"),
            (self.suite_code, r"[a-z][a-z0-9_]*"),
            (self.registry_module_code, r"[a-z][a-z0-9_]*([.][a-z][a-z0-9_]*)*"),
        )
        if any(type(value) is not str or re.fullmatch(pattern, value) is None
               for value, pattern in patterns):
            raise ValueError("Canonical Platform module binding required.")


@dataclass(frozen=True)
class PlatformModuleEntitlementState:
    id: UUID
    tenant_id: UUID
    module_id: UUID
    module_code: str
    plan_id: UUID | None
    status: str
    source_type: str
    valid_from: datetime
    valid_until: datetime | None
    quota_override: int | None
    post_expiry_policy: str
    created_by_user_id: UUID
    reason: str | None
    notes: str | None
    row_version: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PlatformModuleEntitlementPage:
    tenant_id: UUID
    user_id: UUID
    module_code: str
    module_id: UUID
    suite_enabled: bool
    core_enabled: bool
    observed_at: datetime
    items: tuple[PlatformModuleEntitlementState, ...]
    next_after_id: UUID | None

    @property
    def module_enabled(self):
        return self.suite_enabled and self.core_enabled


def _state(row, *, actor, binding, module_id):
    fields = PlatformModuleEntitlementState.__dataclass_fields__
    if not isinstance(row, Mapping) or set(row) != set(fields) | {"plan_module_code"}:
        raise EntitlementReadOperationError("Entitlement record shape differs.")
    if (
        any(not isinstance(row[name], UUID) for name in (
            "id", "tenant_id", "module_id", "created_by_user_id",
        ))
        or row["tenant_id"] != actor.tenant_id
        or row["module_id"] != module_id
        or row["module_code"] != binding.module_code
        or row["plan_id"] is not None and (
            not isinstance(row["plan_id"], UUID)
            or row["plan_module_code"] != binding.module_code
        )
        or row["plan_id"] is None and row["plan_module_code"] is not None
        or type(row["status"]) is not str or row["status"] not in STATUSES
        or type(row["source_type"]) is not str or row["source_type"] not in SOURCES
        or type(row["post_expiry_policy"]) is not str
        or row["post_expiry_policy"] not in EXPIRY_POLICIES
        or row["module_code"] == "CONSTRUCTION"
        and row["source_type"] == "FREE" and row["quota_override"] != 10
        or type(row["row_version"]) is not int
        or not 1 <= row["row_version"] <= MAX_VERSION
        or row["quota_override"] is not None and (
            type(row["quota_override"]) is not int
            or not 0 <= row["quota_override"] <= MAX_VERSION
        )
    ):
        raise EntitlementReadOperationError("Entitlement record context differs.")
    for name in ("reason", "notes"):
        value = row[name]
        if value is not None and (
            type(value) is not str or len(value) > 4000
            or name == "reason" and not value.strip()
        ):
            raise EntitlementReadOperationError("Entitlement text is invalid.")
    values = {name: row[name] for name in fields}
    for name in ("valid_from", "valid_until", "created_at", "updated_at"):
        value = values[name]
        if name == "valid_until" and value is None:
            continue
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None or value.utcoffset() is None
        ):
            raise EntitlementReadOperationError("Entitlement timestamp is invalid.")
        values[name] = value.astimezone(timezone.utc)
    if (
        values["valid_until"] is not None
        and values["valid_until"] <= values["valid_from"]
        or values["updated_at"] < values["created_at"]
    ):
        raise EntitlementReadOperationError("Entitlement period is invalid.")
    return PlatformModuleEntitlementState(**values)


class PlatformModuleEntitlementReader:
    def __init__(
        self, *, session, repository, identity, authorizer,
        module_repository, binding, now_provider=None,
    ):
        if (
            session is None
            or not isinstance(binding, PlatformModuleBinding)
            or any(getattr(value, "session", None) is not session for value in (
                repository, identity, authorizer, module_repository,
            ))
            or not callable(getattr(authorizer, "require_catalog_read", None))
            or now_provider is not None and not callable(now_provider)
        ):
            raise ValueError("A shared-session Platform read policy is required.")
        self.session = session
        self.repository = repository
        self.identity = identity
        self.authorizer = authorizer
        self.module_repository = module_repository
        self.binding = binding
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    def _same(self, transaction):
        if (
            self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or any(bool(getattr(self.session, name)) for name in ("new", "dirty", "deleted"))
        ):
            raise EntitlementReadOperationError("Entitlement read transaction changed.")

    async def _authorize(self, actor):
        self.session.expire_all()
        fresh = await self.identity.require_actor(
            user_id=actor.user_id, tenant_id=actor.tenant_id,
        )
        if (
            not isinstance(fresh, ApiActorContext) or fresh.status != "active"
            or (fresh.user_id, fresh.tenant_id) != (actor.user_id, actor.tenant_id)
        ):
            raise EntitlementReadDenied("Entitlement read is unavailable.")
        allowed = await self.authorizer.require_catalog_read(
            actor=fresh, module_code=self.binding.module_code,
        )
        if allowed is not True:
            raise EntitlementReadDenied("Subscription-read permission is required.")

    @asynccontextmanager
    async def _read(self, actor):
        if (
            not isinstance(actor, ApiActorContext) or actor.status != "active"
            or not isinstance(actor.user_id, UUID)
            or not isinstance(actor.tenant_id, UUID)
        ):
            raise EntitlementReadDenied("Entitlement read is unavailable.")
        transaction = self.session.get_transaction()
        if transaction is None:
            raise EntitlementReadOperationError("An active outer transaction is required.")
        self._same(transaction)
        try:
            with self.session.no_autoflush:
                await self._authorize(actor)
                self._same(transaction)
                yield transaction
                self._same(transaction)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise EntitlementReadOperationError("Entitlement rollback failed.") from None
            if isinstance(error, ApiIdentityAccessError):
                raise EntitlementReadDenied("Entitlement read is unavailable.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                EntitlementReadDenied, EntitlementReadOperationError,
            )):
                raise
            raise EntitlementReadOperationError("Entitlement read failed.") from None

    async def read_for_actor(self, *, actor, module_code, after_id=None, limit=20):
        if (
            type(module_code) is not str
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", module_code) is None
            or after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 100
        ):
            raise EntitlementReadValidationError("Invalid entitlement page.")
        if module_code != self.binding.module_code:
            raise EntitlementReadDenied("Module read policy is unavailable.")

        async with self._read(actor) as transaction:
            registration = await self.repository.registration(
                suite_code=self.binding.suite_code,
                registry_module_code=self.binding.registry_module_code,
            )
            self._same(transaction)
            if (
                not isinstance(registration, Mapping)
                or set(registration) != {
                    "module_id", "registry_module_code",
                    "suite_id", "suite_code", "suite_module_id",
                }
                or any(not isinstance(registration[name], UUID) for name in (
                    "module_id", "suite_id", "suite_module_id",
                ))
                or registration["registry_module_code"] != self.binding.registry_module_code
                or registration["suite_code"] != self.binding.suite_code
            ):
                raise EntitlementReadOperationError("Canonical module registration differs.")
            module_id = registration["module_id"]

            rows = await self.repository.list_for_module(
                tenant_id=actor.tenant_id, module_code=module_code,
                after_id=after_id, limit=limit + 1,
            )
            self._same(transaction)
            if not isinstance(rows, (list, tuple)) or len(rows) > limit + 1:
                raise EntitlementReadOperationError("Entitlement page differs.")
            items = tuple(_state(
                row, actor=actor, binding=self.binding, module_id=module_id,
            ) for row in rows)
            ids = [item.id for item in items]
            if ids != sorted(set(ids)) or (
                after_id is not None and any(value <= after_id for value in ids)
            ):
                raise EntitlementReadOperationError("Entitlement page order differs.")

            observed_at = self.now_provider()
            if (
                not isinstance(observed_at, datetime)
                or observed_at.tzinfo is None or observed_at.utcoffset() is None
            ):
                raise EntitlementReadOperationError("Module observation clock is invalid.")
            observed_at = observed_at.astimezone(timezone.utc)
            suite_enabled = await self.module_repository.is_suite_enabled(
                tenant_id=actor.tenant_id, suite_code=self.binding.suite_code,
                now=observed_at,
            )
            self._same(transaction)
            core_enabled = await self.module_repository.is_module_enabled(
                tenant_id=actor.tenant_id, module_code=self.binding.registry_module_code,
                now=observed_at,
            )
            self._same(transaction)
            if type(suite_enabled) is not bool or type(core_enabled) is not bool:
                raise EntitlementReadOperationError("Module flags are invalid.")
            await self._authorize(actor)
            self._same(transaction)

            visible = items[:limit]
            return PlatformModuleEntitlementPage(
                actor.tenant_id, actor.user_id, module_code, module_id,
                suite_enabled, core_enabled, observed_at, visible,
                visible[-1].id if len(items) > limit else None,
            )


    # CON_B005_AUTHORIZED_INITIAL_FREE_USAGE_READ_V1
    async def read_initial_free_usage_for_actor(self, *, actor, module_code):
        if (
            type(module_code) is not str
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", module_code) is None
        ):
            raise EntitlementReadValidationError("Invalid usage module.")
        if module_code != "CONSTRUCTION" or module_code != self.binding.module_code:
            raise EntitlementReadDenied("Initial free-usage policy is unavailable.")

        async with self._read(actor) as transaction:
            registration = await self.repository.registration(
                suite_code=self.binding.suite_code,
                registry_module_code=self.binding.registry_module_code,
            )
            self._same(transaction)
            if (
                not isinstance(registration, Mapping)
                or set(registration) != {
                    "module_id", "registry_module_code",
                    "suite_id", "suite_code", "suite_module_id",
                }
                or any(not isinstance(registration[name], UUID) for name in (
                    "module_id", "suite_id", "suite_module_id",
                ))
                or registration["registry_module_code"] != self.binding.registry_module_code
                or registration["suite_code"] != self.binding.suite_code
            ):
                raise EntitlementReadOperationError("Canonical module registration differs.")
            module_id = registration["module_id"]

            rows = await self.repository.lookup_initial_free_usage(
                tenant_id=actor.tenant_id, module_code=module_code,
            )
            self._same(transaction)
            if not isinstance(rows, (list, tuple)) or len(rows) > 1:
                raise EntitlementReadOperationError("Initial free pool is ambiguous.")

            counter = None
            if rows:
                values = rows[0]
                fields = set(PlatformModuleEntitlementState.__dataclass_fields__)
                if (
                    not isinstance(values, Mapping)
                    or set(values) != fields | {"plan_module_code", "used_quantity"}
                ):
                    raise EntitlementReadOperationError("Initial free-usage shape differs.")
                values = dict(values)
                used = _initial_free_usage_integer(values.pop("used_quantity"))
                state = _state(
                    values, actor=actor, binding=self.binding, module_id=module_id,
                )
                if state.source_type != "FREE" or state.quota_override != 10:
                    raise EntitlementReadOperationError("Initial free-pool quota differs.")
                counter = PlatformInitialFreeUsageCounter(
                    entitlement_id=state.id, row_version=state.row_version,
                    used=used, limit=10, remaining=10 - used,
                )

            await self._authorize(actor)
            self._same(transaction)
            return PlatformInitialFreeUsageRead(
                tenant_id=actor.tenant_id, user_id=actor.user_id,
                module_code=module_code, module_id=module_id, counter=counter,
            )


    async def read_effective_usage_for_actor(self, *, actor, page, grace_period_seconds):
        from services.platform_entitlement_usage import read_effective_usage
        return await read_effective_usage(
            self, actor=actor, page=page, grace_period_seconds=grace_period_seconds,
        )

    # CON_B009_ENTITLEMENT_USAGE_READ_V1
    async def read_usage_for_actor(self, *, actor, module_code, entitlement_id):
        from services.platform_entitlement_usage import PlatformEntitlementUsageReader
        return await PlatformEntitlementUsageReader(reader=self).read_for_actor(
            actor=actor, module_code=module_code, entitlement_id=entitlement_id,
        )



def build_platform_module_entitlement_reader(session, *, binding, authorizer):
    from database.repositories.platform_module_entitlements import (
        PlatformModuleEntitlementRepository,
    )
    from database.repositories.white_label import WhiteLabelRepository
    from services.api_identity import ApiIdentityService
    return PlatformModuleEntitlementReader(
        session=session,
        repository=PlatformModuleEntitlementRepository(session),
        identity=ApiIdentityService(session),
        authorizer=authorizer,
        module_repository=WhiteLabelRepository(session),
        binding=binding,
    )


# CON_B005_INITIAL_FREE_USAGE_READ_MODELS_V1
@dataclass(frozen=True)
class PlatformInitialFreeUsageCounter:
    entitlement_id: UUID
    row_version: int
    used: int
    limit: int
    remaining: int


@dataclass(frozen=True)
class PlatformInitialFreeUsageRead:
    tenant_id: UUID
    user_id: UUID
    module_code: str
    module_id: UUID
    counter: PlatformInitialFreeUsageCounter | None


def _initial_free_usage_integer(value):
    from decimal import Decimal
    if type(value) is int and 0 <= value <= 10:
        return value
    if (
        isinstance(value, Decimal) and value.is_finite()
        and 0 <= value <= 10 and value == value.to_integral_value()
    ):
        return int(value)
    raise EntitlementReadOperationError("Initial free-usage aggregate is inconsistent.")
