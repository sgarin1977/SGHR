"""Base commercial mapping schema and isolated SQL candidate selection."""
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import Column, MetaData, Table, insert, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from database.models import ConstructionWorkTypeCommercialMapping
from database.repositories.construction.construction_work_type_commercial_mappings import (
    ConstructionWorkTypeCommercialMappingRepository,
)
from test_construction_02_tax_profiles import LocalUTC, case


def test_mapping_orm_matches_verified_storage_shape():
    table = ConstructionWorkTypeCommercialMapping.__table__
    assert table.name == "work_type_commercial_mappings"
    assert {key.name for key in table.foreign_key_constraints} == {
        "fk_con_039h_mapping_master_version",
        "fk_con_039h_mapping_organization_version",
        "fk_con_039h_mapping_commercial_work",
    }
    assert table.c.master_work_type_version_id.computed.persisted
    assert table.c.organization_work_type_version_id.computed.persisted
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert "FOREIGN KEY(tenant_id, organization_work_type_version_id)" in ddl
    assert "FOREIGN KEY(tenant_id, organization_work_item_id)" in ddl
    assert "CHECK (technology_card_version_id IS NULL)" in ddl
    assert table.c.valid_from.type.timezone and table.c.valid_until.type.timezone


def local_table(source, metadata, names):
    return Table(source.name, metadata, *(
        Column(name, LocalUTC() if name in {"valid_from", "valid_until", "published_at"} else source.c[name].type.copy())
        for name in names
    ))


@pytest.fixture
def mapping_case(case):
    c = case
    c.sync.rollback()
    repo = ConstructionWorkTypeCommercialMappingRepository(c.session)
    metadata = MetaData()
    repo.table = local_table(repo.table, metadata, (
        "id", "tenant_id", "work_type_source", "work_type_version_id", "technology_card_version_id",
        "organization_work_item_id", "valid_from", "valid_until", "active", "row_version",
    ))
    repo.work_items = local_table(repo.work_items, metadata, ("id", "tenant_id", "active"))
    repo.master_versions = local_table(repo.master_versions, metadata, ("id", "status", "published_at"))
    repo.organization_versions = local_table(
        repo.organization_versions, metadata, ("id", "tenant_id", "status", "published_at"),
    )
    metadata.create_all(c.sync.get_bind())
    c.mapping_repository = repo
    c.version, c.foreign_version, c.item, c.disabled_item = (uuid4() for _ in range(4))
    c.sync.execute(insert(repo.master_versions).values(id=c.version, status="PUBLISHED", published_at=c.now))
    c.sync.execute(insert(repo.organization_versions), [
        {"id": c.version, "tenant_id": c.tenant, "status": "PUBLISHED", "published_at": c.now},
        {"id": c.foreign_version, "tenant_id": c.foreign, "status": "PUBLISHED", "published_at": c.now},
    ])
    c.sync.execute(insert(repo.work_items), [
        {"id": c.item, "tenant_id": c.tenant, "active": True},
        {"id": c.disabled_item, "tenant_id": c.tenant, "active": False},
    ])
    c.sync.commit()
    c.sync.begin()
    return c


def mapping(c, **changes):
    return dict(
        id=uuid4(), tenant_id=c.tenant, work_type_source="MASTER",
        work_type_version_id=c.version, technology_card_version_id=None,
        organization_work_item_id=c.item, valid_from=None, valid_until=None, active=True, row_version=1,
    ) | changes


async def candidates(c, **changes):
    request = dict(
        tenant_id=c.tenant, work_type_source="MASTER", work_type_version_id=c.version,
        technology_card_version_id=None, as_of=c.now,
    ) | changes
    return await c.mapping_repository.list_resolution_candidates(**request)


@pytest.mark.asyncio
async def test_base_lookup_checks_tenant_publication_source_and_window(mapping_case):
    c = mapping_case
    own = mapping(c, valid_from=c.now, valid_until=c.now + timedelta(days=1))
    org = mapping(c, work_type_source="ORGANIZATION")
    table = c.mapping_repository.table
    c.sync.execute(insert(table), [
        own, org,
        mapping(c, active=False),
        mapping(c, valid_until=c.now),
        mapping(c, valid_from=c.now + timedelta(seconds=1)),
        mapping(c, organization_work_item_id=c.disabled_item),
        mapping(c, tenant_id=c.foreign),
        mapping(c, work_type_source="ORGANIZATION", work_type_version_id=c.foreign_version),
    ])
    assert [row["id"] for row in await candidates(c)] == [own["id"]]
    assert [row["id"] for row in await candidates(c, technology_card_version_id=uuid4())] == [own["id"]]
    assert [row["id"] for row in await candidates(c, work_type_source="ORGANIZATION")] == [org["id"]]
    assert await candidates(c, work_type_source="ORGANIZATION", work_type_version_id=c.foreign_version) == ()
    assert await candidates(c, work_type_version_id=uuid4()) == ()

    c.sync.execute(update(c.mapping_repository.master_versions).values(status="DRAFT", published_at=None))
    assert await candidates(c) == ()
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_candidate_read_keeps_enough_rows_to_detect_ambiguous_mapping(mapping_case):
    c = mapping_case
    c.sync.execute(insert(c.mapping_repository.table), [mapping(c) for _ in range(3)])
    rows = await candidates(c)
    assert len(rows) == 2
    assert rows[0]["id"] < rows[1]["id"]
    assert c.session.commits == 0

    with pytest.raises(ValueError, match="aware"):
        await candidates(c, as_of=c.now.replace(tzinfo=None))
