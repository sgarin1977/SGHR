"""Versioned work-type parameter edits under the same lock as the draft definition."""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import update

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError, ConstructionOnboardingValidationError,
)
from services.construction.construction_organization_work_types import (
    OrganizationWorkTypeDraftNotFound, OrganizationWorkTypeParameterCodeConflict,
)
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_type_service import catalog
from test_construction_03_organization_work_type_draft import create, organization, payload, rows
from test_construction_03_organization_work_type_edit import edit


def definition(**fields):
    return {**payload()["parameters"][0], "parameter_code": "WIDTH", **fields}


async def save(c, draft, expected=1, *, parameter_id=None, **fields):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.org_service.save_draft_parameter(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
        expected_row_version=expected, definition=definition(**fields),
        parameter_id=parameter_id, trace_id="work-type-parameter-test",
    )


@pytest.mark.asyncio
async def test_add_edit_noop_inherit_parent_version_and_write_one_audit_each(organization):
    c = organization
    draft = await create(c, payload())
    added = await save(c, draft)
    assert added.changed and added.created and added.row_version == 2
    updated = await save(c, draft, 2, parameter_id=added.parameter.id, label="Width", sort_order=0)
    assert updated.changed and not updated.created and updated.row_version == 3
    assert updated.parameter.id == added.parameter.id
    noop = await save(c, draft, 3, parameter_id=added.parameter.id, label="Width", sort_order=0)
    assert not noop.changed and not noop.created and noop.row_version == 3

    with pytest.raises(ConstructionRowVersionConflictError):
        await save(c, draft, 2, parameter_id=added.parameter.id, label="Width", sort_order=0)
    c.sync.begin()
    snapshot = await c.org_service.read_draft(actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id)
    assert snapshot.version.row_version == 3 and snapshot.version.name == "Wall coating"
    assert snapshot.work_type.row_version == 1
    assert [item.parameter_code for item in snapshot.parameters] == ["WIDTH", "LENGTH"]
    assert snapshot.parameters[0].label == "Width"

    audits = rows(c)[-1]
    assert len(audits) == 3
    edits = {item["payload"]["operation"]: item for item in audits}
    assert edits["add_draft_parameter"]["payload"]["row_version"] == 2
    event = edits["edit_draft_parameter"]
    assert event["entity_id"] == draft.work_type_id and event["trace_id"] == "work-type-parameter-test"
    assert event["payload"]["parameter_id"] == str(added.parameter.id)
    assert event["payload"]["changes"] == [
        {"field": "label", "old_value": "LENGTH", "new_value": "Width"},
        {"field": "sort_order", "old_value": 1, "new_value": 0},
    ]


@pytest.mark.asyncio
async def test_definition_and_parameters_conflict_on_the_same_row_version(organization):
    c = organization
    draft = await create(c, payload())
    await edit(c, draft)
    with pytest.raises(ConstructionRowVersionConflictError):
        await save(c, draft, 1)
    added = await save(c, draft, 2)
    assert added.row_version == 3
    with pytest.raises(ConstructionRowVersionConflictError):
        await edit(c, draft, 2)
    assert len(rows(c)[-1]) == 3


@pytest.mark.asyncio
async def test_duplicate_parameter_codes_do_not_change_draft(organization):
    c = organization
    draft = await create(c, payload())
    with pytest.raises(OrganizationWorkTypeParameterCodeConflict):
        await save(c, draft, parameter_code="LENGTH")
    width = await save(c, draft)
    with pytest.raises(OrganizationWorkTypeParameterCodeConflict):
        await save(c, draft, 2, parameter_id=width.parameter.id, parameter_code="LENGTH")
    _, (version,), parameters, audits = rows(c)
    assert version["row_version"] == 2 and len(audits) == 2
    assert {item["parameter_code"] for item in parameters} == {"WIDTH", "LENGTH"}


@pytest.mark.asyncio
async def test_other_draft_parameter_id_and_published_target_are_unavailable(organization):
    c = organization
    draft = await create(c, payload())
    another = await create(c, payload(code="ANOTHER"))
    other_parameter = next(
        item for item in rows(c)[2] if item["organization_work_type_version_id"] == another.version_id
    )
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await save(c, draft, parameter_id=other_parameter["id"])
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await save(c, draft, parameter_id=uuid4())
    c.sync.execute(update(c.org_repo.versions).where(c.org_repo.versions.c.id == draft.version_id).values(
        status="PUBLISHED", published_at=c.now,
    ))
    c.sync.commit()
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await save(c, draft)
    assert len(rows(c)[-1]) == 2


@pytest.mark.asyncio
async def test_invalid_definition_cannot_reach_draft_lock(organization):
    c = organization
    draft = await create(c, payload())
    c.org_repo.lock_draft_version = AsyncMock(wraps=c.org_repo.lock_draft_version)
    for fields in ({"unit_code": "EUR"}, {"required_rule": None}, {"tenant_id": str(c.foreign)}):
        with pytest.raises(ConstructionOnboardingValidationError):
            await save(c, draft, **fields)
    c.org_repo.lock_draft_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["version", "audit", "commit"])
async def test_parameter_version_and_audit_are_rolled_back_together(organization, failure):
    c = organization
    draft = await create(c, payload())
    c.org_repo.create_draft_parameter = AsyncMock(wraps=c.org_repo.create_draft_parameter)
    c.fail_audit = failure == "audit"
    c.session.fail_commit = failure == "commit"
    if failure == "version":
        c.org_repo.update_draft_version = AsyncMock(return_value=None)
    error = ConstructionRowVersionConflictError if failure == "version" else ConstructionOnboardingOperationError
    with pytest.raises(error):
        await save(c, draft)
    c.org_repo.create_draft_parameter.assert_awaited_once()
    assert c.events.create_event.await_count == (1 if failure == "version" else 2)
    _, (version,), parameters, audits = rows(c)
    assert version["row_version"] == 1
    assert [item["parameter_code"] for item in parameters] == ["LENGTH"]
    assert len(audits) == c.session.commits == 1
