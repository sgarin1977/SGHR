"""CON-B010 time boundaries and real local entitlement snapshot integration."""
# CON_B010_ENTITLEMENT_EXPIRY_RULES_V1
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from sqlalchemy import select, update

from services.platform_entitlement_expiry import (
    EntitlementExpiryValidationError, assess_entitlement_expiry,
)
from test_platform_module_entitlements import entitlement_case, NOW as READ_NOW
from test_platform_module_usage_repository import usage_case
from test_platform_initial_free_usage import counter_case
from test_platform_entitlement_usage import usage_read_case, read as read_usage

START = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def assess(**changes):
    values = dict(
        valid_from=START, valid_until=END, as_of=END,
        post_expiry_policy="REQUIRE_SUBSCRIPTION",
        grace_period_seconds=0,
    )
    values.update(changes)
    return assess_entitlement_expiry(**values)


@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
def test_zero_grace_applies_policy_at_the_exact_end(policy):
    before = assess(
        as_of=END - timedelta(microseconds=1), post_expiry_policy=policy,
    )
    at_end = assess(post_expiry_policy=policy)
    assert before.period_ended is False
    assert before.within_grace is False
    assert before.post_expiry_action is None
    assert at_end.period_ended is True
    assert at_end.grace_until == END
    assert at_end.within_grace is False
    assert at_end.post_expiry_applies is True
    assert at_end.post_expiry_action == policy


@pytest.mark.parametrize("instant,ended,within_grace,applies", [
    (END - timedelta(microseconds=1), False, False, False),
    (END, True, True, False),
    (END + timedelta(seconds=3600) - timedelta(microseconds=1), True, True, False),
    (END + timedelta(seconds=3600), True, False, True),
])
def test_configured_grace_window_has_exact_boundaries(
    instant, ended, within_grace, applies,
):
    result = assess(as_of=instant, grace_period_seconds=3600)
    assert result.period_ended is ended
    assert result.within_grace is within_grace
    assert result.post_expiry_applies is applies
    assert result.grace_until == END + timedelta(seconds=3600)
    assert result.post_expiry_action == ("REQUIRE_SUBSCRIPTION" if applies else None)


def test_no_end_has_no_grace_deadline_or_post_expiry_action():
    result = assess(
        valid_until=None, as_of=END + timedelta(days=1000),
        grace_period_seconds=3600,
    )
    assert result.valid_until is None and result.grace_until is None
    assert result.period_ended is False and result.within_grace is False
    assert result.post_expiry_applies is False
    assert result.post_expiry_action is None


def test_future_start_is_preserved():
    result = assess(as_of=START - timedelta(microseconds=1))
    assert result.period_started is False
    assert result.period_ended is False
    assert result.post_expiry_action is None


def test_timezone_offsets_do_not_change_the_boundary():
    offset = timezone(timedelta(hours=2))
    result = assess(
        valid_from=START.astimezone(offset),
        valid_until=END.astimezone(offset),
        as_of=END.astimezone(offset),
    )
    assert result == assess()
    assert result.as_of.tzinfo is timezone.utc


@pytest.mark.parametrize("duration", [-1, True, 1.0, None, "60", 10**100])
def test_invalid_server_grace_configuration_is_rejected(duration):
    with pytest.raises(EntitlementExpiryValidationError):
        assess(grace_period_seconds=duration)


@pytest.mark.parametrize("policy", ["", "AUTO", None, True])
def test_unknown_policy_is_not_replaced_with_a_default(policy):
    with pytest.raises(EntitlementExpiryValidationError):
        assess(post_expiry_policy=policy)


@pytest.mark.parametrize("changes", [
    {"as_of": None},
    {"as_of": END.replace(tzinfo=None)},
    {"valid_from": START.replace(tzinfo=None)},
    {"valid_until": END.replace(tzinfo=None)},
    {"valid_until": START},
])
def test_invalid_periods_or_observation_times_are_rejected(changes):
    with pytest.raises(EntitlementExpiryValidationError):
        assess(**changes)


def test_grace_overflow_does_not_create_an_unlimited_period():
    end = datetime.max.replace(tzinfo=timezone.utc)
    with pytest.raises(EntitlementExpiryValidationError):
        assess(
            valid_from=end - timedelta(days=1),
            valid_until=end, as_of=end, grace_period_seconds=1,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
async def test_authorized_snapshot_uses_its_stored_policy_without_new_queries(
    usage_read_case, policy,
):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        valid_until=READ_NOW, post_expiry_policy=policy,
    ))
    c.sync.commit()
    result = await read_usage(c)
    before = c.session.executions
    zero = result.assess_expiry()
    grace = result.assess_expiry(grace_period_seconds=3600)
    assert c.session.executions == before
    assert zero.as_of == result.limits.as_of
    assert zero.post_expiry_action == policy
    assert zero.within_grace is False
    assert grace.period_ended is True and grace.within_grace is True
    assert grace.post_expiry_action is None
    assert result.entitlement.status == "ACTIVE"


@pytest.mark.asyncio
async def test_quota_exhaustion_during_the_period_does_not_trigger_fallback(
    usage_read_case,
):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        quota_override=0,
        valid_until=READ_NOW + timedelta(hours=1),
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    ))
    c.sync.commit()
    result = await read_usage(c)
    assert result.limits.quota_exhausted is True
    expiry = result.assess_expiry()
    assert expiry.period_ended is False
    assert expiry.post_expiry_applies is False
    assert expiry.post_expiry_action is None


@pytest.mark.asyncio
async def test_grace_assessment_preserves_quota_and_does_not_change_storage(
    usage_read_case,
):
    c = usage_read_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=3)).values(
        quota_override=0, valid_until=READ_NOW,
    ))
    c.sync.commit()
    result = await read_usage(c)
    before_entitlements = c.sync.execute(select(c.table)).all()
    before_usage = c.sync.execute(select(c.usage_table)).all()
    before_limits = result.limits
    expiry = result.assess_expiry(grace_period_seconds=3600)
    assert expiry.within_grace is True
    assert result.limits == before_limits
    assert result.limits.quota_exhausted is True
    assert result.limits.remaining == 0
    assert c.sync.execute(select(c.table)).all() == before_entitlements
    assert c.sync.execute(select(c.usage_table)).all() == before_usage
