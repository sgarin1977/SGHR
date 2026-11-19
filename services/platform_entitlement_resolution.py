"""Construction billing policy from the clarification of 2026-11-18.

Policy calculation and assembly of already authorized billing facts.
The trusted Platform reader supplies the canonical governing non-FREE
context, including an expired context when its fallback policy applies.
It must not supply an arbitrary slice of entitlement history.

Historical-context selection, lifecycle overlap prevention, fresh access
checks, locks, immutable usage, audit and commit belong to the caller.
"""
# CON_B009_B010_RESOLUTION_POLICY_20261118_V1
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from services.platform_entitlement_limits import (
    EntitlementLimitsValidationError,
    assess_entitlement_limits,
)
from services.platform_entitlement_expiry import assess_entitlement_expiry
from services.platform_module_entitlements import (
    MAX_VERSION, SOURCES, STATUSES, EXPIRY_POLICIES,
)


class EntitlementResolutionError(ValueError):
    pass


class EntitlementFreePoolMismatch(EntitlementResolutionError):
    pass


class EntitlementResolutionAmbiguous(EntitlementResolutionError):
    pass


@dataclass(frozen=True)
class EntitlementBillingFact:
    id: UUID
    tenant_id: UUID
    module_id: UUID
    module_code: str
    source_type: str
    status: str
    row_version: int
    valid_from: datetime
    valid_until: datetime | None
    quota_mode: str
    quota_limit: int | None
    used_quantity: int
    post_expiry_policy: str


@dataclass(frozen=True)
class EntitlementBillingDecision:
    as_of: datetime
    allowed: bool
    reason: str
    entitlement_id: UUID | None
    row_version: int | None
    quota_mode: str | None
    quota_units: int
    usage_event_required: bool
    governing_entitlement_id: UUID | None
    governing_row_version: int | None


def _instant(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise EntitlementResolutionError(
            "An explicit timezone-aware observation time is required."
        )
    return value.astimezone(timezone.utc)


def _validate_fact(fact, *, tenant_id, module_id, as_of, free):
    if (
        type(fact) is not EntitlementBillingFact
        or any(not isinstance(value, UUID) for value in (
            fact.id, fact.tenant_id, fact.module_id,
        ))
        or fact.tenant_id != tenant_id
        or fact.module_id != module_id
        or type(fact.module_code) is not str
        or fact.module_code != "CONSTRUCTION"
        or type(fact.source_type) is not str
        or fact.source_type not in SOURCES
        or type(fact.status) is not str
        or fact.status not in STATUSES
        or type(fact.post_expiry_policy) is not str
        or fact.post_expiry_policy not in EXPIRY_POLICIES
        or type(fact.row_version) is not int
        or not 1 <= fact.row_version <= MAX_VERSION
    ):
        raise EntitlementResolutionError(
            "Canonical entitlement context differs."
        )
    if free:
        if (
            fact.source_type != "FREE"
            or fact.quota_mode != "LIMITED"
            or type(fact.quota_limit) is not int
            or fact.quota_limit != 10
        ):
            raise EntitlementResolutionError(
                "The initial FREE pool must retain its explicit quota."
            )
    elif fact.source_type == "FREE" or fact.status == "FREE":
        raise EntitlementResolutionError(
            "A non-FREE context cannot represent the initial FREE pool."
        )

    try:
        return assess_entitlement_limits(
            valid_from=fact.valid_from,
            valid_until=fact.valid_until,
            as_of=as_of,
            quota_mode=fact.quota_mode,
            quota_limit=fact.quota_limit,
            used_quantity=fact.used_quantity,
        )
    except EntitlementLimitsValidationError:
        raise EntitlementResolutionError(
            "Entitlement period or quota context is invalid."
        ) from None


def resolve_construction_entitlement(
    *,
    tenant_id,
    module_id,
    as_of,
    non_free_context,
    free_pool,
    non_free_never_existed,
    grace_period_seconds=0,
):
    """Resolve policy for one NEW canonical billable unit.

    non_free_context is an explicit tuple containing at most one canonical
    governing context. It includes the expired governing context when its
    policy controls fallback. It is not the complete historical collection.

    Empty context permits initial FREE access only with an explicit trusted
    assertion that non-FREE access never existed. Missing historical policy
    must never silently become permission to spend FREE.

    A decision does not reserve quota or authorize a business operation.
    Repeated already-counted units must first be resolved through the
    immutable organization ledger by the transactional caller.
    """
    now = _instant(as_of)
    if (
        not isinstance(tenant_id, UUID)
        or not isinstance(module_id, UUID)
        or type(non_free_context) is not tuple
        or type(non_free_never_existed) is not bool
        or type(grace_period_seconds) is not int
        or grace_period_seconds < 0
    ):
        raise EntitlementResolutionError(
            "An explicit scoped Platform resolution context is required."
        )
    try:
        timedelta(seconds=grace_period_seconds)
    except OverflowError:
        raise EntitlementResolutionError(
            "The server grace duration is not representable."
        ) from None

    if len(non_free_context) > 1:
        raise EntitlementResolutionAmbiguous(
            "Multiple governing non-FREE entitlements are unavailable."
        )
    if bool(non_free_context) == non_free_never_existed:
        raise EntitlementResolutionError(
            "The canonical non-FREE history context is missing or inconsistent."
        )

    free_limits = None
    if free_pool is not None:
        free_limits = _validate_fact(
            free_pool, tenant_id=tenant_id, module_id=module_id,
            as_of=now, free=True,
        )

    governing = non_free_context[0] if non_free_context else None
    limits = None
    if governing is not None:
        limits = _validate_fact(
            governing, tenant_id=tenant_id, module_id=module_id,
            as_of=now, free=False,
        )
        if free_pool is not None and governing.id == free_pool.id:
            raise EntitlementResolutionError(
                "FREE and non-FREE entitlement identities must differ."
            )

    def decision(*, reason, selected=None):
        allowed = selected is not None
        return EntitlementBillingDecision(
            as_of=now,
            allowed=allowed,
            reason=reason,
            entitlement_id=selected.id if allowed else None,
            row_version=selected.row_version if allowed else None,
            quota_mode=selected.quota_mode if allowed else None,
            quota_units=(
                1 if allowed and selected.quota_mode == "LIMITED" else 0
            ),
            usage_event_required=allowed,
            governing_entitlement_id=(
                governing.id if governing is not None else None
            ),
            governing_row_version=(
                governing.row_version if governing is not None else None
            ),
        )

    def use_free(reason):
        if free_pool is None:
            return decision(reason="FREE_POOL_UNAVAILABLE")
        if free_pool.status != "FREE" or not free_limits.within_period:
            return decision(reason="FREE_POOL_UNAVAILABLE")
        if free_limits.quota_exhausted:
            return decision(reason="FREE_QUOTA_EXHAUSTED")
        return decision(reason=reason, selected=free_pool)

    if governing is None:
        return use_free("INITIAL_FREE")

    # An administrative stop is not expiry or quota exhaustion.
    if governing.status in ("SUSPENDED", "CANCELLED"):
        return decision(reason="NON_FREE_INACTIVE")
    if not limits.period_started:
        return decision(reason="NON_FREE_NOT_STARTED")

    try:
        expiry = assess_entitlement_expiry(
            valid_from=governing.valid_from,
            valid_until=governing.valid_until,
            as_of=now,
            post_expiry_policy=governing.post_expiry_policy,
            grace_period_seconds=grace_period_seconds,
        )
    except EntitlementLimitsValidationError:
        raise EntitlementResolutionError(
            "The governing entitlement expiry context is invalid."
        ) from None

    if governing.status == "EXPIRED" and not expiry.post_expiry_applies:
        raise EntitlementResolutionError(
            "An expired status cannot silently restore usable access."
        )

    expired = expiry.post_expiry_applies
    exhausted = limits.quota_exhausted

    if expired or exhausted:
        if governing.post_expiry_policy == "REQUIRE_SUBSCRIPTION":
            return decision(reason=(
                "NON_FREE_EXPIRED" if expired else "NON_FREE_QUOTA_EXHAUSTED"
            ))
        return use_free(
            "FALLBACK_EXPIRED" if expired else "FALLBACK_QUOTA_EXHAUSTED"
        )

    return decision(
        reason=(
            "NON_FREE_UNLIMITED"
            if governing.quota_mode == "UNLIMITED"
            else "NON_FREE_LIMITED"
        ),
        selected=governing,
    )


async def resolve_locked_construction_usage(
    repository, scope, *, module_id, as_of, grace_period_seconds,
    recorded_usage=None,
):
    """Resolve within the authorized transaction, excluding its own verified debit."""
    now = _instant(as_of)
    if recorded_usage is not None:
        stored = await repository.find_existing(
            scope, unit_type=recorded_usage.unit_type, unit_id=recorded_usage.unit_id,
        )
        if (
            stored != recorded_usage
            or type(recorded_usage.quantity) is not int
            or recorded_usage.quantity not in (0, 1)
        ):
            raise EntitlementResolutionError("Recorded usage no longer matches the ledger.")

    def used_before_this_event(identifier, used):
        if recorded_usage is not None and recorded_usage.entitlement_id == identifier:
            if used < recorded_usage.quantity:
                raise EntitlementResolutionError("Recorded usage differs from its quota sum.")
            return used - recorded_usage.quantity
        return used

    selected = await repository.read_governing_non_free_usage(
        scope, module_id=module_id, as_of=now,
        grace_period_seconds=grace_period_seconds,
    )

    def fact(identifier, state, used, *, source_type, module, mode):
        return EntitlementBillingFact(
            id=identifier, tenant_id=scope.tenant_id,
            module_id=module, module_code=scope.module_code,
            source_type=source_type, status=state.status,
            row_version=state.row_version, valid_from=state.valid_from,
            valid_until=state.valid_until, quota_mode=mode,
            quota_limit=state.quota_limit,
            used_quantity=used_before_this_event(identifier, used),
            post_expiry_policy=state.post_expiry_policy,
        )

    context = ()
    if selected is not None:
        identifier, state, used = selected
        context = (fact(
            identifier, state, used, source_type=state.source_type,
            module=module_id, mode=state.quota_mode,
        ),)
    pool = await repository.lock_initial_free_pool(scope)
    free = None
    if pool is not None:
        if pool.module_id != module_id:
            raise EntitlementFreePoolMismatch("Initial FREE module differs.")
        used = await repository.used_quantity(pool)
        free = fact(
            pool.id, pool, used, source_type="FREE",
            module=pool.module_id, mode="LIMITED",
        )
    result = resolve_construction_entitlement(
        tenant_id=scope.tenant_id, module_id=module_id, as_of=now,
        non_free_context=context, free_pool=free,
        non_free_never_existed=selected is None,
        grace_period_seconds=grace_period_seconds,
    )
    return result, pool
