"""Search both catalogs in SQLite with the existing project access policy."""
from datetime import timedelta
from hashlib import sha256
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import MetaData, insert, update

from database.repositories.construction.construction_work_type_search import ConstructionWorkTypeSearchRepository
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_work_type_search import (
    ConstructionWorkTypeSearchService, WorkTypeSearchValidationError,
)
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_types import local_table, revision


@pytest.fixture
def work_search(case):
    c = case
    c.sync.rollback()
    repo = ConstructionWorkTypeSearchRepository(c.session)
    metadata = MetaData()
    for attr in (
        "master_types", "master_versions", "organization_types", "organization_versions", "settings", "translations",
    ):
        table = getattr(repo, attr)
        model = NS(__tablename__=table.name, __table__=table)
        setattr(repo, attr, local_table(model, metadata))
    metadata.create_all(c.sync.get_bind())
    connection = c.sync.connection().connection.driver_connection
    connection.create_function("convert_to", 2, lambda value, encoding: value.encode(encoding))
    connection.create_function("sha256", 1, lambda value: sha256(value).digest())
    connection.create_function("encode", 2, lambda value, encoding: value.hex())
    connection.create_function("lower", 1, lambda value: None if value is None else value.lower())

    def jsonb_typeof(value):
        if value is None:
            return None
        types = {type(None): "null", dict: "object", list: "array", str: "string", bool: "boolean",
                 int: "number", float: "number"}
        return types[type(json.loads(value))]

    connection.create_function("jsonb_typeof", 1, jsonb_typeof)
    connection.create_function("jsonb_array_length", 1, lambda value: len(json.loads(value)))
    connection.create_function("jsonb_exists", 2, lambda value, key: key in json.loads(value))
    c.actor.language_code = "en"

    def master_root(number, code, active=True):
        return {"id": UUID(int=number), "code": code, "active": active}

    c.sync.execute(insert(repo.master_types), [
        master_root(1, "WALL_PAINT"), master_root(2, "WALL_PRIMER"),
        master_root(3, "HISTORICAL_COATING"), master_root(4, "WALL_DISABLED", False),
        master_root(5, "PERCENT_FINISH"),
    ])
    c.sync.execute(insert(repo.master_versions), [
        revision(11, 1, 1, name="Interior painting", published_at=c.now),
        revision(12, 1, 2, name="Future wall render", published_at=c.now + timedelta(days=1)),
        revision(21, 2, 1, name="Wall primer", published_at=c.now),
        revision(31, 3, 1, name="Legacy coating", published_at=c.now),
        revision(32, 3, 2, name="Exterior lining", published_at=c.now),
        revision(41, 4, 1, name="Wall disabled", published_at=c.now),
        revision(51, 5, 1, name="100% finish", published_at=c.now),
    ])
    stamps = {"created_by": c.user, "created_at": c.now, "updated_at": c.now, "row_version": 1}
    c.sync.execute(insert(repo.settings), [
        dict(stamps, id=uuid4(), tenant_id=c.tenant, master_work_type_id=UUID(int=1),
             enabled=True, label_override="Company wall paint"),
        dict(stamps, id=uuid4(), tenant_id=c.tenant, master_work_type_id=UUID(int=2),
             enabled=False, label_override=None),
        dict(stamps, id=uuid4(), tenant_id=c.foreign, master_work_type_id=UUID(int=1),
             enabled=False, label_override="Foreign override"),
    ])

    def org_root(number, tenant, active=True):
        return dict(
            stamps, id=UUID(int=number), tenant_id=tenant, code=f"WORK_{number}",
            active=active, source_master_work_type_id=None,
        )

    def org_version(number, root, tenant, version, name, *, draft=False):
        row = revision(number, root, version, name=name, published_at=None if draft else c.now)
        del row["master_work_type_id"]
        row["status"] = "DRAFT" if draft else "PUBLISHED"
        return dict(row, **stamps, tenant_id=tenant, organization_work_type_id=UUID(int=root))

    c.sync.execute(insert(repo.organization_types), [
        org_root(6, c.tenant), org_root(7, c.tenant), org_root(8, c.foreign), org_root(9, c.tenant, False),
    ])
    c.sync.execute(insert(repo.organization_versions), [
        org_version(61, 6, c.tenant, 1, "Company wall repair"),
        org_version(62, 6, c.tenant, 2, "Draft wall replacement", draft=True),
        org_version(71, 7, c.tenant, 1, "Draft wall finish", draft=True),
        org_version(81, 8, c.foreign, 1, "Foreign wall finish"),
        org_version(91, 9, c.tenant, 1, "Disabled wall finish"),
    ])
    c.sync.commit()
    c.sync.begin()
    c.project = NS(id=uuid4(), tenant_id=c.tenant, deleted_at=None)
    c.grant.role, c.grant.scope_type, c.grant.scope_id = "SURVEYOR", "project", c.project.id
    project_repo = NS(session=c.session, get_active_project=AsyncMock(return_value=c.project))
    c.search_repository = repo
    c.search_service = ConstructionWorkTypeSearchService(
        session=c.session, repository=repo, access_repository=c.access,
        project_repository=project_repo, now_provider=lambda: c.now,
    )
    return c


async def search(c, query, **options):
    return await c.search_service.search(actor=c.actor, project_id=c.project.id, query=query, **options)


@pytest.mark.asyncio
async def test_search_pages_both_sources_with_exact_versions(work_search):
    c = work_search
    first = await search(c, "  wall  ", limit=1)
    (master,) = first.items
    assert (master.work_type_source, master.version_id, master.name, master.label_override) == (
        "MASTER", UUID(int=11), "Interior painting", "Company wall paint",
    )
    assert first.next_cursor is not None
    second = await search(c, "wall", limit=1, after=first.next_cursor)
    (org,) = second.items
    assert (org.work_type_source, org.version_id, org.name, org.label_override) == (
        "ORGANIZATION", UUID(int=61), "Company wall repair", None,
    )
    assert second.next_cursor is None
    for query in ("Legacy coating", "Future wall render", "Draft wall", "Foreign wall", "Foreign override"):
        result = await search(c, query)
        assert result.items == () and result.next_cursor is None
    assert (await search(c, "INTERIOR PAINTING")).items == (master,)
    assert [item.version_id for item in (await search(c, "%")).items] == [UUID(int=51)]
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


def cached_name(c, version, original, translated, **changes):
    return {
        "id": uuid4(), "tenant_id": c.tenant,
        "entity_type": "construction.master_work_type_version", "entity_id": UUID(int=version),
        "field_name": "name", "source_language": "en", "target_language": "pl", "source_version": 1,
        "source_text_hash": sha256(original.encode("utf-8")).hexdigest(),
        "translated_text": translated, "translation_status": "VERIFIED", "translated_at": c.now,
        "reviewed_by": None, "row_version": 1, "created_at": c.now, "updated_at": c.now,
    } | changes


@pytest.mark.asyncio
async def test_search_uses_only_exact_current_language_and_tenant_translations(work_search):
    c = work_search
    c.actor.language_code = "pl"
    table = c.search_repository.translations
    c.sync.execute(insert(table), [
        cached_name(c, 11, "Interior painting", "Malowanie wewnętrzne"),
        cached_name(c, 61, "Company wall repair", "Malowanie ścian",
                    entity_type="construction.organization_work_type_version", translation_status="AUTO_TRANSLATED"),
        cached_name(c, 11, "Interior painting", "Foreign translation", tenant_id=c.foreign),
        cached_name(c, 11, "Interior painting", "Wrong revision", source_version=2),
        cached_name(c, 11, "Wrong source", "Wrong text hash"),
        cached_name(c, 11, "Interior painting", "Wrong source language", source_language="ru"),
        cached_name(c, 11, "Interior painting", "Wrong catalog origin",
                    entity_type="construction.organization_work_type_version"),
        cached_name(c, 21, "Wall primer", "Disabled catalog match"),
        cached_name(c, 11, "Interior painting", "Wrong field", field_name="label"),
        cached_name(c, 12, "Future wall render", "Future translation", source_version=2),
        cached_name(c, 32, "Exterior lining", "Stale version label", source_version=2, translation_status="STALE"),
        cached_name(c, 11, "Interior painting", "Other language", target_language="de"),
    ])
    first = await search(c, "MALOWANIE", limit=1)
    (master,) = first.items
    assert (master.name, master.localized_name) == ("Interior painting", "Malowanie wewnętrzne")
    assert first.next_cursor is not None
    second = await search(c, "MALOWANIE", limit=1, after=first.next_cursor)
    (org,) = second.items
    assert (org.name, org.localized_name) == ("Company wall repair", "Malowanie ścian")
    assert second.next_cursor is None
    for query in (
        "Foreign translation", "Wrong revision", "Wrong text hash", "Wrong source language",
        "Wrong catalog origin", "Disabled catalog match", "Wrong field",
        "Future translation", "Stale version label", "Other language",
    ):
        assert (await search(c, query)).items == ()
    c.actor.language_code = "de"
    with pytest.raises(WorkTypeSearchValidationError):
        await search(c, "MALOWANIE", after=first.next_cursor)
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_ukrainian_seed_precedes_automatic_but_yields_to_verified_name(work_search):
    c = work_search
    c.actor.language_code = "uk"
    repo = c.search_repository
    canonical = "Грунтование стен"
    c.sync.execute(insert(repo.master_types), {"id": UUID(int=10), "code": "WALL_PRIMING", "active": True})
    c.sync.execute(insert(repo.master_versions), revision(
        101, 10, 1, name=canonical, source_language="ru", published_at=c.now,
    ))
    c.sync.execute(insert(repo.translations), cached_name(
        c, 101, canonical, "Автоматичний текст", source_language="ru",
        target_language="uk", translation_status="AUTO_TRANSLATED",
    ))
    (first,) = (await search(c, "ҐРУНТУВАННЯ")).items
    assert first.localized_name == "Ґрунтування стін"
    assert (await search(c, "Автоматичний текст")).items == ()
    c.sync.execute(update(repo.translations).values(
        translated_text="Підготовка стін ґрунтом", translation_status="VERIFIED",
    ))
    (second,) = (await search(c, "ПІДГОТОВКА")).items
    assert second.localized_name == "Підготовка стін ґрунтом"
    assert second.version_id == first.version_id


@pytest.mark.asyncio
async def test_search_rechecks_access_and_checks_cursor_context(work_search):
    c = work_search
    first = await search(c, "wall", limit=1)
    assert first.next_cursor is not None
    with pytest.raises(WorkTypeSearchValidationError):
        await search(c, "primer", after=first.next_cursor)
    with pytest.raises(ConstructionScopeDeniedError):
        await c.search_service.search(actor=c.actor, project_id=uuid4(), query="wall")

    original = c.search_repository.search

    async def revoke(**kwargs):
        result = await original(**kwargs)
        c.membership = False
        return result

    c.search_repository.search = revoke
    with pytest.raises(ConstructionPermissionDeniedError):
        await search(c, "wall", after=first.next_cursor)
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_context_uses_current_version_applicability_before_limiting_the_list(work_search):
    c = work_search
    repo = c.search_repository
    master = repo.master_versions.c
    c.sync.execute(update(repo.master_versions).where(master.id == UUID(int=32)).values(
        survey_phase_code="TILING_STONE",
    ))
    c.sync.execute(update(repo.master_versions).where(master.id == UUID(int=51)).values(
        applicable_area_types=[], applicable_element_types=[],
    ))
    c.sync.execute(update(repo.settings).where(
        repo.settings.c.tenant_id == c.tenant, repo.settings.c.master_work_type_id == UUID(int=1),
    ).values(preferred=True))
    scope = {"tenant_id": c.tenant, "as_of": c.now, "language": "en",
             "phase_code": "PAINT_FINISH", "area_type": "ROOM"}
    items = await repo.list_context_candidates(**scope, element_type="WALL")
    assert [item["version_id"] for item in items] == [UUID(int=11), UUID(int=51), UUID(int=61)]
    assert items[0]["label_override"] == "Company wall paint"
    assert (await repo.list_context_candidates(**scope, element_type="WALL", limit=1)) == items[:1]

    for overrides in ({"element_type": None}, {"element_type": "FLOOR"}, {"area_type": "EXTERIOR", "element_type": "WALL"}):
        filtered = await repo.list_context_candidates(**(scope | overrides))
        assert [item["version_id"] for item in filtered] == [UUID(int=51)]

    # A historical publication must not be selected again when the latest
    # publication moved to another phase.
    assert UUID(int=31) not in {item["version_id"] for item in items}
    exact = (await search(c, "Exterior lining")).items
    assert [item.version_id for item in exact] == [UUID(int=32)]
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_context_includes_own_custom_phase_and_leaves_unevaluated_rules_in_full_search(work_search):
    c = work_search
    repo = c.search_repository
    c.sync.execute(update(repo.organization_versions).where(
        repo.organization_versions.c.id == UUID(int=61),
    ).values(survey_phase_code="COMPANY_CHECK"))
    scope = {"tenant_id": c.tenant, "as_of": c.now, "language": "en",
             "phase_code": "COMPANY_CHECK", "area_type": "ROOM", "element_type": "WALL"}
    (item,) = await repo.list_context_candidates(**scope)
    assert (item["work_type_source"], item["version_id"]) == ("ORGANIZATION", UUID(int=61))

    c.sync.execute(update(repo.organization_versions).where(
        repo.organization_versions.c.id == UUID(int=61),
    ).values(appearance_rule={"uninterpreted": True}))
    assert await repo.list_context_candidates(**scope) == ()
    assert [item.version_id for item in (await search(c, "Company wall repair")).items] == [UUID(int=61)]
    with pytest.raises(ValueError, match="bounded"):
        await repo.list_context_candidates(**scope, limit=21)

# CON_039_T57_CONTEXT_CATALOG_V1
