"""Authorized inspection of one entitlement's period and organization usage.

This result is not a billing admission or an effective-access selection.
Existing lifecycle, module, permission and mutation guards remain separate.
"""
# CON_B009_ENTITLEMENT_USAGE_READ_V1
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re
from uuid import UUID

from services.platform_entitlement_limits import (
    EntitlementLimitsAssessment, assess_entitlement_limits,
    validate_entitlement_quota,
)
from services.platform_manual_module_access import MANUAL_SOURCES
from services.platform_module_entitlements import (
    PlatformModuleEntitlementPage, PlatformModuleEntitlementReader,
    PlatformModuleEntitlementState, PlatformInitialFreeUsageCounter,
    PlatformInitialFreeUsageRead, EntitlementReadValidationError,
    EntitlementReadDenied, EntitlementReadOperationError, _state,
)
from services.platform_entitlement_resolution import (
    EntitlementBillingFact, EntitlementResolutionError, resolve_construction_entitlement,
)


@dataclass(frozen=True)
class PlatformEffectiveUsageRead:
    initial_free_usage: PlatformInitialFreeUsageRead
    as_of: datetime
    state: str
    reason: str
    entitlement_id: UUID | None = None
    plan_id: UUID | None = None
    valid_until: datetime | None = None
    quota_mode: str | None = None
    used: int | None = None
    limit: int | None = None
    remaining: int | None = None


def _billing_candidate(row, *, actor, binding, module_id):
    fields = set(PlatformModuleEntitlementState.__dataclass_fields__)
    if not isinstance(row, Mapping) or set(row) != fields | {
        "plan_module_code", "plan_quota_mode", "plan_quota_limit",
        "used_quantity", "billing_priority",
    }:
        raise EntitlementReadOperationError("Billing candidate shape differs.")
    values = dict(row)
    rank = values.pop("billing_priority")
    used = _quantity(values.pop("used_quantity"))
    plan_mode = values.pop("plan_quota_mode")
    plan_limit = values.pop("plan_quota_limit")
    state = _state(values, actor=actor, binding=binding, module_id=module_id)
    if (
        type(rank) is not int or rank not in (0, 1, 2, 3)
        or (rank == 0) != (state.source_type == "FREE")
        or rank == 0 and state.plan_id is not None
    ):
        raise EntitlementReadOperationError("Billing candidate scope differs.")
    mode, limit = _quota(state, plan_mode=plan_mode, plan_limit=plan_limit)
    fact = EntitlementBillingFact(
        id=state.id, tenant_id=state.tenant_id, module_id=state.module_id,
        module_code=state.module_code, source_type=state.source_type,
        status=state.status, row_version=state.row_version, valid_from=state.valid_from,
        valid_until=state.valid_until, quota_mode=mode, quota_limit=limit,
        used_quantity=used, post_expiry_policy=state.post_expiry_policy,
    )
    return rank, state, fact


async def read_effective_usage(reader, *, actor, page, grace_period_seconds):
    if (
        not isinstance(page, PlatformModuleEntitlementPage)
        or page.module_code != "CONSTRUCTION" or page.module_code != reader.binding.module_code
        or (page.tenant_id, page.user_id) != (actor.tenant_id, actor.user_id)
        or not isinstance(page.module_id, UUID)
    ):
        raise EntitlementReadOperationError("Effective usage context differs.")

    async with reader._read(actor) as transaction:
        rows = await reader.repository.lookup_effective_usage_candidates(
            tenant_id=actor.tenant_id, module_code=page.module_code,
            as_of=page.observed_at, grace_period_seconds=grace_period_seconds,
        )
        reader._same(transaction)
        await reader._authorize(actor)
        reader._same(transaction)

        if not isinstance(rows, (list, tuple)) or len(rows) > 4:
            raise EntitlementReadOperationError("Effective usage result differs.")
        candidates = [_billing_candidate(
            row, actor=actor, binding=reader.binding, module_id=page.module_id,
        ) for row in rows]
        free = [fact for rank, _, fact in candidates if rank == 0]
        non_free = [(rank, fact) for rank, _, fact in candidates if rank != 0]
        if len(free) > 1 or len(non_free) > 2:
            raise EntitlementReadOperationError("Effective usage candidates differ.")

        pool = free[0] if free else None
        counter = None
        if pool is not None:
            if pool.used_quantity > 10:
                raise EntitlementReadOperationError("Initial free-usage aggregate is inconsistent.")
            counter = PlatformInitialFreeUsageCounter(
                pool.id, pool.row_version, pool.used_quantity, 10, 10 - pool.used_quantity,
            )
        initial = PlatformInitialFreeUsageRead(
            actor.tenant_id, actor.user_id, page.module_code, page.module_id, counter,
        )
        if not page.module_enabled:
            return PlatformEffectiveUsageRead(initial, page.observed_at, "BLOCKED", "MODULE_DISABLED")

        if len(non_free) == 2:
            (first_rank, first), (second_rank, second) = non_free
            if first_rank == second_rank and (first_rank == 1 or first.valid_from == second.valid_from):
                return PlatformEffectiveUsageRead(
                    initial, page.observed_at, "BLOCKED", "ENTITLEMENT_UNAVAILABLE",
                )

        try:
            decision = resolve_construction_entitlement(
                tenant_id=actor.tenant_id, module_id=page.module_id, as_of=page.observed_at,
                non_free_context=(non_free[0][1],) if non_free else (),
                free_pool=pool, non_free_never_existed=not non_free,
                grace_period_seconds=grace_period_seconds,
            )
        except EntitlementResolutionError:
            return PlatformEffectiveUsageRead(
                initial, page.observed_at, "BLOCKED", "ENTITLEMENT_UNAVAILABLE",
            )
        if not decision.allowed:
            return PlatformEffectiveUsageRead(initial, decision.as_of, "BLOCKED", decision.reason)

        state, fact = next(
            (state, fact) for _, state, fact in candidates if fact.id == decision.entitlement_id
        )
        access_state = "ACTIVE"
        if fact.source_type == "FREE":
            access_state = "FREE"
        elif fact.valid_until is not None and fact.valid_until <= decision.as_of:
            access_state = "GRACE_PERIOD"
        return PlatformEffectiveUsageRead(
            initial, decision.as_of, access_state, decision.reason,
            entitlement_id=fact.id, plan_id=state.plan_id, valid_until=fact.valid_until,
            quota_mode=fact.quota_mode, used=fact.used_quantity, limit=fact.quota_limit,
            remaining=None if fact.quota_limit is None else fact.quota_limit - fact.used_quantity,
        )


class EntitlementUsageNotFound(EntitlementReadOperationError):
    pass


@dataclass(frozen=True)
class PlatformEntitlementUsageRead:
    tenant_id: UUID
    user_id: UUID
    module_code: str
    module_id: UUID
    entitlement: PlatformModuleEntitlementState
    limits: EntitlementLimitsAssessment


    # CON_B010_ENTITLEMENT_EXPIRY_RULES_V1
    def assess_expiry(self, *, grace_period_seconds=0):
        """Use trusted server configuration; this is not a permission decision."""
        from services.platform_entitlement_expiry import assess_entitlement_expiry
        return assess_entitlement_expiry(
            valid_from=self.entitlement.valid_from,
            valid_until=self.entitlement.valid_until,
            as_of=self.limits.as_of,
            post_expiry_policy=self.entitlement.post_expiry_policy,
            grace_period_seconds=grace_period_seconds,
        )


def _quantity(value):
    if type(value) is int and value >= 0:
        return value
    if (
        isinstance(value, Decimal) and value.is_finite()
        and value >= 0 and value == value.to_integral_value()
    ):
        return int(value)
    raise EntitlementReadOperationError("Entitlement usage aggregate is invalid.")


def _quota(state, *, plan_mode, plan_limit):
    if state.plan_id is None:
        if plan_mode is not None or plan_limit is not None:
            raise EntitlementReadOperationError("Unexpected unattached plan quota.")
    else:
        validate_entitlement_quota(
            quota_mode=plan_mode, quota_limit=plan_limit,
        )

    if state.quota_override is not None:
        return validate_entitlement_quota(
            quota_mode="LIMITED", quota_limit=state.quota_override,
        )
    if state.plan_id is not None:
        return validate_entitlement_quota(
            quota_mode=plan_mode, quota_limit=plan_limit,
        )

    # The existing non-plan manual creation contract requires explicit mode:
    # LIMITED always stores an integer; UNLIMITED stores a null override.
    # Do not apply that interpretation to an arbitrary plan-less paid record.
    if state.source_type in MANUAL_SOURCES and state.reason is not None:
        return validate_entitlement_quota(
            quota_mode="UNLIMITED", quota_limit=None,
        )
    raise EntitlementReadOperationError("Entitlement quota cannot be resolved.")


class PlatformEntitlementUsageReader:
    def __init__(self, *, reader):
        if (
            not isinstance(reader, PlatformModuleEntitlementReader)
            or not callable(getattr(
                reader.repository, "lookup_entitlement_usage", None,
            ))
        ):
            raise ValueError("A shared authorized entitlement reader is required.")
        self.reader, self.session = reader, reader.session

    async def read_for_actor(self, *, actor, module_code, entitlement_id):
        reader = self.reader
        if (
            type(module_code) is not str
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", module_code) is None
            or not isinstance(entitlement_id, UUID)
        ):
            raise EntitlementReadValidationError("Invalid entitlement usage selectors.")
        if module_code != "CONSTRUCTION" or module_code != reader.binding.module_code:
            raise EntitlementReadDenied("Entitlement usage policy is unavailable.")

        async with reader._read(actor) as transaction:
            registration = await reader.repository.registration(
                suite_code=reader.binding.suite_code,
                registry_module_code=reader.binding.registry_module_code,
            )
            reader._same(transaction)
            if (
                not isinstance(registration, Mapping)
                or set(registration) != {
                    "module_id", "registry_module_code",
                    "suite_id", "suite_code", "suite_module_id",
                }
                or any(not isinstance(registration[name], UUID) for name in (
                    "module_id", "suite_id", "suite_module_id",
                ))
                or registration["registry_module_code"] != reader.binding.registry_module_code
                or registration["suite_code"] != reader.binding.suite_code
            ):
                raise EntitlementReadOperationError("Canonical module registration differs.")

            row = await reader.repository.lookup_entitlement_usage(
                tenant_id=actor.tenant_id, module_code=module_code,
                entitlement_id=entitlement_id,
            )
            reader._same(transaction)
            await reader._authorize(actor)
            reader._same(transaction)
            if row is None:
                raise EntitlementUsageNotFound("Entitlement is unavailable.")

            fields = set(PlatformModuleEntitlementState.__dataclass_fields__)
            if not isinstance(row, Mapping) or set(row) != fields | {
                "plan_module_code", "plan_quota_mode", "plan_quota_limit", "used_quantity",
            }:
                raise EntitlementReadOperationError("Entitlement usage shape differs.")
            values = dict(row)
            used = _quantity(values.pop("used_quantity"))
            plan_mode = values.pop("plan_quota_mode")
            plan_limit = values.pop("plan_quota_limit")
            state = _state(
                values, actor=actor, binding=reader.binding,
                module_id=registration["module_id"],
            )
            if state.id != entitlement_id:
                raise EntitlementReadOperationError("Entitlement usage identity differs.")
            mode, limit = _quota(
                state, plan_mode=plan_mode, plan_limit=plan_limit,
            )
            limits = assess_entitlement_limits(
                valid_from=state.valid_from, valid_until=state.valid_until,
                as_of=reader.now_provider(), quota_mode=mode, quota_limit=limit,
                used_quantity=used,
            )
            reader._same(transaction)
            return PlatformEntitlementUsageRead(
                tenant_id=actor.tenant_id, user_id=actor.user_id,
                module_code=module_code, module_id=registration["module_id"],
                entitlement=state, limits=limits,
            )
