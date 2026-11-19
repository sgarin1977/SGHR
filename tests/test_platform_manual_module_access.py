"""Local manual grant/audit atomicity; no production or native commit claims."""
# CON_B007_MANUAL_MODULE_ACCESS_SERVICE_V1
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import (
    Column, DateTime, JSON, MetaData, Table, Text, Uuid,
    func, insert, select, update,
)
from sqlalchemy.dialects import postgresql

from database.models import EventLog, PlatformModuleEntitlement
from database.repositories.event import EventRepository
from database.repositories.platform_manual_module_access import (
    PlatformManualModuleAccessRepository,
)
from database.repositories.platform_subscription_admin import SubscriptionAdminStorageError
from services.platform_subscription_admin import SubscriptionAdminDenied
from services.platform_manual_module_access import (
    GUARD_KEY, MANUAL_SOURCES, ManualModuleAccessRequest,
    ManualModuleAccessValidationError, ManualModuleAccessTargetUnavailable,
    ManualModuleAccessOperationError, PlatformManualModuleAccessService,
    build_platform_manual_module_access_service,
)
from test_platform_subscription_admin import admin_case
from test_platform_subscription_plans import LocalUTC

NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)


# CON_B007_NULLABLE_TEST_TIMESTAMP_V1
class NullableLocalUTC(LocalUTC):
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return super().process_bind_param(value, dialect)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return super().process_result_value(value, dialect)


class LocalAccessRepository(PlatformManualModuleAccessRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


@pytest.fixture
def access_case(admin_case):
    c = admin_case
    metadata = MetaData()
    tenants = Table(
        "tenants", metadata,
        Column("id", Uuid, primary_key=True), Column("status", Text, nullable=False),
    )
    modules = Table(
        "modules", metadata,
        Column("id", Uuid, primary_key=True), Column("code", Text, nullable=False),
    )
    suites = Table(
        "suites", metadata,
        Column("id", Uuid, primary_key=True), Column("code", Text, nullable=False),
    )
    links = Table(
        "suite_modules", metadata,
        Column("id", Uuid, primary_key=True),
        Column("module_id", Uuid), Column("suite_id", Uuid),
    )
    entitlements = Table(
        "module_entitlements", metadata,
        *[
            Column(
                source.name,
                NullableLocalUTC() if isinstance(source.type, DateTime) else source.type.copy(),
                primary_key=source.primary_key, nullable=source.nullable,
            )
            for source in PlatformModuleEntitlement.__table__.columns
        ],
    )
    audits = Table(
        "event_logs", metadata,
        *[
            Column(
                source.name,
                JSON() if isinstance(source.type, JSON) else source.type.copy(),
                primary_key=source.primary_key, nullable=source.nullable,
            )
            for source in EventLog.__table__.columns
        ],
    )
    metadata.create_all(c.sync.get_bind())
    c.target, c.module, c.suite, c.free_id = uuid4(), uuid4(), uuid4(), uuid4()
    c.sync.execute(insert(tenants), [
        {"id": c.actor.tenant_id, "status": "active"},
        {"id": c.target, "status": "active"},
    ])
    c.sync.execute(insert(modules).values(id=c.module, code="construction.core"))
    c.sync.execute(insert(suites).values(id=c.suite, code="construction"))
    c.sync.execute(insert(links).values(
        id=uuid4(), module_id=c.module, suite_id=c.suite,
    ))
    c.initial = {
        "id": c.free_id, "tenant_id": c.target, "module_id": c.module,
        "module_code": "CONSTRUCTION", "plan_id": None, "status": "FREE",
        "source_type": "FREE", "valid_from": NOW, "valid_until": None,
        "quota_override": 10, "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
        "created_by_user_id": c.actor.user_id, "reason": "Initial free pool",
        "notes": None, "row_version": 1, "created_at": NOW, "updated_at": NOW,
    }
    c.sync.execute(insert(entitlements).values(**c.initial))
    c.sync.commit()
    c.sync.begin()
    c.session.sync_session = c.sync
    c.session.add = c.sync.add

    async def flush():
        c.sync.flush()

    c.session.flush = flush
    c.access_repository = LocalAccessRepository(c.session)
    c.access_repository.table = entitlements
    c.access_repository.tenants = tenants
    c.access_repository.modules = modules
    c.access_repository.suites = suites
    c.access_repository.suite_modules = links
    c.events = EventRepository(c.session)
    c.entitlements, c.audits, c.tenants = entitlements, audits, tenants
    c.service = PlatformManualModuleAccessService(
        session=c.session, repository=c.access_repository,
        admin_policy=c.policy, events=c.events, now_provider=lambda: NOW,
    )
    return c


def request(c, **changes):
    values = {
        "tenant_id": c.target, "source_type": "MANUAL_FREE",
        "valid_from": NOW, "valid_until": NOW + timedelta(days=90),
        "quota_mode": "LIMITED", "quota_limit": 25,
        "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
        "reason": "Explicit approved access", "notes": None,
    }
    values.update(changes)
    return ManualModuleAccessRequest(**values)


async def grant(c, **changes):
    return await c.service.create(
        actor=c.actor, request=request(c, **changes), trace_id="manual-access-test",
    )


def count(c, table):
    return c.sync.scalar(select(func.count()).select_from(table))


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", sorted(MANUAL_SOURCES))
@pytest.mark.parametrize("mode,limit", [("LIMITED", 25), ("UNLIMITED", None)])
async def test_manual_selection_and_correlated_audit_share_caller_transaction(
    access_case, source_type, mode, limit,
):
    c = access_case
    transaction = c.sync.get_transaction()
    result = await grant(c, source_type=source_type, quota_mode=mode, quota_limit=limit)
    state = result.entitlement
    assert state.tenant_id == c.target != c.actor.tenant_id
    assert state.module_id == c.module and state.module_code == "CONSTRUCTION"
    assert state.status == "ACTIVE" and state.source_type == source_type
    assert state.quota_override == limit and state.plan_id is None
    assert state.created_by_user_id == c.actor.user_id and state.row_version == 1
    assert state.valid_until == NOW + timedelta(days=90)
    audit = c.sync.execute(select(c.audits)).mappings().one()
    assert audit["id"] == result.audit_event_id
    assert audit["tenant_id"] == c.target and audit["user_id"] == c.actor.user_id
    assert audit["entity_id"] == state.id
    assert audit["event_type"] == "platform_module_access_granted"
    assert audit["payload"]["quota_mode"] == mode
    assert audit["payload"]["quota_limit"] == limit
    assert audit["payload"]["reason"] == state.reason
    assert c.sync.execute(select(c.entitlements).where(
        c.entitlements.c.id == c.free_id,
    )).mappings().one() == c.initial
    assert c.sync.get_transaction() is transaction
    assert GUARD_KEY not in c.sync.info
    c.sync.rollback()
    assert count(c, c.entitlements) == 1 and count(c, c.audits) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 2**63 - 1])
async def test_exact_limited_boundaries_are_preserved(access_case, limit):
    result = await grant(access_case, quota_limit=limit)
    assert type(result.entitlement.quota_override) is int
    assert result.entitlement.quota_override == limit


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"quota_limit": None}, {"quota_limit": True},
    {"quota_limit": -1}, {"quota_limit": 2**63},
    {"quota_mode": "UNLIMITED", "quota_limit": 10},
    {"quota_mode": "AUTO"},
    {"source_type": "FREE"}, {"source_type": "PAID_AUTOMATIC"},
    {"source_type": "PAID_OFFLINE"},
    {"reason": "  "}, {"reason": "x" * 4001},
    {"valid_from": NOW.replace(tzinfo=None)},
    {"valid_until": NOW},
    {"post_expiry_policy": "AUTO"},
])
async def test_invalid_or_unapproved_parameters_write_nothing(access_case, changes):
    c = access_case
    with pytest.raises(ManualModuleAccessValidationError):
        await grant(c, **changes)
    assert count(c, c.entitlements) == 1 and count(c, c.audits) == 0


@pytest.mark.asyncio
async def test_caller_claim_cannot_replace_the_canonical_administrator(access_case):
    c = access_case
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(SubscriptionAdminDenied):
        await grant(c)
    assert count(c, c.entitlements) == 1 and count(c, c.audits) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_deleted_target_has_no_access_or_audit(access_case, missing):
    c = access_case
    target = uuid4() if missing else c.target
    if not missing:
        c.sync.execute(update(c.tenants).where(
            c.tenants.c.id == c.target,
        ).values(status="deleted"))
        c.sync.commit()
        c.sync.begin()
    with pytest.raises(ManualModuleAccessTargetUnavailable):
        await grant(c, tenant_id=target)
    assert count(c, c.entitlements) == 1 and count(c, c.audits) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "audit", "cancel", "revoked_after_audit", "commit", "caught_commit",
])
async def test_domain_and_mandatory_audit_roll_back_together(access_case, failure):
    c = access_case
    original = c.events.create_event

    async def failed(**values):
        audit = await original(**values)
        if failure == "audit":
            raise RuntimeError("Private audit failure")
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "revoked_after_audit":
            c.sync.execute(update(c.roles).values(status="revoked"))
        if failure == "commit":
            c.sync.commit()
        if failure == "caught_commit":
            try:
                c.sync.commit()
            except ManualModuleAccessOperationError:
                pass
        return audit

    c.events.create_event = AsyncMock(side_effect=failed)
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else SubscriptionAdminDenied if failure == "revoked_after_audit"
        else ManualModuleAccessOperationError
    )
    with pytest.raises(expected):
        await grant(c)
    assert count(c, c.entitlements) == 1 and count(c, c.audits) == 0
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_changed_returned_entitlement_context_is_rejected(access_case):
    c = access_case
    original = c.access_repository.insert_access

    async def wrong(**values):
        row = dict(await original(**values))
        row["tenant_id"] = c.actor.tenant_id
        return row

    c.access_repository.insert_access = AsyncMock(side_effect=wrong)
    with pytest.raises(ManualModuleAccessOperationError):
        await grant(c)
    assert count(c, c.entitlements) == 1 and count(c, c.audits) == 0


@pytest.mark.asyncio
async def test_native_registration_query_locks_the_canonical_binding(access_case):
    c = access_case
    c.session.statements.clear()
    result = await c.access_repository.lock_registration()
    assert result["module_id"] == c.module
    sql = str(c.session.statements[-1].compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    ))
    assert "construction.core" in sql and "construction" in sql
    assert "FOR SHARE OF modules, suites, suite_modules" in sql


@pytest.mark.asyncio
async def test_production_write_repository_requires_postgresql(access_case):
    c = access_case
    repository = PlatformManualModuleAccessRepository(c.session)
    with pytest.raises(SubscriptionAdminStorageError):
        await repository.require_runtime()


def test_factory_is_single_session_and_opens_no_connection(access_case):
    c = access_case
    before = c.session.executions
    service = build_platform_manual_module_access_service(c.session)
    assert service.repository.session is c.session
    assert service.admin_policy.session is c.session
    assert service.events.session is c.session
    assert c.session.executions == before
    with pytest.raises(ValueError):
        PlatformManualModuleAccessService(
            session=c.session, repository=c.access_repository,
            admin_policy=c.policy,
            events=NS(session=object(), create_event=AsyncMock()),
        )


@pytest.mark.asyncio
async def test_open_ended_manual_access_preserves_null_period(access_case):
    c = access_case
    result = await grant(c, valid_until=None)
    assert result.entitlement.valid_until is None
    stored = c.sync.execute(select(c.entitlements).where(
        c.entitlements.c.id == result.entitlement.id,
    )).mappings().one()
    assert stored["valid_until"] is None
    audit = c.sync.execute(select(c.audits)).mappings().one()
    assert audit["payload"]["valid_until"] is None
