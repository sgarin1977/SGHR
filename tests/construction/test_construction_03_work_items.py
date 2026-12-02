"""CON-022 SQLite tests for shared-session authorization and write atomicity."""
from uuid import uuid4

import pytest
from sqlalchemy import DefaultClause, insert, select, text

from database.models import ConstructionOrganizationWorkItem
from database.repositories.construction.construction_organization_work_items import (
    ConstructionOrganizationWorkItemRepository,
)
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_organization_work_items import (
    ConstructionOrganizationWorkItemService, ConstructionWorkItemNotFoundError,
    ConstructionWorkItemOperationError, ConstructionWorkItemValidationError,
)
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from test_construction_02_tax_profiles import LocalUTC, case


FIELDS = dict(name="Фарбування стін", unit_code="M2", work_phase_code="PAINT_FINISH",
              source_language="uk", active=True)


@pytest.fixture
def work_items(case):
    c = case
    c.sync.rollback()
    table = ConstructionOrganizationWorkItem.__table__.to_metadata(c.table.metadata)
    for column in (table.c.created_at, table.c.updated_at):
        column.type = LocalUTC()
        column.server_default = DefaultClause(text("CURRENT_TIMESTAMP"))
    for constraint in tuple(table.constraints):
        if constraint.name in {
            "ck_con_022_work_items_name", "ck_con_022_work_items_unit",
            "ck_con_022_work_items_phase", "ck_con_022_work_items_language",
            "ck_con_022_work_items_timestamps",
        }:
            table.constraints.remove(constraint)
    table.create(c.sync.get_bind())
    c.work_items = table
    c.session.get_transaction = c.sync.get_transaction
    repository = ConstructionOrganizationWorkItemRepository(c.session)
    repository.table = table
    c.work_item_service = ConstructionOrganizationWorkItemService(
        session=c.session, repository=repository, access_repository=c.access,
        event_repository=c.events, serialization=c.serialization, now_provider=lambda: c.now,
    )
    c.sync.begin()
    return c


def begin(c):
    if not c.sync.in_transaction():
        c.sync.begin()


async def create(c, **fields):
    begin(c)
    result = await c.work_item_service.create_item(
        actor=c.actor, fields={**FIELDS, **fields}, trace_id="work-item-test",
    )
    assert result.changed
    return result.item


def test_model_matches_storage():
    table = ConstructionOrganizationWorkItem.__table__
    assert list(table.c.keys()) == [
        "id", "tenant_id", "name", "unit_code", "work_phase_code", "source_language",
        "active", "row_version", "created_by", "created_at", "updated_at",
    ]
    assert ConstructionOrganizationWorkItem.__mapper__.version_id_col is table.c.row_version


@pytest.mark.asyncio
async def test_edit_version_noop_conflict_and_audit(work_items):
    c = work_items
    original = await create(c)
    begin(c)
    patch = dict(actor=c.actor, item_id=original.id, trace_id="edit-test")
    result = await c.work_item_service.update_item(**patch, expected_row_version=1, fields={"active": False})
    assert result.changed and result.item.row_version == 2 and result.item.active is False
    assert result.item.created_by == original.created_by and result.item.name == original.name
    begin(c)
    result = await c.work_item_service.update_item(**patch, expected_row_version=2, fields={"active": False})
    assert not result.changed and result.item.row_version == 2
    begin(c)
    with pytest.raises(ConstructionRowVersionConflictError):
        await c.work_item_service.update_item(**patch, expected_row_version=1, fields={"active": False})
    events = c.sync.execute(select(c.audits)).mappings().all()
    assert {e["event_type"] for e in events} == {
        "construction_work_item_created", "construction_work_item_updated",
    }
    assert len(events) == 2
    updated = next(e for e in events if e["trace_id"] == "edit-test")
    assert updated["entity_id"] == original.id and updated["tenant_id"] == c.tenant
    assert updated["payload"]["changes"] == [{"field": "active", "old_value": True, "new_value": False}]


@pytest.mark.asyncio
async def test_list_bounds_and_foreign_item_is_hidden(work_items):
    c = work_items
    first, second = await create(c), await create(c, name="Ґрунтування стін")
    foreign_id = uuid4()
    c.sync.execute(insert(c.work_items).values(
        id=foreign_id, tenant_id=c.foreign, created_by=c.user, **FIELDS,
    ))
    c.sync.commit()
    begin(c)
    page = await c.work_item_service.list_items(actor=c.actor, limit=1)
    expected = sorted((first.id, second.id))
    assert [item.id for item in page.items] == expected[:1]
    assert page.next_after_id == expected[0]
    page = await c.work_item_service.list_items(actor=c.actor, limit=1, after_id=page.next_after_id)
    assert [item.id for item in page.items] == expected[1:] and page.next_after_id is None
    with pytest.raises(ConstructionWorkItemNotFoundError):
        await c.work_item_service.get_item(actor=c.actor, item_id=foreign_id)


@pytest.mark.asyncio
async def test_denied_writes_and_audit_failure_leave_no_rows(work_items):
    c = work_items
    with pytest.raises(ConstructionWorkItemValidationError):
        await create(c, unit_code="EUR")
    c.membership = False
    with pytest.raises(ConstructionPermissionDeniedError):
        await create(c)
    c.membership = True
    c.fail_audit = True
    with pytest.raises(ConstructionWorkItemOperationError):
        await create(c)
    assert c.sync.execute(select(c.work_items)).all() == []
    assert c.sync.execute(select(c.audits)).all() == []


@pytest.mark.asyncio
async def test_project_scope_cannot_read_organization_catalog(work_items):
    c = work_items
    c.grant.role = "PROJECT_MANAGER"
    c.grant.scope_type = "project"
    c.grant.scope_id = uuid4()
    with pytest.raises(ConstructionScopeDeniedError):
        await c.work_item_service.list_items(actor=c.actor)
