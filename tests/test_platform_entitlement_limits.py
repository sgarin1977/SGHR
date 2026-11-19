"""CON-B009 exact period/quota rules; no automatic entitlement selection."""
# CON_B009_ENTITLEMENT_LIMITS_V1
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from services.platform_entitlement_limits import (
    MAX_QUOTA, EntitlementLimitsValidationError,
    assess_entitlement_limits, validate_entitlement_period,
)

START = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def assess(**changes):
    values = dict(
        valid_from=START, valid_until=END, as_of=START,
        quota_mode="LIMITED", quota_limit=10, used_quantity=0,
    )
    values.update(changes)
    return assess_entitlement_limits(**values)


@pytest.mark.parametrize("instant,started,ended,within", [
    (START - timedelta(microseconds=1), False, False, False),
    (START, True, False, True),
    (END - timedelta(microseconds=1), True, False, True),
    (END, True, True, False),
    (END + timedelta(microseconds=1), True, True, False),
])
def test_period_includes_start_and_excludes_end(instant, started, ended, within):
    result = assess(as_of=instant)
    assert result.period_started is started
    assert result.period_ended is ended
    assert result.within_period is within


def test_equal_instants_in_different_timezones_have_equal_assessments():
    offset = timezone(timedelta(hours=2))
    result = assess(
        valid_from=START.astimezone(offset),
        valid_until=END.astimezone(offset),
        as_of=START.astimezone(offset),
    )
    assert result == assess()
    assert result.as_of.tzinfo is timezone.utc


@pytest.mark.parametrize("limit,used,remaining,exhausted", [
    (0, 0, 0, True),
    (10, 0, 10, False),
    (10, 9, 1, False),
    (10, 10, 0, True),
    (10, 11, 0, True),
    (MAX_QUOTA, MAX_QUOTA - 1, 1, False),
])
def test_exact_quota_boundaries_preserve_actual_usage(
    limit, used, remaining, exhausted,
):
    result = assess(quota_limit=limit, used_quantity=used)
    assert result.quota_limit == limit
    assert result.used_quantity == used
    assert result.remaining == remaining
    assert result.quota_exhausted is exhausted


@pytest.mark.parametrize("used", [0, 10, 2**80])
def test_unlimited_is_explicit_and_does_not_invent_a_finite_limit(used):
    result = assess(
        quota_mode="UNLIMITED", quota_limit=None, used_quantity=used,
    )
    assert result.quota_limit is None and result.remaining is None
    assert result.used_quantity == used
    assert result.quota_exhausted is False


def test_unlimited_quota_does_not_remove_the_access_end():
    result = assess(
        quota_mode="UNLIMITED", quota_limit=None, as_of=END,
    )
    assert result.quota_exhausted is False
    assert result.period_ended is True
    assert result.within_period is False


def test_nullable_end_does_not_make_the_quantity_unlimited():
    result = assess(valid_until=None, as_of=END + timedelta(days=100), used_quantity=10)
    assert result.within_period is True
    assert result.quota_mode == "LIMITED"
    assert result.remaining == 0 and result.quota_exhausted is True


@pytest.mark.parametrize("changes", [
    {"quota_mode": "AUTO"},
    {"quota_mode": None},
    {"quota_limit": None},
    {"quota_limit": True},
    {"quota_limit": -1},
    {"quota_limit": MAX_QUOTA + 1},
    {"quota_limit": 10.0},
    {"quota_mode": "UNLIMITED", "quota_limit": 10},
    {"used_quantity": True},
    {"used_quantity": -1},
    {"used_quantity": 1.0},
    {"used_quantity": Decimal("1")},
    {"as_of": START.replace(tzinfo=None)},
    {"valid_from": START.replace(tzinfo=None)},
    {"valid_until": END.replace(tzinfo=None)},
    {"valid_until": START},
    {"valid_until": START - timedelta(seconds=1)},
])
def test_unknown_or_inconsistent_inputs_are_rejected(changes):
    with pytest.raises(EntitlementLimitsValidationError):
        assess(**changes)


def test_period_validation_normalizes_utc_and_preserves_null_end():
    offset = timezone(timedelta(hours=2))
    start, end = validate_entitlement_period(
        valid_from=START.astimezone(offset), valid_until=None,
    )
    assert start == START and start.tzinfo is timezone.utc
    assert end is None
