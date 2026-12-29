"""Resolve exact work versions under the project's survey permission."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, update

from database.models import ConstructionMasterWorkTypeParameter, ConstructionOrganizationWorkTypeParameter
from database.repositories.construction.construction_master_work_types import ConstructionMasterWorkTypeRepository
from database.repositories.construction.construction_organization_work_type_settings import (
    ConstructionOrganizationWorkTypeSettingsRepository,
)
from database.repositories.construction.construction_organization_work_types import ConstructionOrganizationWorkTypeRepository
from services.construction.construction_organization_template_definitions import (
    validate_organization_template_definition,
)
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_project_work_type_bindings import (
    ConstructionProjectWorkTypeBindingService, WorkTypeBindingOperationError, WorkTypeBindingUnavailable,
    WorkTypeBindingValidationError,
)
from services.construction.construction_template_work_type_bindings import ConstructionTemplateWorkTypeBindingValidator
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_02_starter_template_catalog import definition
from test_construction_03_master_work_types import local_table, parameter
from test_construction_04_work_type_search import work_search


@pytest.fixture
def bindings(work_search):
    c = work_search
    c.session.get_transaction = c.sync.get_transaction
    catalog = c.search_repository
    master = ConstructionMasterWorkTypeRepository(c.session)
    organization = ConstructionOrganizationWorkTypeRepository(c.session)
    settings = ConstructionOrganizationWorkTypeSettingsRepository(c.session)
    master.work_types, master.versions = catalog.master_types, catalog.master_versions
    organization.work_types, organization.versions = catalog.organization_types, catalog.organization_versions
    settings.table = catalog.settings
    master.versions.c.published_at.type = LocalUTC()
    organization.versions.c.published_at.type = LocalUTC()
    metadata = master.versions.metadata
    master.parameters = local_table(ConstructionMasterWorkTypeParameter, metadata)
    organization.parameters = local_table(ConstructionOrganizationWorkTypeParameter, metadata)
    connection = c.sync.connection()
    master.parameters.create(connection)
    organization.parameters.create(connection)
    c.sync.execute(insert(master.parameters), [
        parameter(301, 31, "LENGTH", 1), parameter(302, 32, "COATS", 1),
    ])

    def org_fact(identifier, version, code):
        fact = parameter(identifier, version, code, 1)
        fact["organization_work_type_version_id"] = fact.pop("work_type_version_id")
        return dict(fact, tenant_id=c.tenant)

    c.sync.execute(insert(organization.parameters), [
        org_fact(601, 61, "AREA"), org_fact(602, 62, "DRAFT_LENGTH"),
    ])
    c.native_master = master
    c.template_repository = SimpleNamespace(
        session=c.session, get_version_header=AsyncMock(), get_content=AsyncMock(),
    )
    c.bindings = ConstructionProjectWorkTypeBindingService(
        session=c.session, master_repository=master, organization_repository=organization,
        settings_repository=settings, access_repository=c.access,
        project_repository=SimpleNamespace(session=c.session, get_active_project=AsyncMock(return_value=c.project)),
        now_provider=lambda: c.now, template_repository=c.template_repository,
    )
    return c


async def resolve(c, source, work, *, pinned=None, policy=None, project_id=None):
    return await c.bindings.resolve(
        actor=c.actor, project_id=project_id or c.project.id,
        work_type_source=source, work_type_id=UUID(int=work),
        work_type_version_policy=policy or ("PINNED" if pinned is not None else "CURRENT_PUBLISHED"),
        pinned_work_type_version_id=None if pinned is None else UUID(int=pinned),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source,work,pinned,version,code", [
    ("MASTER", 3, None, 32, "COATS"),
    ("MASTER", 3, 31, 31, "LENGTH"),
    ("ORGANIZATION", 6, None, 61, "AREA"),
    ("ORGANIZATION", 6, 61, 61, "AREA"),
])
async def test_project_resolves_work_version_and_exact_fact_schema(bindings, source, work, pinned, version, code):
    c = bindings
    snapshot = await resolve(c, source, work, pinned=pinned)
    assert (snapshot.work_type_source, snapshot.work_type_id, snapshot.work_type_version_id) == (
        source, UUID(int=work), UUID(int=version),
    )
    assert [parameter["parameter_code"] for parameter in snapshot.parameter_schema_snapshot] == [code]
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_binding_rejects_wrong_source_wrong_type_and_unavailable_publications(bindings):
    c = bindings
    for source, work, pinned in (
        ("ORGANIZATION", 3, 31), ("MASTER", 6, 61), ("MASTER", 1, 31),
        ("MASTER", 1, 12), ("MASTER", 2, None), ("MASTER", 4, 41),
        ("ORGANIZATION", 6, 62), ("ORGANIZATION", 8, 81), ("ORGANIZATION", 9, None),
    ):
        with pytest.raises(WorkTypeBindingUnavailable):
            await resolve(c, source, work, pinned=pinned)

    with pytest.raises(WorkTypeBindingValidationError):
        await resolve(c, "MASTER", 3, pinned=31, policy="CURRENT_PUBLISHED")
    with pytest.raises(WorkTypeBindingValidationError):
        await resolve(c, "MASTER", 3, policy="PINNED")


@pytest.mark.asyncio
async def test_binding_rechecks_project_scope_and_membership(bindings):
    c = bindings
    with pytest.raises(ConstructionScopeDeniedError):
        await resolve(c, "MASTER", 3, project_id=uuid4())

    original = c.native_master.list_parameters

    async def revoke_membership(**kwargs):
        rows = await original(**kwargs)
        c.membership = False
        return rows

    c.native_master.list_parameters = revoke_membership
    with pytest.raises(ConstructionPermissionDeniedError):
        await resolve(c, "MASTER", 3)


def template_rows(c, *, inactive_work_id=None):
    payload = definition()
    first, other = payload["sections"]
    current = {
        "work_type_source": "MASTER", "work_type_id": str(UUID(int=1)),
        "work_type_version_policy": "CURRENT_PUBLISHED",
    }
    first["questions"][1].update(current)
    first["questions"].extend([
        dict(current, code="REPEAT_AREA", question_type="BOOLEAN", label_key="area",
             required=False, active=True, sort_order=30),
        dict(code="ORG_FACT", question_type="BOOLEAN", label_key="area",
             required=False, active=True, sort_order=40,
             work_type_source="ORGANIZATION", work_type_id=str(UUID(int=6)),
             work_type_version_policy="PINNED", pinned_work_type_version_id=str(UUID(int=61))),
        dict(current, code="INACTIVE_QUESTION", question_type="BOOLEAN", label_key="area",
             required=False, active=False, sort_order=50, work_type_id=str(inactive_work_id or uuid4())),
    ])
    other["active"] = False
    other["questions"].append(dict(
        current, code="INACTIVE_SECTION_FACT", question_type="BOOLEAN", label_key="area",
        required=False, active=True, sort_order=20, work_type_id=str(inactive_work_id or uuid4()),
    ))
    checked = validate_organization_template_definition(payload, source_language="en")
    canonical = checked.payload()
    header = {
        "version_id": uuid4(), "tenant_id": c.tenant, "template_id": uuid4(),
        "code": "SURVEY_TEMPLATE", "active": True, "template_row_version": 1,
        "version": 1, "version_row_version": 1, "status": "PUBLISHED",
        "source_starter_version_id": None, "definition_schema_version": 1, "source_language": "en",
        "title_key": canonical["title_key"], "description_key": canonical["description_key"],
        "labels": canonical["labels"], "content_hash": checked.content_hash, "created_by": c.user,
        "created_at": c.now, "updated_at": c.now, "published_at": c.now,
    }
    common = {
        "tenant_id": c.tenant, "template_version_id": header["version_id"], "row_version": 1,
        "created_at": c.now, "updated_at": c.now,
    }
    sections, questions = [], []
    for section in canonical["sections"]:
        section_id = uuid4()
        sections.append(common | {"id": section_id, "after_base_phase_code": None} | {
            key: value for key, value in section.items() if key != "questions"
        })
        for question in section["questions"]:
            row = dict(question)
            for field in ("work_type_id", "pinned_work_type_version_id"):
                if row[field] is not None:
                    row[field] = UUID(row[field])
            questions.append(common | {"id": uuid4(), "template_section_id": section_id} | row)
    c.template_repository.get_version_header.return_value = header
    c.template_repository.get_content.return_value = {"sections": sections, "questions": questions}
    return header, {row["code"]: row["id"] for row in questions}


@pytest.mark.asyncio
async def test_prepare_template_reads_exact_version_and_freezes_all_bindings_at_one_instant(bindings):
    c = bindings
    header, question_ids = template_rows(c)
    start = c.now
    read_current = c.native_master.get_latest_version

    async def advance_clock(**kwargs):
        c.now += timedelta(days=2)
        return await read_current(**kwargs)

    c.native_master.get_latest_version = AsyncMock(side_effect=advance_clock)
    read_pinned = c.bindings.organization.read_published_version
    c.bindings.organization.read_published_version = AsyncMock(wraps=read_pinned)
    prepared = await c.bindings.prepare_template(
        actor=c.actor, project_id=c.project.id, template_version_id=header["version_id"],
    )
    assert prepared.template.version_id == header["version_id"]
    assert prepared.template.content_hash == header["content_hash"]
    result = dict(prepared.work_type_bindings)
    assert list(result) == [question_ids[code] for code in ("AREA", "REPEAT_AREA", "ORG_FACT")]
    assert result[question_ids["AREA"]].work_type_version_id == UUID(int=11)
    assert result[question_ids["REPEAT_AREA"]] == result[question_ids["AREA"]]
    assert result[question_ids["ORG_FACT"]].work_type_version_id == UUID(int=61)
    assert [item["parameter_code"] for item in result[question_ids["ORG_FACT"]].parameter_schema_snapshot] == ["AREA"]
    c.template_repository.get_version_header.assert_awaited_once_with(
        tenant_id=c.tenant, version_id=header["version_id"], as_of=start,
    )
    c.native_master.get_latest_version.assert_awaited_once_with(work_type_id=UUID(int=1), as_of=start)
    c.bindings.organization.read_published_version.assert_awaited_once_with(
        tenant_id=c.tenant, work_type_id=UUID(int=6), version_id=UUID(int=61), as_of=start,
    )
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_template_requires_project_scope_and_valid_exact_version(bindings):
    c = bindings
    header, _ = template_rows(c)
    with pytest.raises(ConstructionScopeDeniedError):
        await c.bindings.prepare_template(
            actor=c.actor, project_id=uuid4(), template_version_id=header["version_id"],
        )
    c.template_repository.get_version_header.assert_not_awaited()

    request = {"actor": c.actor, "project_id": c.project.id, "template_version_id": header["version_id"]}
    c.template_repository.get_version_header.return_value = header | {"active": False}
    with pytest.raises(WorkTypeBindingUnavailable):
        await c.bindings.prepare_template(**request)
    c.template_repository.get_content.assert_not_awaited()

    c.template_repository.get_version_header.return_value = header | {"content_hash": "0" * 64}
    with pytest.raises(WorkTypeBindingOperationError):
        await c.bindings.prepare_template(**request)

# CON_039IJ_PREPARE_SURVEY_TEMPLATE_V1


@pytest.mark.asyncio
async def test_publication_and_survey_preparation_agree_on_master_availability(bindings):
    c = bindings
    master_id = UUID(int=1)
    header, _ = template_rows(c, inactive_work_id=master_id)
    request = {"actor": c.actor, "project_id": c.project.id, "template_version_id": header["version_id"]}
    prepared = await c.bindings.prepare_template(**request)
    registry = ConstructionTemplateWorkTypeBindingValidator(session=c.session, now_provider=lambda: c.now)
    registry.master = (c.native_master.work_types, c.native_master.versions)
    registry.organization = (c.bindings.organization.work_types, c.bindings.organization.versions)
    registry.master_settings = c.bindings.settings.table

    assert await registry.validate_template_bindings(actor=c.actor, definition=prepared.template.definition)
    c.sync.execute(update(registry.master_settings).where(
        registry.master_settings.c.tenant_id == c.tenant,
        registry.master_settings.c.master_work_type_id == master_id,
    ).values(enabled=False))
    assert not await registry.validate_template_bindings(actor=c.actor, definition=prepared.template.definition)
    with pytest.raises(WorkTypeBindingUnavailable):
        await c.bindings.prepare_template(**request)

# CON_039J_BINDING_AVAILABILITY_PARITY_V1

# CON_039A_VERSIONED_TEMPLATE_PHASE_V1


@pytest.mark.asyncio
async def test_con039i_prepared_template_keeps_exact_version_after_new_publication(bindings):
    c = bindings
    first, _ = template_rows(c)
    first["version"] = 5
    first_content = c.template_repository.get_content.return_value
    older = await c.bindings.prepare_template(
        actor=c.actor, project_id=c.project.id, template_version_id=first["version_id"],
    )
    second, _ = template_rows(c)
    second.update(template_id=first["template_id"], version=6)
    second_content = c.template_repository.get_content.return_value
    assert second["version_id"] != first["version_id"]
    newer = await c.bindings.prepare_template(
        actor=c.actor, project_id=c.project.id, template_version_id=second["version_id"],
    )
    assert (older.template.version, older.template.version_id) == (5, first["version_id"])
    assert (newer.template.version, newer.template.version_id) == (6, second["version_id"])
    assert older.template.template_id == newer.template.template_id
    assert older.template.sections[0].id == first_content["sections"][0]["id"]
    assert newer.template.sections[0].id == second_content["sections"][0]["id"]
    assert c.session.commits == 0
