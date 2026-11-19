"""Time-only post-expiry/grace assessment for one concrete entitlement.

This assessment neither selects an entitlement nor grants billing admission.
Lifecycle, identity, membership, permission and quota checks remain separate.
"""
# CON_B010_ENTITLEMENT_EXPIRY_RULES_V1
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from services.platform_entitlement_limits import (
    EntitlementLimitsValidationError, validate_entitlement_period,
)

POST_EXPIRY_POLICIES = frozenset((
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
))


class EntitlementExpiryValidationError(EntitlementLimitsValidationError):
    pass


@dataclass(frozen=True)
class EntitlementExpiryAssessment:
    as_of: datetime
    valid_until: datetime | None
    grace_period_seconds: int
    grace_until: datetime | None
    period_started: bool
    period_ended: bool
    within_grace: bool
    post_expiry_applies: bool
    post_expiry_policy: str
    post_expiry_action: str | None


def assess_entitlement_expiry(
    *, valid_from, valid_until, as_of, post_expiry_policy,
    grace_period_seconds=0,
):
    """Assess explicit UTC boundaries using trusted server grace configuration.

    post_expiry_action describes the applicable policy after the grace window.
    FALLBACK_FREE_IF_QUOTA_REMAINS still requires a separate authorized decision
    about the current FREE pool; this function does not inspect or allocate it.
    """
    if (
        type(post_expiry_policy) is not str
        or post_expiry_policy not in POST_EXPIRY_POLICIES
    ):
        raise EntitlementExpiryValidationError("An explicit post-expiry policy is required.")
    if type(grace_period_seconds) is not int or grace_period_seconds < 0:
        raise EntitlementExpiryValidationError(
            "A nonnegative integer server grace duration is required."
        )
    if (
        not isinstance(as_of, datetime)
        or as_of.tzinfo is None or as_of.utcoffset() is None
    ):
        raise EntitlementExpiryValidationError("A timezone-aware observation time is required.")
    try:
        start, end = validate_entitlement_period(
            valid_from=valid_from, valid_until=valid_until,
        )
        now = as_of.astimezone(timezone.utc)
        duration = timedelta(seconds=grace_period_seconds)
        grace_until = None if end is None else end + duration
    except (EntitlementLimitsValidationError, OverflowError, ValueError):
        raise EntitlementExpiryValidationError(
            "The access period or grace boundary is invalid."
        ) from None

    started = now >= start
    ended = end is not None and now >= end
    within_grace = ended and now < grace_until
    post_expiry_applies = ended and now >= grace_until
    return EntitlementExpiryAssessment(
        as_of=now,
        valid_until=end,
        grace_period_seconds=grace_period_seconds,
        grace_until=grace_until,
        period_started=started,
        period_ended=ended,
        within_grace=within_grace,
        post_expiry_applies=post_expiry_applies,
        post_expiry_policy=post_expiry_policy,
        post_expiry_action=post_expiry_policy if post_expiry_applies else None,
    )
