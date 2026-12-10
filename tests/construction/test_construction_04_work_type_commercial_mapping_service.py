"""CON-039H resolution and project access using isolated local fixtures."""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_work_type_commercial_mappings import (
    CommercialMappingConflictError, CommercialMappingOperationError, CommercialMappingReferenceUnavailable,
    CommercialMappingValidationError,
    ConstructionWorkTypeCommercialMappingService,
)
from test_construction_02_tax_profiles import case
from test_construction_04_work_type_commercial_mappings import mapping, mapping_case


@pytest.fixture
def resolver_case(mapping_case):
    c = mapping_case
    c.session.get_transaction = c.sync.get_transaction
    c.project = NS(id=uuid4(), tenant_id=c.tenant, deleted_at=None)
    c.grant.role, c.grant.scope_type, c.grant.scope_id = "ESTIMATOR", "project", c.project.id
    c.projects = NS(session=c.session, get_active_project=AsyncMock(return_value=c.project))
    c.resolver_service = ConstructionWorkTypeCommercialMappingService(
        session=c.session, repository=c.mapping_repository, access_repository=c.access,
        project_repository=c.projects, now_provider=lambda: c.now,
    )
    return c


@pytest.fixture
def writer_case(resolver_case):
    c = resolver_case
    c.grant.role, c.grant.scope_type, c.grant.scope_id = "OWNER", "tenant", c.tenant
    c.writer = ConstructionWorkTypeCommercialMappingService(
        session=c.session, repository=c.mapping_repository, access_repository=c.access,
        project_repository=c.projects, serialization=c.serialization, event_repository=c.events,
        now_provider=lambda: c.now,
    )
    return c


async def create(c, **changes):
    definition = {
        "work_type_source": "MASTER", "work_type_version_id": c.version,
        "organization_work_item_id": c.item, "active": True,
    } | changes
    return await c.writer.create_base(actor=c.actor, definition=definition, trace_id="commercial-mapping-test")


@pytest.mark.asyncio
async def test_create_base_serializes_writes_and_commits_mapping_with_audit(writer_case):
    c = writer_case
    created = await create(c, valid_from=c.now, valid_until=c.now + timedelta(days=1))
    assert created.tenant_id == c.tenant and created.organization_work_item_id == c.item
    assert created.technology_card_version_id is None and created.row_version == 1
    c.serialization.lock_member.assert_awaited_once_with(tenant_id=c.tenant, user_id=c.user)
    assert c.events.create_event.await_count == c.session.commits == 1
    event = c.events.create_event.await_args.kwargs
    assert event["event_type"] == "construction_work_type_commercial_mapping_created"
    assert event["entity_id"] == created.id and event["trace_id"] == "commercial-mapping-test"
    c.sync.begin()
    assert (await resolve(c)).mapping.id == created.id


@pytest.mark.asyncio
async def test_create_checks_active_mapping_overlap_and_allows_adjacent_windows(writer_case):
    c = writer_case
    start, end = c.now, c.now + timedelta(days=1)
    await create(c, valid_from=start, valid_until=end)
    c.sync.begin()
    with pytest.raises(CommercialMappingConflictError):
        await create(c, valid_from=start + timedelta(seconds=1))
    c.sync.begin()
    adjacent = await create(c, valid_from=end)
    assert adjacent.valid_from == end
    assert c.session.commits == c.events.create_event.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["project_scope", "foreign_reference", "audit", "commit"])
async def test_create_base_rolls_back_when_authority_or_transaction_fails(writer_case, gate):
    c = writer_case
    fields = {}
    error = CommercialMappingOperationError
    if gate == "project_scope":
        c.grant.scope_type, c.grant.scope_id = "project", c.project.id
        error = ConstructionScopeDeniedError
    elif gate == "foreign_reference":
        fields = {"work_type_source": "ORGANIZATION", "work_type_version_id": c.foreign_version}
        error = CommercialMappingReferenceUnavailable
    elif gate == "audit":
        c.fail_audit = True
    else:
        c.session.fail_commit = True

    with pytest.raises(error):
        await create(c, **fields)
    assert c.sync.execute(select(c.mapping_repository.table.c.id)).all() == []
    assert c.sync.execute(select(c.audits.c.id)).all() == []
    assert c.session.commits == 0


async def patch(c, mapping_id, version, **fields):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.writer.update_base(
        actor=c.actor, mapping_id=mapping_id, expected_row_version=version, fields=fields,
        trace_id="commercial-mapping-update-test",
    )


@pytest.mark.asyncio
async def test_update_preserves_source_and_checks_version_even_for_noop(writer_case):
    c = writer_case
    created = await create(c, valid_from=c.now)
    after = await patch(c, created.id, 1, valid_from=None)
    assert after.changed and after.mapping.row_version == 2 and after.mapping.valid_from is None
    assert (after.mapping.work_type_source, after.mapping.work_type_version_id) == ("MASTER", c.version)

    noop = await patch(c, created.id, 2, valid_from=None)
    assert not noop.changed and noop.mapping == after.mapping
    with pytest.raises(ConstructionRowVersionConflictError):
        await patch(c, created.id, 1, valid_from=None)
    with pytest.raises(CommercialMappingValidationError):
        await patch(c, created.id, 2, work_type_version_id=uuid4())

    assert c.events.create_event.await_count == 2
    event = c.events.create_event.await_args.kwargs
    assert event["event_type"] == "construction_work_type_commercial_mapping_updated"
    assert event["payload"]["previous_row_version"] == 1
    assert event["payload"]["changes"][0]["new_value"] is None


@pytest.mark.asyncio
async def test_update_excludes_itself_from_overlap_and_can_disable_an_inactive_target(writer_case):
    c = writer_case
    created = await create(c, valid_from=c.now)
    changed = await patch(c, created.id, 1, valid_from=c.now - timedelta(seconds=1))
    assert changed.changed and changed.mapping.row_version == 2

    c.sync.execute(update(c.mapping_repository.work_items).values(active=False))
    disabled = await patch(c, created.id, 2, active=False)
    assert disabled.changed and disabled.mapping.active is False
    assert disabled.mapping.row_version == 3


@pytest.mark.asyncio
async def test_update_rejects_overlap_and_rolls_back_when_audit_fails(writer_case):
    c = writer_case
    end = c.now + timedelta(days=1)
    first = await create(c, valid_until=end)
    c.sync.begin()
    second = await create(c, valid_from=end)

    with pytest.raises(CommercialMappingConflictError):
        await patch(c, second.id, 1, valid_from=c.now)
    c.fail_audit = True
    with pytest.raises(CommercialMappingOperationError):
        await patch(c, first.id, 1, active=False)
    table = c.mapping_repository.table
    rows = c.sync.execute(select(table.c.id, table.c.row_version, table.c.active)).all()
    assert set(rows) == {(first.id, 1, True), (second.id, 1, True)}
    assert len(c.sync.execute(select(c.audits.c.id)).all()) == 2
    assert c.session.commits == 2


async def resolve(c, **changes):
    request = dict(
        actor=c.actor, project_id=c.project.id, work_type_source="MASTER", work_type_version_id=c.version,
    ) | changes
    return await c.resolver_service.resolve(**request)


@pytest.mark.asyncio
async def test_base_match_and_missing_state_through_real_local_repository(resolver_case):
    c = resolver_case
    missing = await resolve(c)
    assert missing.mapping is None and missing.issue_code == "WORK_MAPPING_REQUIRED"
    known = mapping(c)
    c.sync.execute(insert(c.mapping_repository.table).values(**known))
    result = await resolve(c, technology_card_version_id=uuid4())
    assert result.issue_code is None
    assert result.mapping.id == known["id"]
    assert result.mapping.organization_work_item_id == c.item
    assert result.mapping.technology_card_version_id is None
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case_name", ["exact", "base_conflict", "exact_conflict", "foreign", "wrong_technology"])
async def test_resolution_prioritizes_exact_technology_and_blocks_ambiguity(resolver_case, case_name):
    c = resolver_case
    technology = uuid4()
    base = mapping(c)
    exact = mapping(c, technology_card_version_id=technology)
    if case_name == "exact":
        rows = (exact, base)
    elif case_name == "base_conflict":
        rows = (base, mapping(c))
    elif case_name == "exact_conflict":
        rows = (exact, mapping(c, technology_card_version_id=technology))
    elif case_name == "foreign":
        rows = (mapping(c, tenant_id=c.foreign),)
    else:
        rows = (mapping(c, technology_card_version_id=uuid4()),)
    # Exact rows here exercise the selection rule independently of the future technology schema.
    c.mapping_repository.list_resolution_candidates = AsyncMock(return_value=rows)
    if case_name == "exact":
        result = await resolve(c, technology_card_version_id=technology)
        assert result.mapping.id == exact["id"] and result.issue_code is None
    else:
        error = CommercialMappingConflictError if case_name.endswith("_conflict") else CommercialMappingOperationError
        with pytest.raises(error):
            await resolve(c, technology_card_version_id=technology)
    assert c.session.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["membership", "scope", "permission", "input", "membership_after_read"])
async def test_resolution_rechecks_project_and_permission_before_returning(resolver_case, gate):
    c = resolver_case
    repository = c.mapping_repository
    original = repository.list_resolution_candidates

    async def lookup(**kwargs):
        rows = await original(**kwargs)
        if gate == "membership_after_read":
            c.membership = False
        return rows

    repository.list_resolution_candidates = AsyncMock(side_effect=lookup)
    changes = {}
    error = ConstructionPermissionDeniedError
    if gate == "membership":
        c.membership = False
    elif gate == "scope":
        changes["project_id"] = uuid4()
        error = ConstructionScopeDeniedError
    elif gate == "permission":
        c.grant.role = "SURVEYOR"
    elif gate == "input":
        changes["work_type_version_id"] = str(c.version)
        error = CommercialMappingValidationError
    with pytest.raises(error):
        await resolve(c, **changes)
    assert repository.list_resolution_candidates.await_count == int(gate == "membership_after_read")
    assert c.session.commits == 0
