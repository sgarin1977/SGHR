"""Shared period/quota arithmetic for one explicitly resolved entitlement.

This is not authorization or an entitlement-selection policy. Callers retain
identity, membership, module, permission, lifecycle and transactional checks.
Quota mode/limit must be explicitly resolved by the trusted Platform caller.
"""
# CON_B009_ENTITLEMENT_LIMITS_V1
from dataclasses import dataclass
from datetime import datetime, timezone

MAX_QUOTA = 2**63 - 1


class EntitlementLimitsValidationError(ValueError):
    pass


def _utc(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise EntitlementLimitsValidationError(
            "An explicit timezone-aware timestamp is required."
        )
    return value.astimezone(timezone.utc)


def validate_entitlement_period(*, valid_from, valid_until):
    start = _utc(valid_from)
    end = None if valid_until is None else _utc(valid_until)
    if end is not None and end <= start:
        raise EntitlementLimitsValidationError(
            "The access end must follow its start."
        )
    return start, end


def validate_entitlement_quota(*, quota_mode, quota_limit):
    if type(quota_mode) is not str or quota_mode not in ("LIMITED", "UNLIMITED"):
        raise EntitlementLimitsValidationError("An explicit quota mode is required.")
    if (
        quota_mode == "LIMITED" and (
            type(quota_limit) is not int or not 0 <= quota_limit <= MAX_QUOTA
        )
        or quota_mode == "UNLIMITED" and quota_limit is not None
    ):
        raise EntitlementLimitsValidationError(
            "An explicit consistent quota selection is required."
        )
    return quota_mode, quota_limit


@dataclass(frozen=True)
class EntitlementLimitsAssessment:
    as_of: datetime
    period_started: bool
    period_ended: bool
    within_period: bool
    quota_mode: str
    quota_limit: int | None
    used_quantity: int
    remaining: int | None
    quota_exhausted: bool


def assess_entitlement_limits(
    *, valid_from, valid_until, as_of, quota_mode, quota_limit, used_quantity,
):
    start, end = validate_entitlement_period(
        valid_from=valid_from, valid_until=valid_until,
    )
    mode, limit = validate_entitlement_quota(
        quota_mode=quota_mode, quota_limit=quota_limit,
    )
    now = _utc(as_of)
    if type(used_quantity) is not int or used_quantity < 0:
        raise EntitlementLimitsValidationError(
            "A nonnegative exact ledger quantity is required."
        )
    started = now >= start
    ended = end is not None and now >= end
    exhausted = mode == "LIMITED" and used_quantity >= limit
    # Keep actual usage intact, including usage above a subsequently reduced cap.
    # No unit is returned to the ledger by this calculation.
    remaining = None if mode == "UNLIMITED" else max(0, limit - used_quantity)
    return EntitlementLimitsAssessment(
        as_of=now,
        period_started=started,
        period_ended=ended,
        within_period=started and not ended,
        quota_mode=mode,
        quota_limit=limit,
        used_quantity=used_quantity,
        remaining=remaining,
        quota_exhausted=exhausted,
    )
