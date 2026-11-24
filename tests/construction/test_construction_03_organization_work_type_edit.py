"""Tenant-scoped versioned definition edits using local transactions."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError, ConstructionOnboardingValidationError,
)
from services.construction.construction_organization_work_types import OrganizationWorkTypeDraftNotFound
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_type_service import catalog
from test_construction_03_organization_work_type_draft import create, organization, payload, rows


async def edit(c, draft, expected=1, *, fields=None, **options):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.org_service.update_draft_definition(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
        expected_row_version=expected, fields={"name": "New name"} if fields is None else fields,
        trace_id="draft-definition-edit", **options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_sparse_version_edit_audits_and_preserves_other_records(organization, role):
    c = organization
    c.grant.role = role
    draft = await create(c, payload())
    roots, _, parameters, _ = rows(c)
    result = await edit(c, draft, fields={"name": "Wall skim coat", "appearance_rule": {"visible": True}})
    assert result.changed and result.version.row_version == 2
    assert result.version.version == 1 and result.version.status == "DRAFT"
    assert result.version.name == "Wall skim coat" and result.version.appearance_rule == {"visible": True}
    assert result.version.source_language == "en" and result.work_type_id == draft.work_type_id

    result = await edit(c, draft, 2, fields={"appearance_rule": {"visible": 1}})
    assert result.changed and result.version.row_version == 3
    result = await edit(c, draft, 3, fields={"appearance_rule": None})
    assert result.changed and result.version.row_version == 4 and result.version.appearance_rule is None
    roots_after, _, parameters_after, audits = rows(c)
    assert roots_after == roots and parameters_after == parameters
    assert len(audits) == c.session.commits == 4
    event = next(item for item in audits if item["payload"].get("previous_row_version") == 1)
    assert event["event_type"] == "construction_organization_work_type_draft_updated"
    assert event["entity_id"] == draft.work_type_id and event["trace_id"] == "draft-definition-edit"
    assert event["payload"]["changes"] == [
        {"field": "name", "old_value": "Wall coating", "new_value": "Wall skim coat"},
        {"field": "appearance_rule", "old_value": None, "new_value": {"visible": True}},
    ]


@pytest.mark.asyncio
async def test_current_noop_and_stale_noop(organization):
    c = organization
    draft = await create(c, payload())
    first = await edit(c, draft)
    noop = await edit(c, draft, 2)
    assert not noop.changed and noop.version == first.version
    with pytest.raises(ConstructionRowVersionConflictError):
        await edit(c, draft, 1)
    assert len(rows(c)[-1]) == 2


@pytest.mark.asyncio
async def test_invalid_data_and_outside_scope_fields_cannot_change_definition(organization):
    c = organization
    draft = await create(c, payload())
    for fields in (
        {"name": "  "}, {"status": "PUBLISHED"}, {"tenant_id": c.foreign},
        {"applicable_area_types": ["UNKNOWN"]}, {"parameters": []},
    ):
        with pytest.raises(ConstructionOnboardingValidationError):
            await edit(c, draft, fields=fields)
    assert len(rows(c)[-1]) == 1


@pytest.mark.asyncio
async def test_published_and_mismatched_drafts_are_unavailable(organization):
    c = organization
    draft = await create(c, payload())
    other = await create(c, payload(code="ANOTHER"))
    c.sync.begin()
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await c.org_service.update_draft_definition(
            actor=c.actor, work_type_id=other.work_type_id, version_id=draft.version_id,
            expected_row_version=1, fields={"name": "Wrong version"},
        )
    c.sync.execute(update(c.org_repo.versions).where(c.org_repo.versions.c.id == draft.version_id).values(
        status="PUBLISHED", published_at=c.now,
    ))
    c.sync.commit()
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await edit(c, draft)
    assert len(rows(c)[-1]) == 2


@pytest.mark.asyncio
async def test_revoked_membership_cannot_reach_draft_lock(organization):
    c = organization
    draft = await create(c, payload())
    c.org_repo.lock_draft_version = AsyncMock(wraps=c.org_repo.lock_draft_version)
    c.membership = False
    with pytest.raises(ConstructionPermissionDeniedError):
        await edit(c, draft)
    c.org_repo.lock_draft_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "membership", "commit"])
async def test_version_update_rolls_back_with_audit(organization, failure):
    c = organization
    draft = await create(c, payload())
    c.fail_audit = failure == "audit"
    c.session.fail_commit = failure == "commit"
    if failure == "membership":
        c.after_audit = lambda: setattr(c, "membership", False)
    c.session.commit = AsyncMock(wraps=c.session.commit)
    error = ConstructionPermissionDeniedError if failure == "membership" else ConstructionOnboardingOperationError
    with pytest.raises(error):
        await edit(c, draft)
    assert c.events.create_event.await_count == 2
    assert c.session.commit.await_count == int(failure == "commit")
    saved = c.sync.execute(select(c.org_repo.versions)).mappings().one()
    assert saved["row_version"] == 1 and saved["name"] == "Wall coating"
    assert len(rows(c)[-1]) == c.session.commits == 1
