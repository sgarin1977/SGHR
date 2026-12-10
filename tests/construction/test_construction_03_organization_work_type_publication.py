"""Atomic organization work-type publication with local-only transactions."""
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, String, Table, Uuid, insert, update

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_master_work_types import WorkTypeVersionDefinition
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError, ConstructionOnboardingValidationError,
)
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
@pytest.mark.parametrize("with_parameters", [True, False])
async def test_organization_measurement_snapshot_comes_from_exact_publication(publication, with_parameters):
    c = publication
    definition = payload()
    if with_parameters:
        definition["parameters"][0].update({
            "unit_code": "M", "source": "USER_CONFIRMATION",
            "required_rule": True, "validation_schema": {"minimum": 0},
        })
    else:
        definition["parameters"] = []
    draft = await create(c, definition)
    await publish(c, draft)
    commits = c.session.commits
    audit_count = c.events.create_event.await_count
    c.sync.begin()
    contract = await c.org_service.read_published_version(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
    )
    snapshot = contract.measurement_snapshot()
    assert snapshot.as_item_values() == {
        "work_type_source": "ORGANIZATION",
        "work_type_id": draft.work_type_id,
        "work_type_version_id": draft.version_id,
        "work_type_name_snapshot": definition["version"]["name"],
        "parameter_schema_snapshot": definition["parameters"],
    }
    if with_parameters:
        contract.parameters[0].validation_schema["minimum"] = 10
        exported = snapshot.as_item_values()
        exported["parameter_schema_snapshot"].clear()
        assert snapshot.parameter_schema_snapshot[0]["validation_schema"] == {"minimum": 0}
    assert c.session.commits == commits
    assert c.events.create_event.await_count == audit_count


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
@pytest.mark.parametrize(("field", "rule"), [
    ("show_if", {"question_code": "MISSING", "operator": "IS_SET"}),
    ("show_if", {"question_code": "DETAIL", "operator": "IS_SET"}),
    ("show_if", {"question_code": "LATER", "operator": "IS_SET"}),
    ("required_rule", {"question_code": "LENGTH", "operator": "EQ", "value": False}),
    ("required_rule", {"question_code": "LENGTH", "operator": "UNSUPPORTED", "value": 0}),
    ("required_rule", 1),
])
async def test_publication_rejects_invalid_parameter_conditions_before_write(
    publication, field, rule,
):
    c = publication
    body = payload()
    base = body["parameters"][0]
    body["parameters"].extend((
        dict(base, parameter_code="DETAIL", label="Detail", value_type="TEXT",
             sort_order=2, **{field: rule}),
        dict(base, parameter_code="LATER", label="Later", sort_order=3),
    ))
    draft = await create(c, body)
    before = rows(c)
    commits = c.session.commits
    audit_count = c.events.create_event.await_count
    c.org_repo.update_draft_version = AsyncMock(wraps=c.org_repo.update_draft_version)

    with pytest.raises(ConstructionOnboardingValidationError, match="parameter DETAIL"):
        await publish(c, draft)

    c.org_repo.update_draft_version.assert_not_awaited()
    assert rows(c) == before
    assert c.session.commits == commits
    assert c.events.create_event.await_count == audit_count


@pytest.mark.asyncio
async def test_published_parameter_conditions_drive_the_exact_snapshot(publication):
    c = publication
    body = payload()
    body["parameters"].append(dict(
        body["parameters"][0], parameter_code="DETAIL", label="Detail",
        value_type="TEXT", sort_order=2,
        show_if={"question_code": "LENGTH", "operator": "IS_SET"},
        required_rule={"question_code": "LENGTH", "operator": "NE", "value": "0"},
    ))
    draft = await create(c, body)
    await publish(c, draft)
    c.sync.begin()
    contract = await c.org_service.read_published_version(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
    )
    snapshot = contract.measurement_snapshot()

    assert [item.parameter.parameter_code for item in snapshot.missing_questions({})] == ["LENGTH"]
    (required,) = snapshot.missing_questions({"LENGTH": "2"})
    (optional,) = snapshot.missing_questions({"LENGTH": "0"})
    assert required.parameter.parameter_code == optional.parameter.parameter_code == "DETAIL"
    assert required.required is True
    assert optional.required is False


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [
    "not a schema",
    {"unknown_keyword": 1},
    {"minimum": "5", "exclusiveMaximum": "5"},
    {"type": "array", "items": {"minLength": 4, "maxLength": 2}},
    {"pattern": "("},
])
async def test_invalid_parameter_schema_blocks_publication_before_write(publication, schema):
    c = publication
    body = payload()
    body["parameters"][0]["validation_schema"] = schema
    draft = await create(c, body)
    before = rows(c)
    commits = c.session.commits
    audit_count = c.events.create_event.await_count
    c.org_repo.update_draft_version = AsyncMock(wraps=c.org_repo.update_draft_version)

    with pytest.raises(ConstructionOnboardingValidationError, match="validation schema.*LENGTH"):
        await publish(c, draft)

    c.org_repo.update_draft_version.assert_not_awaited()
    assert rows(c) == before
    assert c.session.commits == commits
    assert c.events.create_event.await_count == audit_count


@pytest.mark.asyncio
@pytest.mark.parametrize(("schema", "answer", "complete"), [
    (True, "8", True),
    (False, "8", False),
    ({"minimum": "0", "exclusiveMaximum": "10"}, "9.999", True),
    ({"minimum": "0", "exclusiveMaximum": "10"}, "10", False),
])
async def test_published_parameter_schema_drives_answer_validation(
    publication, schema, answer, complete,
):
    c = publication
    body = payload()
    body["parameters"][0]["validation_schema"] = schema
    draft = await create(c, body)
    await publish(c, draft)
    c.sync.begin()
    contract = await c.org_service.read_published_version(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
    )
    snapshot = contract.measurement_snapshot()
    assert snapshot.parameter_schema_snapshot[0]["validation_schema"] == schema
    missing = snapshot.missing_questions({"LENGTH": answer})
    assert [item.parameter.parameter_code for item in missing] == ([] if complete else ["LENGTH"])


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


@pytest.fixture
def phase_catalog(publication):
    c = publication
    meta = MetaData()
    c.org_repo.phase_templates = Table(
        "phase_templates", meta, Column("id", Uuid), Column("tenant_id", Uuid), Column("active", Boolean),
    )
    c.org_repo.phase_versions = Table(
        "phase_versions", meta, Column("id", Uuid), Column("tenant_id", Uuid), Column("template_id", Uuid),
        Column("version", Integer), Column("status", String), Column("published_at", DateTime(timezone=True)),
    )
    c.org_repo.phase_sections = Table(
        "phase_sections", meta, Column("id", Uuid), Column("tenant_id", Uuid), Column("template_version_id", Uuid),
        Column("work_phase_code", String), Column("after_base_phase_code", String), Column("active", Boolean),
    )
    meta.create_all(c.sync.connection())
    return c


def add_phase(c, *, tenant_id=None, active=True, template_active=True, status="DRAFT", future=False, superseded=False):
    repo = c.org_repo
    tenant = c.tenant if tenant_id is None else tenant_id
    template, version, section = uuid4(), uuid4(), uuid4()
    c.sync.execute(insert(repo.phase_templates).values(id=template, tenant_id=tenant, active=template_active))
    stamp = None if status == "DRAFT" else c.now + timedelta(days=int(future))
    c.sync.execute(insert(repo.phase_versions).values(
        id=version, tenant_id=tenant, template_id=template, version=1, status=status, published_at=stamp,
    ))
    c.sync.execute(insert(repo.phase_sections).values(
        id=section, tenant_id=tenant, template_version_id=version, work_phase_code="COMPANY_CHECK",
        after_base_phase_code="PLASTER_PREP", active=active,
    ))
    if superseded:
        c.sync.execute(insert(repo.phase_versions).values(
            id=uuid4(), tenant_id=tenant, template_id=template, version=2, status="PUBLISHED", published_at=c.now,
        ))
    c.sync.commit()
    return section


def work_in_company_phase():
    body = payload()
    body["version"]["survey_phase_code"] = "COMPANY_CHECK"
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["DRAFT", "PUBLISHED"])
async def test_tenant_phase_is_valid_for_an_organization_type_but_not_a_master_type(phase_catalog, status):
    c = phase_catalog
    add_phase(c, status=status)
    body = work_in_company_phase()
    with pytest.raises(ValueError, match="Unknown survey phase"):
        WorkTypeVersionDefinition.model_validate(body["version"])
    draft = await create(c, body)
    await publish(c, draft)
    c.sync.begin()
    saved = await c.org_service.read_published_version(
        actor=c.actor, work_type_id=draft.work_type_id, version_id=draft.version_id,
    )
    assert saved.version.survey_phase_code == "COMPANY_CHECK"


@pytest.mark.asyncio
@pytest.mark.parametrize("case_name", ["unknown", "foreign", "inactive", "inactive_template", "future", "superseded"])
async def test_unavailable_company_phase_cannot_be_assigned(phase_catalog, case_name):
    c = phase_catalog
    if case_name != "unknown":
        add_phase(
            c, tenant_id=c.foreign if case_name == "foreign" else c.tenant,
            active=case_name != "inactive", template_active=case_name != "inactive_template",
            status="PUBLISHED" if case_name in {"future", "superseded"} else "DRAFT",
            future=case_name == "future", superseded=case_name == "superseded",
        )
    with pytest.raises(ConstructionOnboardingValidationError, match="survey phase is unavailable"):
        await create(c, work_in_company_phase())
    assert not rows(c)[0]
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_phase_is_rechecked_before_publication_but_a_draft_can_return_to_a_base_phase(phase_catalog):
    c = phase_catalog
    section_id = add_phase(c)
    draft = await create(c, payload())
    await edit(c, draft, fields={"survey_phase_code": "COMPANY_CHECK"})

    section = c.org_repo.phase_sections
    c.sync.execute(update(section).where(section.c.id == section_id).values(active=False))
    c.sync.commit()
    with pytest.raises(ConstructionOnboardingValidationError, match="survey phase is unavailable"):
        await publish(c, draft, 2)
    await edit(c, draft, 2, fields={"survey_phase_code": "PAINT_FINISH"})
    await publish(c, draft, 3)

# CON_039A_ORGANIZATION_WORK_TYPE_PHASE_V1

# CON_039C_VALIDATE_PARAMETER_CONDITIONS_AT_PUBLICATION_V1

# CON_039C_VALIDATE_PARAMETER_SCHEMAS_AT_PUBLICATION_V1
