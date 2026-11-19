"""Local policy tests; no database, gateway or runtime activation."""
# CON_B009_B010_RESOLUTION_POLICY_20261118_V1
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from services.platform_entitlement_resolution import (
    EntitlementBillingFact,
    EntitlementResolutionError,
    EntitlementResolutionAmbiguous,
    resolve_construction_entitlement,
)

NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
TENANT = UUID(int=1)
MODULE = UUID(int=2)


def fact(**changes):
    values = dict(
        id=UUID(int=4), tenant_id=TENANT, module_id=MODULE,
        module_code="CONSTRUCTION",
        source_type="PAID_OFFLINE", status="ACTIVE", row_version=1,
        valid_from=NOW - timedelta(days=1),
        valid_until=NOW + timedelta(days=1),
        quota_mode="LIMITED", quota_limit=25, used_quantity=0,
        post_expiry_policy="REQUIRE_SUBSCRIPTION",
    )
    values.update(changes)
    return EntitlementBillingFact(**values)


def free(**changes):
    values = dict(
        id=UUID(int=3), source_type="FREE", status="FREE",
        quota_mode="LIMITED", quota_limit=10, used_quantity=0,
        valid_until=None,
    )
    values.update(changes)
    return fact(**values)


def resolve(**changes):
    values = dict(
        tenant_id=TENANT, module_id=MODULE, as_of=NOW,
        non_free_context=(fact(),),
        free_pool=free(),
        non_free_never_existed=False,
    )
    values.update(changes)
    return resolve_construction_entitlement(**values)


def assert_blocked(result, reason):
    assert result.allowed is False
    assert result.reason == reason
    assert result.entitlement_id is None
    assert result.row_version is None
    assert result.quota_mode is None
    assert result.quota_units == 0
    assert result.usage_event_required is False


@pytest.mark.parametrize("used,allowed", [(0, True), (9, True), (10, False)])
def test_initial_free_requires_explicit_absence_of_non_free_history(used, allowed):
    pool = free(used_quantity=used)
    result = resolve(
        non_free_context=(), non_free_never_existed=True, free_pool=pool,
    )
    if allowed:
        assert result.allowed
        assert result.reason == "INITIAL_FREE"
        assert result.entitlement_id == pool.id
        assert result.quota_units == 1
        assert result.usage_event_required
        assert result.governing_entitlement_id is None
    else:
        assert_blocked(result, "FREE_QUOTA_EXHAUSTED")


@pytest.mark.parametrize("source", [
    "MANUAL_FREE", "BARTER", "PARTNER", "PROMO",
    "PAID_OFFLINE", "PAID_AUTOMATIC", "INTERNAL",
])
def test_every_non_free_source_has_priority_over_initial_pool(source):
    paid = fact(source_type=source, quota_limit=5, used_quantity=4)
    pool = free(used_quantity=9)
    before = (asdict(paid), asdict(pool))

    result = resolve(non_free_context=(paid,), free_pool=pool)

    assert result.allowed
    assert result.reason == "NON_FREE_LIMITED"
    assert result.entitlement_id == paid.id
    assert result.row_version == paid.row_version
    assert result.quota_units == 1
    assert result.usage_event_required
    assert result.governing_entitlement_id == paid.id
    assert (asdict(paid), asdict(pool)) == before


@pytest.mark.parametrize("pool", [None, free(used_quantity=10)])
@pytest.mark.parametrize("mode,limit", [
    ("LIMITED", 25), ("UNLIMITED", None),
])
def test_usable_non_free_does_not_require_available_free_quota(pool, mode, limit):
    paid = fact(quota_mode=mode, quota_limit=limit)
    result = resolve(non_free_context=(paid,), free_pool=pool)
    assert result.allowed
    assert result.entitlement_id == paid.id
    assert result.quota_units == (1 if mode == "LIMITED" else 0)


@pytest.mark.parametrize("used", [0, 25, 2**80])
def test_unlimited_requires_usage_event_without_quota_debit(used):
    paid = fact(
        quota_mode="UNLIMITED", quota_limit=None, used_quantity=used,
    )
    result = resolve(
        non_free_context=(paid,), free_pool=free(used_quantity=9),
    )
    assert result.allowed
    assert result.reason == "NON_FREE_UNLIMITED"
    assert result.entitlement_id == paid.id
    assert result.quota_mode == "UNLIMITED"
    assert result.usage_event_required is True
    assert result.quota_units == 0


@pytest.mark.parametrize("used", [5, 6])
def test_exhausted_limited_right_requires_explicit_fallback(used):
    paid = fact(quota_limit=5, used_quantity=used)
    result = resolve(non_free_context=(paid,))
    assert_blocked(result, "NON_FREE_QUOTA_EXHAUSTED")
    assert result.governing_entitlement_id == paid.id


@pytest.mark.parametrize("free_used", [0, 9, 10])
def test_exhaustion_before_end_can_use_free_only_under_fallback_policy(free_used):
    paid = fact(
        quota_limit=5, used_quantity=5,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    )
    pool = free(used_quantity=free_used)
    result = resolve(non_free_context=(paid,), free_pool=pool)
    if free_used == 10:
        assert_blocked(result, "FREE_QUOTA_EXHAUSTED")
    else:
        assert result.allowed
        assert result.reason == "FALLBACK_QUOTA_EXHAUSTED"
        assert result.entitlement_id == pool.id
        assert result.quota_units == 1
        assert result.governing_entitlement_id == paid.id


@pytest.mark.parametrize("status", ["ACTIVE", "EXPIRED"])
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
def test_expiry_boundary_uses_policy_even_before_worker_updates_status(status, policy):
    paid = fact(
        valid_until=NOW, status=status, post_expiry_policy=policy,
    )
    result = resolve(non_free_context=(paid,))
    if policy == "REQUIRE_SUBSCRIPTION":
        assert_blocked(result, "NON_FREE_EXPIRED")
    else:
        assert result.allowed
        assert result.reason == "FALLBACK_EXPIRED"
        assert result.entitlement_id == free().id


@pytest.mark.parametrize("status", ["ACTIVE", "GRACE_PERIOD"])
def test_grace_keeps_non_free_priority_until_exact_boundary(status):
    paid = fact(
        valid_until=NOW, status=status,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    )
    within = resolve(
        non_free_context=(paid,),
        as_of=NOW + timedelta(seconds=59),
        grace_period_seconds=60,
    )
    assert within.allowed
    assert within.entitlement_id == paid.id

    boundary = resolve(
        non_free_context=(paid,),
        as_of=NOW + timedelta(seconds=60),
        grace_period_seconds=60,
    )
    assert boundary.allowed
    assert boundary.reason == "FALLBACK_EXPIRED"
    assert boundary.entitlement_id == free().id


def test_quota_exhaustion_applies_during_grace_without_waiting_for_its_end():
    paid = fact(
        valid_until=NOW, status="GRACE_PERIOD",
        quota_limit=5, used_quantity=5,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    )
    result = resolve(
        non_free_context=(paid,),
        as_of=NOW + timedelta(seconds=1), grace_period_seconds=60,
    )
    assert result.allowed
    assert result.reason == "FALLBACK_QUOTA_EXHAUSTED"
    assert result.entitlement_id == free().id


def test_zero_limit_is_exhausted_not_unlimited():
    result = resolve(non_free_context=(fact(quota_limit=0),))
    assert_blocked(result, "NON_FREE_QUOTA_EXHAUSTED")


def test_multiple_contexts_never_stack_or_select_the_first():
    exhausted = fact(quota_limit=0)
    unlimited = fact(
        id=UUID(int=5), quota_mode="UNLIMITED", quota_limit=None,
    )
    for candidates in (
        (exhausted, unlimited),
        (unlimited, exhausted),
        (exhausted, exhausted),
    ):
        with pytest.raises(EntitlementResolutionAmbiguous):
            resolve(non_free_context=candidates)


@pytest.mark.parametrize("changes", [
    {"non_free_context": (), "non_free_never_existed": False},
    {"non_free_never_existed": True},
    {"non_free_context": [fact()]},
    {"non_free_never_existed": 1},
])
def test_missing_or_inconsistent_history_does_not_silently_authorize_free(changes):
    with pytest.raises(EntitlementResolutionError):
        resolve(**changes)


@pytest.mark.parametrize("status", ["SUSPENDED", "CANCELLED"])
def test_administrative_stop_is_not_automatic_fallback(status):
    result = resolve(non_free_context=(fact(
        status=status,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    ),))
    assert_blocked(result, "NON_FREE_INACTIVE")


def test_future_governing_context_does_not_authorize_early_use():
    result = resolve(non_free_context=(fact(
        valid_from=NOW + timedelta(hours=1),
    ),))
    assert_blocked(result, "NON_FREE_NOT_STARTED")


def test_expired_status_cannot_be_implicitly_reactivated():
    with pytest.raises(EntitlementResolutionError):
        resolve(non_free_context=(fact(status="EXPIRED"),))


@pytest.mark.parametrize("pool", [
    None,
    free(status="SUSPENDED"),
    free(status="CANCELLED"),
    free(valid_until=NOW),
])
def test_fallback_never_allocates_or_revives_a_free_pool(pool):
    result = resolve(
        non_free_context=(fact(
            quota_limit=0,
            post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
        ),),
        free_pool=pool,
    )
    assert_blocked(result, "FREE_POOL_UNAVAILABLE")


@pytest.mark.parametrize("changes", [
    {"tenant_id": UUID(int=100)},
    {"module_id": UUID(int=100)},
    {"module_code": "OTHER"},
])
@pytest.mark.parametrize("which", ["non_free", "free"])
def test_foreign_or_wrong_module_context_fails_closed_even_if_unused(changes, which):
    values = (
        {"non_free_context": (fact(**changes),)}
        if which == "non_free" else {"free_pool": free(**changes)}
    )
    with pytest.raises(EntitlementResolutionError):
        resolve(**values)


@pytest.mark.parametrize("changes", [
    {"used_quantity": True},
    {"used_quantity": -1},
    {"used_quantity": Decimal("1")},
    {"quota_limit": True},
    {"quota_limit": -1},
    {"quota_limit": None},
    {"quota_mode": "UNLIMITED", "quota_limit": 25},
    {"row_version": True},
    {"row_version": 0},
    {"row_version": 2**63},
    {"valid_from": NOW.replace(tzinfo=None)},
    {"valid_until": NOW - timedelta(days=2)},
    {"post_expiry_policy": "UNKNOWN"},
    {"status": "UNKNOWN"},
    {"source_type": "UNKNOWN"},
])
def test_invalid_facts_do_not_produce_billing_permission(changes):
    with pytest.raises(EntitlementResolutionError):
        resolve(non_free_context=(fact(**changes),))


@pytest.mark.parametrize("changes", [
    {"quota_limit": 11},
    {"quota_mode": "UNLIMITED", "quota_limit": None},
    {"source_type": "MANUAL_FREE"},
])
def test_initial_pool_is_always_explicitly_free_and_ten(changes):
    with pytest.raises(EntitlementResolutionError):
        resolve(free_pool=free(**changes))


@pytest.mark.parametrize("changes", [
    {"as_of": NOW.replace(tzinfo=None)},
    {"tenant_id": str(TENANT)},
    {"grace_period_seconds": True},
    {"grace_period_seconds": -1},
    {"grace_period_seconds": 10**100},
])
def test_invalid_server_resolution_context_fails_closed(changes):
    with pytest.raises(EntitlementResolutionError):
        resolve(**changes)


def test_same_instants_with_different_offsets_produce_same_decision():
    offset = timezone(timedelta(hours=2))
    paid = fact()
    shifted = replace(
        paid,
        valid_from=paid.valid_from.astimezone(offset),
        valid_until=paid.valid_until.astimezone(offset),
    )
    assert resolve(
        non_free_context=(shifted,), as_of=NOW.astimezone(offset),
    ) == resolve()


def test_decision_is_immutable_and_tracks_selected_and_governing_versions():
    paid = fact(
        row_version=7, quota_limit=0,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    )
    pool = free(row_version=3)
    result = resolve(non_free_context=(paid,), free_pool=pool)
    assert result.entitlement_id == pool.id
    assert result.row_version == 3
    assert result.governing_entitlement_id == paid.id
    assert result.governing_row_version == 7
    with pytest.raises(FrozenInstanceError):
        result.quota_units = 0
