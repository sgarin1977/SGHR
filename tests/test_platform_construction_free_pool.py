"""Atomic initial allocation in local bootstrap; no native PG acceptance."""
import asyncio
import json
from types import MethodType
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import (
    CheckConstraint, Column, MetaData, Table, insert, select, text, update,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex

from database.models import PlatformModuleEntitlement
from database.repositories.platform_organization_bootstrap import (
    PlatformOrganizationBootstrapRepository,
)
from services.platform_organization_bootstrap import (
    OrganizationBootstrapError, RECEIPT_FIELDS,
)
from test_platform_organization_bootstrap import case, run, counts
from test_platform_organization_creation_policy import release_case
from test_platform_construction_onboarding import onboarding_case, assignment_counts


@pytest.fixture
def free_bootstrap(onboarding_case):
    c = onboarding_case
    metadata = MetaData()
    columns = [
        Column(
            source.name, source.type.copy(),
            primary_key=source.primary_key, nullable=source.nullable,
        )
        for source in PlatformModuleEntitlement.__table__.columns
    ]
    c.pool_table = Table(
        "module_entitlements", metadata, *columns,
        CheckConstraint(
            "module_code <> 'CONSTRUCTION' OR source_type <> 'FREE' OR "
            "(quota_override IS NOT NULL AND quota_override = 10)",
            name="local_construction_free_quota",
        ),
    )
    # Isolated local schema. PostgreSQL RLS/FKs/row locks are not emulated.
    metadata.create_all(c.sync.get_bind())
    c.sync.execute(text(
        "CREATE UNIQUE INDEX local_construction_free_pool "
        "ON module_entitlements(tenant_id,module_code) "
        "WHERE module_code='CONSTRUCTION' AND source_type='FREE'"
    ))
    c.sync.commit()
    c.sync.begin()

    # Use the actual production allocation method. Only require_runtime remains
    # the explicit SQLite adapter already declared by the bootstrap fixture.
    actual = MethodType(
        PlatformOrganizationBootstrapRepository.ensure_initial_construction_free_pool,
        c.repo,
    )
    c.repo.ensure_initial_construction_free_pool = AsyncMock(wraps=actual)
    return c


def pools(c):
    return c.sync.execute(
        select(c.pool_table).order_by(c.pool_table.c.id)
    ).mappings().all()


@pytest.mark.asyncio
async def test_new_organization_owner_membership_pool_audit_and_receipt_share_commit(free_bootstrap):
    c = free_bootstrap
    response = await run(c)
    assert set(response) == RECEIPT_FIELDS
    rows = pools(c)
    assert len(rows) == 1
    pool = rows[0]
    assert pool["tenant_id"] == UUID(response["id"])
    assert pool["module_id"] == c.catalogue_core.id
    assert pool["created_by_user_id"] == c.user
    assert pool["module_code"] == "CONSTRUCTION"
    assert pool["source_type"] == pool["status"] == "FREE"
    assert pool["quota_override"] == 10 and pool["row_version"] == 1
    assert pool["plan_id"] is None and pool["valid_until"] is None
    assert pool["post_expiry_policy"] == "REQUIRE_SUBSCRIPTION"
    assert counts(c) == (1, 1, 1, 1, 1, 0)
    assert assignment_counts(c) == (1, 1, 1)
    audit = json.loads(c.sync.execute(text(
        "SELECT payload FROM probe_audit"
    )).scalar_one())
    assert audit["payload"]["initial_free_pool_id"] == str(pool["id"])
    assert audit["payload"]["initial_free_quota"] == 10
    assert c.session.commits == 1 and c.session.rollbacks == 0


@pytest.mark.asyncio
async def test_receipt_replay_never_restores_cancelled_pool_or_issues_another(free_bootstrap):
    c = free_bootstrap
    first = await run(c)
    c.sync.execute(update(c.pool_table).values(status="CANCELLED", row_version=2))
    c.sync.commit()
    before = pools(c)
    replay = await run(c)
    assert replay == first
    assert pools(c) == before
    assert len(pools(c)) == 1 and pools(c)[0]["status"] == "CANCELLED"
    c.repo.ensure_initial_construction_free_pool.assert_awaited_once()
    c.events.create_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_existing_pool_is_shared_and_not_reset_for_another_user(free_bootstrap):
    c = free_bootstrap
    response = await run(c)
    c.sync.execute(update(c.pool_table).values(status="SUSPENDED", row_version=2))
    c.sync.commit()
    before = pools(c)
    commits = c.session.commits
    value = await c.repo.ensure_initial_construction_free_pool(
        tenant_id=UUID(response["id"]), user_id=uuid4(), as_of=c.now,
    )
    assert value.created is False
    assert value.id == before[0]["id"]
    assert value.created_by_user_id == c.user
    assert value.status == "SUSPENDED" and value.row_version == 2
    assert pools(c) == before and c.session.commits == commits
    c.events.create_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_each_organization_gets_its_own_ten_not_each_user_request(free_bootstrap):
    c = free_bootstrap
    first = await run(c)
    second = await run(c, idempotency_key="another-organization")
    rows = pools(c)
    assert {row["tenant_id"] for row in rows} == {
        UUID(first["id"]), UUID(second["id"]),
    }
    assert len(rows) == 2 and all(row["quota_override"] == 10 for row in rows)
    assert c.repo.ensure_initial_construction_free_pool.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["pool", "audit", "complete", "commit", "cancel"])
async def test_real_pool_and_all_bootstrap_writes_roll_back_together(free_bootstrap, failure):
    c = free_bootstrap
    if failure == "commit":
        c.session.fail_commit = True
    elif failure in ("pool", "cancel"):
        original = c.repo.ensure_initial_construction_free_pool

        async def fail_after_pool(**values):
            await original(**values)
            if failure == "cancel":
                raise asyncio.CancelledError()
            raise RuntimeError("Failure after real pool flush.")

        c.repo.ensure_initial_construction_free_pool = fail_after_pool
    else:
        target, method = (
            (c.events, "create_event") if failure == "audit"
            else (c.idempotency, "complete")
        )
        original = getattr(target, method)

        async def fail_after_write(**values):
            await original(**values)
            raise RuntimeError("Failure after real local write.")

        setattr(target, method, fail_after_write)

    expected = asyncio.CancelledError if failure == "cancel" else OrganizationBootstrapError
    with pytest.raises(expected):
        await run(c)
    assert pools(c) == []
    assert counts(c) == (0, 0, 0, 0, 0, 0)
    assert assignment_counts(c) == (0, 0, 0)
    assert c.session.commits == 0 and c.session.rollbacks == 1


@pytest.mark.asyncio
async def test_local_unique_guard_applies_even_after_cancellation(free_bootstrap):
    c = free_bootstrap
    await run(c)
    row = dict(pools(c)[0])
    c.sync.execute(update(c.pool_table).values(status="CANCELLED", row_version=2))
    c.sync.commit()
    row["id"] = uuid4()
    with pytest.raises(IntegrityError):
        c.sync.execute(insert(c.pool_table).values(**row))
    c.sync.rollback()
    assert len(pools(c)) == 1 and pools(c)[0]["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_manual_free_source_is_not_a_second_initial_pool(free_bootstrap):
    c = free_bootstrap
    await run(c)
    row = dict(pools(c)[0])
    row.update(id=uuid4(), source_type="MANUAL_FREE", status="ACTIVE", quota_override=25)
    c.sync.execute(insert(c.pool_table).values(**row))
    c.sync.commit()
    rows = pools(c)
    assert len(rows) == 2
    assert sum(row["source_type"] == "FREE" for row in rows) == 1


@pytest.mark.asyncio
async def test_runtime_repository_still_rejects_sqlite_without_explicit_adapter(free_bootstrap):
    c = free_bootstrap
    repository = PlatformOrganizationBootstrapRepository(c.session)
    with pytest.raises(RuntimeError):
        await repository.ensure_initial_construction_free_pool(
            tenant_id=uuid4(), user_id=c.user, as_of=c.now,
        )
    assert pools(c) == []


def test_model_free_pool_index_is_construction_only_and_independent_of_status():
    table = PlatformModuleEntitlement.__table__
    index = next(
        value for value in table.indexes
        if value.name == "uq_module_entitlements_free_pool"
    )
    ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert "UNIQUE INDEX" in ddl
    assert "(tenant_id, module_code)" in ddl
    predicate = ddl.split("WHERE", 1)[1]
    assert "module_code = 'CONSTRUCTION'" in predicate
    assert "source_type = 'FREE'" in predicate
    assert "status" not in predicate
    assert len(table.constraints) == 17
