"""ORM shape and isolated local query behavior for CON-021."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import Column, JSON, MetaData, Table, create_engine, insert
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from database.models import (
    ConstructionMasterWorkType, ConstructionMasterWorkTypeParameter, ConstructionMasterWorkTypeVersion,
)
from database.repositories.construction.construction_master_work_types import (
    ConstructionMasterWorkTypeRepository,
)

NOW = datetime(2026, 11, 23, 12, tzinfo=UTC)


def local_table(model, metadata):
    columns = [
        Column(
            column.name,
            JSON(none_as_null=True) if isinstance(column.type, JSONB) else column.type.copy(),
            primary_key=column.primary_key, nullable=column.nullable,
        )
        for column in model.__table__.columns
    ]
    return Table(model.__tablename__, metadata, *columns)


def revision(identifier, root, version, **overrides):
    return {
        "id": UUID(int=identifier), "master_work_type_id": UUID(int=root),
        "version": version, "category_code": "WALLS", "survey_phase_code": "PAINT_FINISH",
        "name": "Wall coating", "source_language": "en",
        "applicable_area_types": ["ROOM"], "applicable_element_types": ["WALL"],
        "appearance_rule": None, "structural_risk": "NONE",
        "requires_engineer_rule": None, "requires_design_rule": None, "photo_policy": "OPTIONAL",
        "status": "PUBLISHED", "published_at": NOW,
        **overrides,
    }


def parameter(identifier, version, code, order):
    return {
        "id": UUID(int=identifier), "work_type_version_id": UUID(int=version),
        "parameter_code": code, "label": code, "value_type": "NUMBER", "unit_code": None,
        "source": "MEASURED", "required_rule": True, "show_if": None,
        "validation_schema": {}, "sort_order": order,
    }


@pytest.fixture
def catalog():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    root = local_table(ConstructionMasterWorkType, metadata)
    versions = local_table(ConstructionMasterWorkTypeVersion, metadata)
    parameters = local_table(ConstructionMasterWorkTypeParameter, metadata)
    metadata.create_all(engine)
    try:
        with Session(engine) as db, db.begin():
            db.execute(insert(root), [
                {"id": UUID(int=i), "code": f"WORK_{i}", "active": i != 2} for i in range(1, 5)
            ])
            db.execute(insert(versions), [
                revision(11, 1, 1), revision(12, 1, 2),
                revision(13, 1, 3, status="DRAFT", published_at=None),
                revision(14, 1, 4, published_at=NOW + timedelta(days=1)),
                revision(21, 2, 1), revision(31, 3, 1),
                revision(41, 4, 1, published_at=NOW + timedelta(days=1)),
            ])
            db.execute(insert(parameters), [
                parameter(101, 11, "WIDTH", 2), parameter(102, 11, "LENGTH", 2),
                parameter(103, 11, "AREA", 1), parameter(104, 12, "COATS", 1),
                parameter(105, 13, "DRAFT", 1), parameter(106, 14, "FUTURE", 1),
            ])
            repo = ConstructionMasterWorkTypeRepository(NS(execute=AsyncMock(side_effect=db.execute)))
            repo.work_types, repo.versions, repo.parameters = root, versions, parameters
            yield repo
    finally:
        engine.dispose()


def test_master_models_preserve_identity_and_exact_version_relations():
    root = ConstructionMasterWorkType.__table__
    version = ConstructionMasterWorkTypeVersion.__table__
    param = ConstructionMasterWorkTypeParameter.__table__
    assert set(root.c.keys()) == {"id", "code", "active"}
    assert version.c.published_at.type.timezone and version.c.published_at.nullable
    assert not version.c.source_language.nullable
    assert {key.target_fullname for key in version.foreign_keys} == {"master_work_types.id"}
    assert {key.target_fullname for key in param.foreign_keys} == {"master_work_type_versions.id"}
    assert any(c.name == "uq_con_021_master_parameter" for c in param.constraints)
    assert all(next(iter(col.foreign_keys)).ondelete == "RESTRICT" for col in (
        version.c.master_work_type_id, param.c.work_type_version_id,
    ))


@pytest.mark.asyncio
async def test_list_returns_one_active_published_version_per_identity(catalog):
    first, = await catalog.list_latest(as_of=NOW, limit=1)
    assert (first["work_type_id"], first["version_id"], first["version"]) == (
        UUID(int=1), UUID(int=12), 2,
    )
    second, = await catalog.list_latest(as_of=NOW, limit=2, after_work_type_id=first["work_type_id"])
    assert (second["work_type_id"], second["version_id"]) == (UUID(int=3), UUID(int=31))


@pytest.mark.asyncio
async def test_exact_history_and_parameter_queries_never_follow_another_version(catalog):
    older = await catalog.get_version(work_type_id=UUID(int=1), version_id=UUID(int=11), as_of=NOW)
    assert older["version"] == 1
    prior = await catalog.get_version(work_type_id=UUID(int=2), version_id=UUID(int=21), as_of=NOW)
    assert prior["active"] is False
    parameters = await catalog.list_parameters(
        work_type_id=UUID(int=1), version_id=UUID(int=11), as_of=NOW,
    )
    assert [row["parameter_code"] for row in parameters] == ["AREA", "LENGTH", "WIDTH"]
    for root, version in ((2, 11), (1, 13), (1, 14)):
        filters = {"work_type_id": UUID(int=root), "version_id": UUID(int=version), "as_of": NOW}
        assert await catalog.get_version(**filters) is None
        assert await catalog.list_parameters(**filters) == ()


@pytest.mark.asyncio
async def test_bad_scope_selectors_do_not_reach_sql(catalog):
    with pytest.raises(ValueError):
        await catalog.list_latest(as_of=NOW, limit=0)
    with pytest.raises(ValueError):
        await catalog.list_latest(as_of=NOW, limit=1, after_work_type_id="1")
    with pytest.raises(ValueError):
        await catalog.list_latest(as_of=NOW.replace(tzinfo=None), limit=1)
    with pytest.raises(ValueError):
        await catalog.get_version(work_type_id=UUID(int=1), version_id="11", as_of=NOW)
    catalog.session.execute.assert_not_awaited()



@pytest.mark.asyncio
async def test_current_publication_is_selected_only_within_the_requested_active_type(catalog):
    current = await catalog.get_latest_version(work_type_id=UUID(int=1), as_of=NOW)
    assert current["version_id"] == UUID(int=12)
    for unavailable in (2, 4, 999):
        assert await catalog.get_latest_version(work_type_id=UUID(int=unavailable), as_of=NOW) is None



@pytest.mark.asyncio
async def test_organization_settings_query_is_filtered_by_tenant_and_page_ids():
    from database.models import ConstructionOrganizationWorkTypeSetting
    from database.repositories.construction.construction_organization_work_type_settings import (
        ConstructionOrganizationWorkTypeSettingsRepository,
    )

    metadata = MetaData()
    table = local_table(ConstructionOrganizationWorkTypeSetting, metadata)
    assert {key.target_fullname for key in ConstructionOrganizationWorkTypeSetting.__table__.foreign_keys} == {
        "tenants.id", "master_work_types.id", "users.id",
    }
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    tenant, other_tenant, work_type, other_type = (UUID(int=i) for i in range(1, 5))
    try:
        with Session(engine) as db, db.begin():
            rows = [
                {
                    "id": UUID(int=i), "tenant_id": owner, "master_work_type_id": kind,
                    "enabled": False, "display_order": None, "preferred": None, "label_override": label,
                    "row_version": 1, "created_by": UUID(int=9), "created_at": NOW, "updated_at": NOW,
                }
                for i, owner, kind, label in (
                    (10, tenant, work_type, "Own"), (11, other_tenant, work_type, "Other organization"),
                    (12, tenant, other_type, "Another work type"),
                )
            ]
            db.execute(insert(table), rows)
            repo = ConstructionOrganizationWorkTypeSettingsRepository(NS(execute=AsyncMock(side_effect=db.execute)))
            repo.table = table
            found, = await repo.list_settings(tenant_id=tenant, work_type_ids=(work_type,))
            assert found["tenant_id"] == tenant and found["label_override"] == "Own"
            assert await repo.list_settings(tenant_id=tenant, work_type_ids=()) == ()
            repo.session.execute.assert_awaited_once()
    finally:
        engine.dispose()
