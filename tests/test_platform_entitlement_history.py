"""Local scoped history reads; no native PostgreSQL acceptance claim."""
# CON_B018_ENTITLEMENT_HISTORY_READ_V1
from dataclasses import asdict, replace
from datetime import timedelta
import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.dialects import postgresql

from database.repositories.platform_entitlement_history import (
    BOOTSTRAP_EVENT, PlatformEntitlementHistoryRepository,
)
from services.platform_entitlement_history import (
    GUARD_KEY, EntitlementHistoryValidationError, EntitlementHistoryUnavailable,
    EntitlementHistoryOperationError, PlatformEntitlementHistoryService,
)
from services.platform_entitlement_lifecycle import EntitlementSuspendRequest
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_entitlement_lifecycle import lifecycle_case, seed


class LocalHistoryRepository(PlatformEntitlementHistoryRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


@pytest.fixture
def history_case(lifecycle_case):
    c = lifecycle_case
    c.history_entitlement = uuid4()
    c.history_repository = LocalHistoryRepository(c.session)
    for name in ("table", "tenants", "modules", "suites", "suite_modules"):
        setattr(c.history_repository, name, getattr(c.lifecycle_repository, name))
    c.history_repository.audits = c.audits
    c.history_service = PlatformEntitlementHistoryService(
        session=c.session, repository=c.history_repository, admin_policy=c.policy,
    )
    return c


def add(c, *, identifier=None, payload=None, **changes):
    values = {
        "id": identifier or uuid4(),
        "tenant_id": c.target, "user_id": c.actor.user_id,
        "event_type": "platform_module_access_suspended",
        "entity_type": "module_entitlement",
        "entity_id": c.history_entitlement,
        "payload": {
            "module_code": "CONSTRUCTION", "module_id": str(c.module),
            "previous_status": "ACTIVE", "status": "SUSPENDED",
            "previous_row_version": 1, "row_version": 2,
            "reason": "Recorded history reason",
        } if payload is None else payload,
        "platform": "api", "trace_id": "history-test",
        "created_at": NOW.replace(tzinfo=None),
        **changes,
    }
    c.sync.execute(insert(c.audits).values(**values))
    return values["id"]


def seal(c):
    c.sync.commit()
    c.sync.begin()


async def read(c, **changes):
    return await c.history_service.read(
        actor=c.actor, **{"tenant_id": c.target, **changes},
    )


def audit_count(c):
    return len(c.sync.execute(select(c.audits)).all())


@pytest.mark.asyncio
async def test_actual_lifecycle_audit_is_read_without_using_current_resource(history_case):
    c = history_case
    before = seed(c)
    await c.lifecycle_service.suspend(
        actor=c.actor,
        request=EntitlementSuspendRequest(
            c.target, before["id"], 1, "Recorded suspension",
        ),
    )
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == before["id"],
    ).values(status="CANCELLED", row_version=99, quota_override=999))
    c.session.statements.clear()
    transaction = c.sync.get_transaction()
    page = await read(c, entitlement_id=before["id"])
    assert len(page.items) == 1
    item = page.items[0]
    assert item.recorded_before == {"status": "ACTIVE", "row_version": 1}
    assert item.recorded_after["status"] == "SUSPENDED"
    assert item.recorded_after["row_version"] == 2
    assert item.recorded_after["quota_override"] == 25
    assert item.actor_user_id == c.actor.user_id
    assert item.reason == "Recorded suspension"
    assert c.sync.get_transaction() is transaction
    assert all(statement.is_select for statement in c.session.statements)
    assert audit_count(c) == 1


@pytest.mark.asyncio
async def test_scope_excludes_foreign_modules_tenants_and_unrelated_logs(history_case):
    c = history_case
    wanted = add(c)
    add(c, tenant_id=c.actor.tenant_id)
    add(c, payload={
        "module_code": "OTHER", "module_id": str(c.module), "status": "ACTIVE",
    })
    add(c, payload={
        "module_code": "CONSTRUCTION", "module_id": str(uuid4()), "status": "ACTIVE",
    })
    add(c, event_type="unrelated_admin_action")
    add(c, entity_type="payment")
    seal(c)
    page = await read(c)
    assert [item.id for item in page.items] == [wanted]
    assert audit_count(c) == 6


@pytest.mark.asyncio
async def test_explicit_entitlement_filter_does_not_join_current_entitlements(history_case):
    c = history_case
    wanted = add(c)
    add(c, entity_id=uuid4())
    seal(c)
    page = await read(c, entitlement_id=c.history_entitlement)
    assert [item.id for item in page.items] == [wanted]
    assert page.items[0].entitlement_id == c.history_entitlement


@pytest.mark.asyncio
async def test_stable_keyset_pages_for_identical_timestamps(history_case):
    c = history_case
    for number in range(1, 6):
        add(c, identifier=UUID(int=number))
    seal(c)
    first = await read(c, limit=2)
    assert [item.id.int for item in first.items] == [5, 4]
    add(c, identifier=UUID(int=6), created_at=(NOW + timedelta(seconds=1)).replace(tzinfo=None))
    second = await read(c, limit=2, after_id=first.next_after_id)
    third = await read(c, limit=2, after_id=second.next_after_id)
    assert [item.id.int for item in second.items] == [3, 2]
    assert [item.id.int for item in third.items] == [1]
    assert third.next_after_id is None


@pytest.mark.asyncio
async def test_cursor_cannot_select_another_scope(history_case):
    c = history_case
    foreign = add(c, tenant_id=c.actor.tenant_id)
    seal(c)
    with pytest.raises(EntitlementHistoryValidationError):
        await read(c, after_id=foreign)


@pytest.mark.asyncio
async def test_legacy_missing_values_are_not_invented(history_case):
    c = history_case
    add(c, event_type="platform_module_access_granted", payload={
        "module_code": "CONSTRUCTION", "module_id": str(c.module),
        "status": "ACTIVE", "source_type": "MANUAL_FREE",
    })
    seal(c)
    item = (await read(c)).items[0]
    assert item.recorded_before == {}
    assert item.recorded_after == {"status": "ACTIVE", "source_type": "MANUAL_FREE"}
    assert "row_version" not in item.recorded_after
    assert "quota_limit" not in item.recorded_after


@pytest.mark.asyncio
async def test_explicit_null_previous_end_remains_distinct_from_absence(history_case):
    c = history_case
    add(c, event_type="platform_module_access_shortened", payload={
        "module_code": "CONSTRUCTION", "module_id": str(c.module),
        "previous_valid_until": None,
        "valid_until": (NOW + timedelta(days=30)).isoformat(),
    })
    seal(c)
    item = (await read(c)).items[0]
    assert item.recorded_before == {"valid_until": None}
    assert item.recorded_after["valid_until"] == (NOW + timedelta(days=30)).isoformat()


@pytest.mark.asyncio
async def test_bootstrap_free_pool_is_linked_only_by_recorded_identifier(history_case):
    c = history_case
    add(c, event_type=BOOTSTRAP_EVENT, entity_type="tenant", entity_id=c.target, payload={
        "operation": "construction_onboarding", "suite_code": "construction",
        "module_codes": ["construction.core"],
        "initial_free_pool_id": str(c.free_id), "initial_free_quota": 10,
    })
    seal(c)
    item = (await read(c, entitlement_id=c.free_id)).items[0]
    assert item.entitlement_id == c.free_id
    assert item.event_type == BOOTSTRAP_EVENT
    assert item.module_id is None
    assert item.recorded_before == {}
    assert item.recorded_after == {"quota_limit": 10}


@pytest.mark.asyncio
async def test_old_bootstrap_without_explicit_pool_link_is_not_reconstructed(history_case):
    c = history_case
    add(c, event_type=BOOTSTRAP_EVENT, entity_type="tenant", entity_id=c.target, payload={
        "operation": "construction_onboarding", "suite_code": "construction",
        "module_codes": ["construction.core"],
    })
    seal(c)
    assert (await read(c)).items == ()


@pytest.mark.asyncio
async def test_raw_provider_data_and_unknown_payload_fields_are_not_exposed(history_case):
    c = history_case
    add(c, payload={
        "module_code": "CONSTRUCTION", "module_id": str(c.module),
        "status": "ACTIVE",
        "raw_provider_payload": {"secret": "do-not-expose-test-secret"},
        "source_reference": "do-not-expose-test-secret",
        "payment_reference": "do-not-expose-test-secret",
    })
    seal(c)
    encoded = json.dumps(asdict(await read(c)), default=str)
    assert "do-not-expose-test-secret" not in encoded
    assert "raw_provider_payload" not in encoded


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin", "client"])
async def test_only_existing_canonical_superadmin_authority_reads_history(history_case, role):
    c = history_case
    add(c)
    seal(c)
    c.fresh = replace(c.fresh, roles=(role,))
    c.history_repository.list_history = AsyncMock(wraps=c.history_repository.list_history)
    with pytest.raises(SubscriptionAdminDenied):
        await read(c)
    c.history_repository.list_history.assert_not_awaited()
    assert audit_count(c) == 1


@pytest.mark.asyncio
async def test_authority_is_rechecked_after_history_query(history_case):
    c = history_case
    add(c)
    seal(c)
    original = c.history_repository.list_history

    async def revoked(**values):
        rows = await original(**values)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return rows

    c.history_repository.list_history = revoked
    with pytest.raises(SubscriptionAdminDenied):
        await read(c)
    assert audit_count(c) == 1
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_corrupt_lookahead_cannot_escape_validation(history_case):
    c = history_case
    add(c, identifier=UUID(int=3))
    add(c, identifier=UUID(int=2))
    add(c, identifier=UUID(int=1), payload={
        "module_code": "CONSTRUCTION", "module_id": str(c.module),
        "status": {"invalid": True},
    })
    seal(c)
    with pytest.raises(EntitlementHistoryOperationError):
        await read(c, limit=2)
    assert audit_count(c) == 3


@pytest.mark.asyncio
async def test_reader_cannot_commit_even_if_port_swallows_commit_error(history_case):
    c = history_case
    add(c)
    seal(c)
    original = c.history_repository.list_history

    async def commit_attempt(**values):
        rows = await original(**values)
        try:
            c.sync.commit()
        except EntitlementHistoryOperationError:
            pass
        return rows

    c.history_repository.list_history = commit_attempt
    with pytest.raises(EntitlementHistoryOperationError):
        await read(c)
    assert audit_count(c) == 1


@pytest.mark.asyncio
async def test_soft_deleted_organization_history_is_preserved(history_case):
    c = history_case
    wanted = add(c)
    c.sync.execute(update(c.tenants).where(c.tenants.c.id == c.target).values(status="deleted"))
    seal(c)
    assert [item.id for item in (await read(c)).items] == [wanted]


@pytest.mark.asyncio
async def test_missing_organization_is_unavailable(history_case):
    with pytest.raises(EntitlementHistoryUnavailable):
        await read(history_case, tenant_id=uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [True, 0, 101])
async def test_invalid_page_size_is_rejected_before_sql(history_case, limit):
    c = history_case
    executions = c.session.executions
    with pytest.raises(EntitlementHistoryValidationError):
        await read(c, limit=limit)
    assert c.session.executions == executions


def test_native_history_query_is_scoped_and_has_no_entitlement_join(history_case):
    c = history_case
    repository = PlatformEntitlementHistoryRepository(c.session)
    statement = repository.history_statement(
        tenant_id=c.target, module_id=c.module, entitlement_id=c.free_id,
        after_id=uuid4(), limit=21,
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "event_logs.tenant_id =" in sql
    assert "event_logs.entity_id =" in sql
    assert "ORDER BY event_logs.created_at DESC, event_logs.id DESC" in sql
    assert "module_entitlements" not in sql
    assert "UPDATE " not in sql and "INSERT " not in sql
