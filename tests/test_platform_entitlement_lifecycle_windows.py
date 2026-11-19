"""Local lifecycle exclusivity, rollback and registered HTTP checks.

No native PostgreSQL concurrency or deployed acceptance claim.
"""
# CON_B017_WINDOW_INTEGRATION_20261118_V1
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from database.repositories.platform_manual_module_access import EntitlementWindowConflict
from services.platform_entitlement_lifecycle import (
    EntitlementRevokeRequest,
    EntitlementLifecycleConflict,
    EntitlementLifecycleOperationError,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_entitlement_lifecycle import (
    lifecycle_case, seed, stored, audits, suspend,
)
from test_platform_entitlement_resume import resume, resuming_service
from test_platform_entitlement_period import period_case, change, period_service
from test_platform_manual_module_access_workflow import workflow_case
from test_platform_entitlement_lifecycle_workflow import (
    lifecycle_workflow_case, receipts,
)
from test_platform_entitlement_lifecycle_http import (
    lifecycle_http, prepare, send,
)


def facts(c):
    tables = [c.entitlements, c.audits]
    if hasattr(c, "receipts"):
        tables.append(c.receipts)
    return {
        table.name: [
            dict(row) for row in c.sync.execute(
                select(table).order_by(table.c.id)
            ).mappings().all()
        ]
        for table in tables
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["MANUAL_FREE", "PAID_OFFLINE"])
@pytest.mark.parametrize("quota", [25, None])
async def test_resume_rejects_another_current_or_reserved_non_free_right(
    lifecycle_case, source, quota,
):
    c = lifecycle_case
    before = seed(c, status="SUSPENDED", source_type=source, quota_override=quota)
    seed(c, valid_from=NOW + timedelta(days=1))
    original = facts(c)
    with pytest.raises(EntitlementLifecycleConflict):
        await resume(c, before)
    assert facts(c) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [None, NOW + timedelta(hours=3)])
async def test_extension_cannot_enter_a_reserved_future_period(period_case, end):
    c = period_case
    before = seed(c, valid_until=NOW + timedelta(hours=1))
    seed(
        c, valid_from=NOW + timedelta(hours=2),
        valid_until=NOW + timedelta(days=1),
    )
    original = facts(c)
    with pytest.raises(EntitlementLifecycleConflict):
        await change(c, before, end)
    assert facts(c) == original


@pytest.mark.asyncio
async def test_shortening_can_remove_a_legacy_overlap_without_changing_quota(period_case):
    c = period_case
    before = seed(c)
    other = seed(c, valid_from=NOW + timedelta(days=2))
    transaction = c.sync.get_transaction()
    result = await change(c, before, NOW + timedelta(days=1))
    assert result.entitlement.id == before["id"]
    assert result.entitlement.quota_override == before["quota_override"]
    assert result.entitlement.valid_from == before["valid_from"]
    assert result.entitlement.source_type == before["source_type"]
    assert stored(c, other["id"]) == other
    assert c.sync.get_transaction() is transaction
    c.sync.rollback()
    assert stored(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_extension_of_expired_right_cannot_restore_parallel_access(period_case):
    c = period_case
    before = seed(
        c, status="EXPIRED",
        valid_from=NOW - timedelta(days=2),
        valid_until=NOW - timedelta(days=1),
    )
    seed(c)
    original = facts(c)
    with pytest.raises(EntitlementLifecycleConflict):
        await change(c, before, NOW + timedelta(days=30))
    assert facts(c) == original


@pytest.mark.asyncio
async def test_suspended_period_can_be_prepared_without_enabling_it(period_case):
    c = period_case
    before = seed(c, status="SUSPENDED")
    seed(c)
    c.period_repository.assert_non_free_window_available = AsyncMock(
        side_effect=AssertionError("Inactive edit must not reserve usable capacity."),
    )
    result = await change(c, before, NOW + timedelta(days=60))
    assert result.entitlement.status == "SUSPENDED"
    assert result.entitlement.quota_override == before["quota_override"]
    c.period_repository.assert_non_free_window_available.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["suspend", "revoke"])
async def test_capacity_reducing_actions_remain_available_with_legacy_overlap(
    lifecycle_case, operation,
):
    c = lifecycle_case
    before = seed(c)
    other = seed(c)
    c.lifecycle_repository.assert_non_free_window_available = AsyncMock(
        side_effect=AssertionError("Closing access must not require a free window."),
    )
    if operation == "suspend":
        result = await suspend(c, before)
        assert result.entitlement.status == "SUSPENDED"
    else:
        result = await c.lifecycle_service.revoke(
            actor=c.actor,
            request=EntitlementRevokeRequest(
                c.target, before["id"], before["row_version"],
                "Explicit administrative revocation",
            ),
        )
        assert result.entitlement.status == "CANCELLED"
    assert stored(c, other["id"]) == other
    c.lifecycle_repository.assert_non_free_window_available.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resume", "period"])
async def test_initial_free_pool_can_coexist_with_non_free_access(period_case, operation):
    c = period_case
    seed(c)
    before = dict(c.initial)
    if operation == "resume":
        before.update(status="SUSPENDED", row_version=2)
        c.sync.execute(update(c.entitlements).where(
            c.entitlements.c.id == c.free_id,
        ).values(status="SUSPENDED", row_version=2))
        c.sync.commit()
        c.sync.begin()
        service = c.lifecycle_service
        repository = c.lifecycle_repository
    else:
        service = c.period_service
        repository = c.period_repository
    repository.assert_non_free_window_available = AsyncMock(
        side_effect=AssertionError("FREE is not a second non-FREE right."),
    )
    result = (
        await resume(c, before, service=service)
        if operation == "resume"
        else await change(c, before, NOW + timedelta(days=60), service=service)
    )
    assert result.entitlement.id == c.free_id
    assert result.entitlement.source_type == "FREE"
    assert result.entitlement.status == "FREE"
    assert result.entitlement.quota_override == 10
    repository.assert_non_free_window_available.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("offset,allowed", [(49, False), (50, True)])
async def test_resume_reserves_the_remaining_grace_window(lifecycle_case, offset, allowed):
    c = lifecycle_case
    before = seed(
        c, status="SUSPENDED",
        valid_from=NOW - timedelta(days=1),
        valid_until=NOW - timedelta(seconds=10),
    )
    seed(c, valid_from=NOW + timedelta(seconds=offset))
    original = facts(c)
    service = resuming_service(c, grace=60)
    if allowed:
        result = await resume(c, before, service=service)
        assert result.entitlement.status == "GRACE_PERIOD"
        assert result.entitlement.quota_override == before["quota_override"]
    else:
        with pytest.raises(EntitlementLifecycleConflict):
            await resume(c, before, service=service)
        assert facts(c) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resume", "period"])
async def test_current_noop_and_stale_noop_do_not_invoke_window_mutation_checks(
    period_case, operation,
):
    c = period_case
    before = seed(c, row_version=3)
    repository = (
        c.lifecycle_repository if operation == "resume" else c.period_repository
    )
    repository.assert_non_free_window_available = AsyncMock(
        side_effect=AssertionError("No-op must not request new capacity."),
    )
    original = facts(c)
    result = (
        await resume(c, before) if operation == "resume"
        else await change(c, before, before["valid_until"])
    )
    assert result.changed is False
    assert result.audit_event_id is None
    with pytest.raises(EntitlementLifecycleConflict):
        if operation == "resume":
            await resume(c, before, expected_row_version=2)
        else:
            await change(c, before, before["valid_until"], expected_row_version=2)
    repository.assert_non_free_window_available.assert_not_awaited()
    assert facts(c) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resume", "period"])
@pytest.mark.parametrize("failure", ["false", "cancel", "authority", "clock"])
async def test_failed_post_lock_checks_cannot_change_access_or_audit(
    period_case, operation, failure,
):
    c = period_case
    before = seed(
        c, status="SUSPENDED" if operation == "resume" else "ACTIVE",
        valid_until=NOW + (
            timedelta(seconds=1) if operation == "resume" else timedelta(days=1)
        ),
    )
    clock = [NOW]
    if operation == "resume":
        repository = c.lifecycle_repository
        service = resuming_service(c, clock=lambda: clock[0])
        method = "resume"
    else:
        repository = c.period_repository
        service = period_service(c, clock=lambda: clock[0])
        method = "change_period"
    repository_method = getattr(repository, method)
    setattr(repository, method, AsyncMock(wraps=repository_method))
    original_guard = repository.assert_non_free_window_available
    original = facts(c)

    async def altered_guard(**kwargs):
        if failure == "false":
            return False
        if failure == "cancel":
            raise asyncio.CancelledError()
        result = await original_guard(**kwargs)
        if failure == "authority":
            c.sync.execute(update(c.roles).values(status="revoked"))
        else:
            clock[0] = NOW + timedelta(seconds=2)
        return result

    repository.assert_non_free_window_available = altered_guard
    expected = {
        "false": EntitlementLifecycleOperationError,
        "cancel": asyncio.CancelledError,
        "authority": SubscriptionAdminDenied,
        "clock": EntitlementLifecycleConflict,
    }[failure]
    with pytest.raises(expected):
        if operation == "resume":
            await resume(c, before, service=service)
        else:
            await change(c, before, NOW + timedelta(seconds=1), service=service)
    getattr(repository, method).assert_not_awaited()
    assert facts(c) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resume", "period"])
@pytest.mark.parametrize("key", [None, "lifecycle-window-key"])
async def test_http_conflict_preserves_versions_audit_and_receipts(
    lifecycle_http, operation, key,
):
    c = lifecycle_http
    if operation == "resume":
        prepare(c, status="SUSPENDED")
        seed(c)
    else:
        prepare(c, valid_until=NOW + timedelta(hours=1))
        seed(
            c, valid_from=NOW + timedelta(hours=2),
            valid_until=NOW + timedelta(days=90),
        )
    original = facts(c)
    response = await send(c, operation=operation, key=key)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ENTITLEMENT_CONFLICT"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert c.commits == 0
    assert receipts(c) == []
    assert facts(c) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resume", "period"])
async def test_successful_http_replay_does_not_request_another_window(
    lifecycle_http, operation,
):
    c = lifecycle_http
    if operation == "resume":
        prepare(c, status="SUSPENDED")
    first = await send(c, operation=operation)
    assert first.status_code == 200, first.text
    original = facts(c)
    repository = c.lifecycle_workflow_service.repository
    repository.assert_non_free_window_available = AsyncMock(
        side_effect=EntitlementWindowConflict("Must not run on receipt replay."),
    )
    replay = await send(c, operation=operation)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    repository.assert_non_free_window_available.assert_not_awaited()
    assert facts(c) == original
