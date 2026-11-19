"""Local expiration atomicity; no native lock or deployed-worker claims."""
# CON_B011_ENTITLEMENT_EXPIRATION_BATCH_V1
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.dialects import postgresql

from database.repositories.platform_entitlement_expiration import (
    EntitlementExpirationStorageError,
    PlatformEntitlementExpirationRepository,
)
from services.platform_entitlement_expiration import (
    GUARD_KEY,
    EntitlementExpirationOperationError,
    PlatformEntitlementExpirationService,
)
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW


class LocalExpirationRepository(PlatformEntitlementExpirationRepository):
    async def require_runtime(self):
        # Explicit local adapter; production has no SQLite fallback.
        assert self.session.get_bind().dialect.name == "sqlite"
        return self._transaction()


@pytest.fixture
def expiration_case(access_case):
    c = access_case
    c.expiration_repository = LocalExpirationRepository(c.session)
    c.expiration_repository.table = c.entitlements
    c.expiration_repository.modules = c.access_repository.modules
    c.expiration_repository.suites = c.access_repository.suites
    c.expiration_repository.links = c.access_repository.suite_modules
    return c


def service(c, *, grace=0, clock=None):
    return PlatformEntitlementExpirationService(
        session=c.session, repository=c.expiration_repository,
        events=c.events, grace_period_seconds=grace,
        now_provider=clock or (lambda: NOW),
    )


def seed(c, **changes):
    values = {
        **c.initial,
        "id": uuid4(),
        "status": "ACTIVE",
        "source_type": "MANUAL_FREE",
        "valid_from": NOW - timedelta(days=2),
        "valid_until": NOW,
        "created_at": NOW - timedelta(days=2),
        "updated_at": NOW - timedelta(days=2),
        **changes,
    }
    c.sync.execute(insert(c.entitlements).values(**values))
    c.sync.commit()
    c.sync.begin()
    return values


def row(c, identifier):
    return dict(c.sync.execute(
        select(c.entitlements).where(c.entitlements.c.id == identifier)
    ).mappings().one())


def audits(c):
    return c.sync.execute(select(c.audits)).mappings().all()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
@pytest.mark.parametrize("grace, end_offset, expected", [
    (0, 0, "EXPIRED"),
    (60, 0, "GRACE_PERIOD"),
    (60, -59, "GRACE_PERIOD"),
    (60, -60, "EXPIRED"),
])
async def test_transition_preserves_access_fields_and_correlates_system_audit(
    expiration_case, policy, grace, end_offset, expected,
):
    c = expiration_case
    before = seed(
        c, post_expiry_policy=policy,
        valid_until=NOW + timedelta(seconds=end_offset),
    )
    transaction = c.sync.get_transaction()
    result = await service(c, grace=grace).run_batch()
    assert len(result) == 1
    changed = row(c, before["id"])
    assert changed == {
        **before, "status": expected, "row_version": 2, "updated_at": NOW,
    }
    assert result[0].entitlement.id == before["id"]
    assert result[0].entitlement.status == expected
    audit = audits(c)
    assert len(audit) == 1
    assert audit[0]["id"] == result[0].audit_event_id
    assert audit[0]["tenant_id"] == before["tenant_id"]
    assert audit[0]["user_id"] is None
    assert audit[0]["entity_id"] == before["id"]
    assert audit[0]["platform"] == "worker"
    assert audit[0]["payload"]["previous_status"] == "ACTIVE"
    assert audit[0]["payload"]["status"] == expected
    assert audit[0]["payload"]["post_expiry_policy"] == policy
    assert row(c, c.free_id) == c.initial
    assert c.sync.get_transaction() is transaction
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_repeat_during_grace_is_noop_then_exact_boundary_expires(expiration_case):
    c = expiration_case
    before = seed(c)
    first = await service(c, grace=60).run_batch()
    assert first[0].entitlement.status == "GRACE_PERIOD"
    c.sync.commit()
    c.sync.begin()
    assert await service(c, grace=60).run_batch() == ()
    assert len(audits(c)) == 1
    assert row(c, before["id"])["row_version"] == 2

    final = await service(
        c, grace=60, clock=lambda: NOW + timedelta(seconds=60),
    ).run_batch()
    assert final[0].entitlement.status == "EXPIRED"
    assert final[0].entitlement.row_version == 3
    assert len(audits(c)) == 2
    c.sync.commit()
    c.sync.begin()
    assert await service(
        c, grace=60, clock=lambda: NOW + timedelta(seconds=61),
    ).run_batch() == ()
    assert len(audits(c)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"valid_until": None},
    {"valid_until": NOW + timedelta(seconds=1)},
    {"status": "SUSPENDED"},
    {"status": "CANCELLED"},
    {"status": "EXPIRED"},
    {"module_code": "OTHER"},
    {"module_id": uuid4()},
])
async def test_unrelated_open_ended_future_and_terminal_rights_are_untouched(
    expiration_case, changes,
):
    c = expiration_case
    before = seed(c, **changes)
    assert await service(c).run_batch() == ()
    assert row(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_grace_rows_do_not_starve_other_due_rows(expiration_case):
    c = expiration_case
    waiting = seed(
        c, status="GRACE_PERIOD",
        valid_until=NOW - timedelta(seconds=1),
    )
    due = seed(c)
    result = await service(c, grace=1000).run_batch(limit=1)
    assert len(result) == 1
    assert result[0].entitlement.id == due["id"]
    assert row(c, waiting["id"]) == waiting


@pytest.mark.asyncio
async def test_finite_free_right_can_expire_without_restoring_quota(expiration_case):
    c = expiration_case
    before = seed(c, status="FREE", source_type="FREE")
    result = await service(c).run_batch()
    assert result[0].previous_status == "FREE"
    assert row(c, before["id"])["status"] == "EXPIRED"
    assert row(c, before["id"])["quota_override"] == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "wrong_audit"])
async def test_status_and_real_audit_roll_back_together(expiration_case, failure):
    c = expiration_case
    before = seed(c)
    original = c.events.create_event

    async def failing(**kwargs):
        audit = await original(**kwargs)
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "wrong_audit":
            audit.entity_id = uuid4()
            return audit
        raise RuntimeError("private audit failure")

    c.events.create_event = AsyncMock(side_effect=failing)
    expected = asyncio.CancelledError if failure == "cancel" else EntitlementExpirationOperationError
    with pytest.raises(expected):
        await service(c).run_batch()
    assert row(c, before["id"]) == before
    assert audits(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_caller_can_rollback_entitlements_and_audit(expiration_case):
    c = expiration_case
    before = seed(c)
    await service(c).run_batch()
    assert row(c, before["id"])["status"] == "EXPIRED"
    assert len(audits(c)) == 1
    await c.session.rollback()
    assert row(c, before["id"]) == before
    assert audits(c) == []


@pytest.mark.asyncio
async def test_intercepted_premature_commit_still_aborts_batch(expiration_case):
    c = expiration_case
    before = seed(c)
    original = c.expiration_repository.transition

    async def premature(**kwargs):
        result = await original(**kwargs)
        try:
            c.sync.commit()
        except EntitlementExpirationOperationError:
            pass
        return result

    c.expiration_repository.transition = premature
    with pytest.raises(EntitlementExpirationOperationError):
        await service(c).run_batch()
    assert row(c, before["id"]) == before
    assert audits(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_production_repository_has_no_sqlite_runtime_fallback(expiration_case):
    with pytest.raises(EntitlementExpirationStorageError):
        await PlatformEntitlementExpirationRepository(
            expiration_case.session,
        ).require_runtime()


def test_native_query_locks_only_entitlements_and_skips_locked_rows(expiration_case):
    statement = expiration_case.expiration_repository.due_statement(
        as_of=NOW, grace_period_seconds=60, limit=10,
    )
    sql = str(statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    ))
    assert "FOR UPDATE OF module_entitlements SKIP LOCKED" in sql
    assert "EXISTS" in sql
    assert "construction.core" in sql
    assert "CONSTRUCTION" in sql
    assert "GRACE_PERIOD" in sql
