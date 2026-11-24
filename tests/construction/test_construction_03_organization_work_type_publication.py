"""Atomic organization work-type publication with local-only transactions."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import ConstructionOnboardingOperationError
from services.construction.construction_organization_work_types import OrganizationWorkTypeDraftNotFound
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_master_work_type_service import catalog
from test_construction_03_organization_work_type_draft import create, organization, payload, rows
from test_construction_03_organization_work_type_edit import edit
from test_construction_03_organization_work_type_parameters import save


@pytest.fixture
def publication(organization):
    c = organization
    c.org_repo.versions.c.published_at.type = LocalUTC()
    return c


async def publish(c, draft, expected=1, **options):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.org_service.publish_draft(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
        expected_row_version=expected, trace_id="organization-work-type-publication", **options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role,with_parameters", [("OWNER", True), ("ADMIN", False)])
async def test_publication_preserves_exact_version_content_and_commits_one_audit(publication, role, with_parameters):
    c = publication
    c.grant.role = role
    draft = await create(c, payload() if with_parameters else payload(parameters=[]))
    await edit(c, draft, fields={"name": "Ready to publish"})
    roots, (before,), facts, previous = rows(c)

    result = await publish(c, draft, 2)
    after_roots, (after,), after_facts, audits = rows(c)
    assert result.work_type_id == draft.work_type_id and result.version_id == draft.version_id
    assert result.version == 1 and result.row_version == 3 and result.published_at == c.now
    fields = {"status", "published_at", "row_version", "updated_at"}
    assert {key: value for key, value in before.items() if key not in fields} == {
        key: value for key, value in after.items() if key not in fields
    }
    assert after["status"] == "PUBLISHED" and after["published_at"] == c.now and after["row_version"] == 3
    assert after_roots == roots and after_facts == facts
    assert len(audits) == len(previous) + 1 == c.session.commits
    event = next(item for item in audits if item["event_type"] == "construction_organization_work_type_published")
    assert event["entity_id"] == draft.work_type_id
    assert event["payload"]["version_id"] == str(draft.version_id)
    assert event["payload"]["parameter_count"] == len(facts)
    assert event["payload"]["changes"] == [{"field": "status", "old_value": "DRAFT", "new_value": "PUBLISHED"}]


@pytest.mark.asyncio
async def test_stale_publication_and_edits_after_publication_are_rejected(publication):
    c = publication
    draft = await create(c, payload())
    await save(c, draft)
    with pytest.raises(ConstructionRowVersionConflictError):
        await publish(c, draft, 1)
    await publish(c, draft, 2)
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await publish(c, draft, 3)
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await edit(c, draft, 3)
    with pytest.raises(OrganizationWorkTypeDraftNotFound):
        await save(c, draft, 3)
    assert len(rows(c)[-1]) == c.session.commits == 3


@pytest.mark.asyncio
async def test_invalid_persisted_parameter_blocks_publication_before_write(publication):
    c = publication
    draft = await create(c, payload())
    c.sync.execute(update(c.org_repo.parameters).values(unit_code="EUR"))
    c.sync.commit()
    c.org_repo.update_draft_version = AsyncMock(wraps=c.org_repo.update_draft_version)
    with pytest.raises(ConstructionOnboardingOperationError):
        await publish(c, draft)
    c.org_repo.update_draft_version.assert_not_awaited()
    _, (version,), _, audits = rows(c)
    assert version["status"] == "DRAFT" and len(audits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "membership", "commit"])
async def test_publication_and_audit_roll_back_together(publication, failure):
    c = publication
    draft = await create(c, payload())
    c.fail_audit = failure == "audit"
    c.session.fail_commit = failure == "commit"
    if failure == "membership":
        c.after_audit = lambda: setattr(c, "membership", False)
    c.session.commit = AsyncMock(wraps=c.session.commit)
    error = ConstructionPermissionDeniedError if failure == "membership" else ConstructionOnboardingOperationError
    with pytest.raises(error):
        await publish(c, draft)
    assert c.events.create_event.await_count == 2
    assert c.session.commit.await_count == int(failure == "commit")
    _, (version,), _, audits = rows(c)
    assert version["status"] == "DRAFT" and version["row_version"] == 1 and version["published_at"] is None
    assert len(audits) == c.session.commits == 1


@pytest.mark.asyncio
async def test_publication_can_join_caller_owned_transaction(publication):
    c = publication
    draft = await create(c, payload())
    await publish(c, draft, manage_transaction=False)
    assert rows(c)[1][0]["status"] == "PUBLISHED"
    await c.session.rollback()
    assert rows(c)[1][0]["status"] == "DRAFT" and len(rows(c)[-1]) == c.session.commits == 1
