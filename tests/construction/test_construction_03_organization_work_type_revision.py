"""Versioned organization work-type branches with exact immutable source data."""
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import ConstructionOnboardingOperationError
from services.construction.construction_organization_work_types import OrganizationWorkTypePublishedVersionNotFound
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_type_service import catalog
from test_construction_03_organization_work_type_draft import create, organization, payload, rows
from test_construction_03_organization_work_type_edit import edit
from test_construction_03_organization_work_type_publication import publication, publish


async def branch(c, base, *, work_type_id=None, expected=1):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.org_service.create_revision(
        actor=c.actor, work_type_id=base.work_type_id if work_type_id is None else work_type_id,
        base_version_id=base.version_id, expected_work_type_row_version=expected, trace_id="org-work-type-revision",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_new_revision_keeps_exact_base_contract_and_fresh_parameter_ids(publication, role):
    c = publication
    c.grant.role = role
    base = await create(c, payload())
    await publish(c, base)
    roots_before, (base_row,), (base_parameter,), _ = rows(c)

    second = await branch(c, base)
    third = await branch(c, base)
    assert (second.version, third.version) == (2, 3)
    assert second.base_version_id == third.base_version_id == base.version_id
    roots, versions, facts, audits = rows(c)
    assert roots == roots_before and next(row for row in versions if row["id"] == base.version_id) == base_row
    saved = {row["id"]: row for row in versions}
    assert saved[second.version_id]["name"] == saved[third.version_id]["name"] == base_row["name"]
    assert saved[second.version_id]["status"] == saved[third.version_id]["status"] == "DRAFT"
    assert saved[second.version_id]["published_at"] is None and saved[second.version_id]["row_version"] == 1
    assert len({item["id"] for item in facts}) == 3 and base_parameter in facts
    assert {item["parameter_code"] for item in facts} == {"LENGTH"}
    assert {item["organization_work_type_version_id"] for item in facts} == {
        base.version_id, second.version_id, third.version_id,
    }
    event = next(item for item in audits if item["payload"].get("version_id") == str(third.version_id))
    assert event["event_type"] == "construction_organization_work_type_draft_created"
    assert event["payload"]["base_version_id"] == str(base.version_id)
    assert len(audits) == c.session.commits == 4


@pytest.mark.asyncio
async def test_branching_from_old_published_version_does_not_use_newer_contents(publication):
    c = publication
    first = await create(c, payload())
    await publish(c, first)
    second = await branch(c, first)
    await edit(c, second, fields={"name": "Later publication"})
    await publish(c, second, 2)

    third = await branch(c, first)
    versions = {row["version"]: row for row in rows(c)[1]}
    assert third.version == 3 and third.base_version_id == first.version_id
    assert versions[1]["name"] == versions[3]["name"] == "Wall coating"
    assert versions[2]["name"] == "Later publication" and versions[2]["status"] == "PUBLISHED"


@pytest.mark.asyncio
async def test_only_exact_published_base_and_current_root_version_allow_branch(publication):
    c = publication
    source = await create(c, payload())
    with pytest.raises(OrganizationWorkTypePublishedVersionNotFound):
        await branch(c, source)
    await publish(c, source)
    with pytest.raises(OrganizationWorkTypePublishedVersionNotFound):
        await branch(c, source, work_type_id=uuid4())
    other = await create(c, payload(code="ANOTHER"))
    with pytest.raises(OrganizationWorkTypePublishedVersionNotFound):
        await branch(c, source, work_type_id=other.work_type_id)
    with pytest.raises(ConstructionRowVersionConflictError):
        await branch(c, source, expected=2)
    assert len(rows(c)[1]) == 2 and len(rows(c)[-1]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "membership", "commit"])
async def test_revision_and_parameter_copies_roll_back_with_audit(publication, failure):
    c = publication
    base = await create(c, payload())
    await publish(c, base)
    c.fail_audit = failure == "audit"
    c.session.fail_commit = failure == "commit"
    if failure == "membership":
        c.after_audit = lambda: setattr(c, "membership", False)
    c.session.commit = AsyncMock(wraps=c.session.commit)
    error = ConstructionPermissionDeniedError if failure == "membership" else ConstructionOnboardingOperationError
    with pytest.raises(error):
        await branch(c, base)
    assert c.events.create_event.await_count == 3
    assert c.session.commit.await_count == int(failure == "commit")
    _, (remaining,), (parameter,), audits = rows(c)
    assert remaining["id"] == base.version_id and remaining["status"] == "PUBLISHED"
    assert parameter["organization_work_type_version_id"] == base.version_id
    assert len(audits) == c.session.commits == 2


@pytest.mark.asyncio
async def test_current_organization_work_type_uses_exact_published_contract(publication):
    c = publication
    first = await create(c, payload())
    await publish(c, first)
    as_of = c.now
    second = await branch(c, first)
    await edit(c, second, fields={"name": "Next published name"})
    lookup = {"tenant_id": c.tenant, "work_type_id": first.work_type_id}

    current = await c.org_repo.read_latest_published_version(**lookup, as_of=as_of)
    assert (current[1]["id"], current[1]["version"]) == (first.version_id, 1)
    assert await c.org_repo.read_published_version(**lookup, version_id=second.version_id, as_of=as_of) is None
    await c.session.rollback()

    c.now = as_of + timedelta(days=1)
    await publish(c, second, 2)
    third = await branch(c, second)
    commits = c.session.commits
    audit_count = c.events.create_event.await_count

    still_first = await c.org_repo.read_latest_published_version(**lookup, as_of=as_of)
    assert still_first == current
    selected = await c.org_repo.read_latest_published_version(**lookup, as_of=c.now)
    assert selected[1]["id"] == second.version_id and selected[1]["id"] != third.version_id
    assert selected[1]["name"] == "Next published name"
    parameter, = selected[2]
    assert parameter["organization_work_type_version_id"] == second.version_id
    pinned = await c.org_repo.read_published_version(**lookup, version_id=first.version_id, as_of=c.now)
    assert pinned == current
    assert await c.org_repo.read_latest_published_version(
        tenant_id=c.foreign, work_type_id=first.work_type_id, as_of=c.now,
    ) is None
    assert await c.org_repo.read_published_version(
        tenant_id=c.tenant, work_type_id=uuid4(), version_id=first.version_id, as_of=c.now,
    ) is None
    assert (c.session.commits, c.events.create_event.await_count) == (commits, audit_count)


@pytest.mark.asyncio
async def test_current_organization_work_type_omits_inactive_roots(publication):
    c = publication
    inactive = await create(c, payload(active=False))
    await publish(c, inactive)
    lookup = {"tenant_id": c.tenant, "work_type_id": inactive.work_type_id, "as_of": c.now}
    assert await c.org_repo.read_latest_published_version(**lookup) is None
    historical = await c.org_repo.read_published_version(**lookup, version_id=inactive.version_id)
    assert historical[1]["id"] == inactive.version_id

# CON_039J_ORGANIZATION_CURRENT_PUBLICATION_V1
