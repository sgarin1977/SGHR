"""CON-030 import submission with local metadata and the shared job queue."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import Column, DefaultClause, Table, Uuid, insert, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import registry

from database.models import ConstructionBackgroundJobRecord, ConstructionWorkPriceImport
from database.repositories.construction.construction_work_price_imports import ConstructionWorkPriceImportRepository
from database.repositories.job_queue import PostgresJobQueue
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_price_books import PriceBookNotFoundError
from services.construction.construction_work_price_import_queue import (
    RESOURCE_TYPE, SOURCE_FILE_ENTITY_TYPE, XLSX_MIME_TYPE, ConstructionWorkPriceImportQueue,
    WorkPriceImportKeyConflictError, work_price_import_source_prefix,
)
from test_construction_02_tax_profiles import LocalSession, LocalUTC, case
from test_construction_03_price_books import begin, books
from test_construction_03_work_prices import create_book, work_prices


@pytest.fixture
def import_queue(work_prices, monkeypatch):
    c = work_prices
    metadata = c.table.metadata
    files = Table("file_storage_objects", metadata, Column("id", Uuid, primary_key=True))
    c.imports = ConstructionWorkPriceImport.__table__.to_metadata(metadata)
    c.jobs = ConstructionBackgroundJobRecord.__table__.to_metadata(metadata)
    for table in (c.imports, c.jobs):
        for name in ("created_at", "updated_at"):
            table.c[name].type = LocalUTC()
    for name in ("created_at", "updated_at"):
        c.imports.c[name].server_default = DefaultClause(text("'2026-01-01 00:00:00.000000'"))
    for constraint in tuple(c.imports.constraints):
        if constraint.name in {
            "ck_work_price_import_sheet", "ck_work_price_import_preview",
            "ck_work_price_import_applied", "ck_work_price_import_timestamps",
        }:
            c.imports.constraints.remove(constraint)
    metadata.create_all(c.sync.get_bind(), tables=[files, c.imports, c.jobs])
    c.source_file_id = uuid4()
    c.sync.execute(insert(files), {"id": c.source_file_id})
    c.sync.commit()

    mapper = registry()
    local_job = type("LocalWorkPriceImportJob", (), {})
    mapper.map_imperatively(local_job, c.jobs)
    monkeypatch.setattr("database.repositories.job_queue.postgresql_insert", sqlite_insert)
    c.queue = PostgresJobQueue(
        c.session, model=local_job,
        idempotency_columns=("tenant_id", "user_id", "job_type", "idempotency_key"),
        idempotency_payload_columns=("resource_type", "resource_id"),
    )
    c.source_files = SimpleNamespace(
        session=LocalSession(c.sync), get_downloadable_file=AsyncMock(),
    )
    c.import_queue = ConstructionWorkPriceImportQueue(
        prices=c.price_service, repository=ConstructionWorkPriceImportRepository(c.session),
        queue=c.queue, files=c.source_files,
    )
    try:
        yield c
    finally:
        c.sync.close()
        mapper.dispose()


def ready_file(c, book, **overrides):
    values = dict(
        id=c.source_file_id, tenant_id=c.tenant, owner_user_id=c.user,
        entity_type=SOURCE_FILE_ENTITY_TYPE, entity_id=book.id, file_type="xlsx",
        mime_type=XLSX_MIME_TYPE, status="ready", visibility_scope="private", public_url=None,
        antivirus_status="clean", size_bytes=1024,
        storage_path=work_price_import_source_prefix(tenant_id=c.tenant, book_id=book.id) + f"{uuid4()}.xlsx",
    )
    c.source_files.get_downloadable_file.return_value = SimpleNamespace(**(values | overrides))


async def submit(c, book, **overrides):
    begin(c)
    values = dict(
        actor=c.actor, book_id=book.id, source_file_id=c.source_file_id,
        sheet_name="Prices", idempotency_key="work-import-client-key",
    )
    return await c.import_queue.submit(**(values | overrides))


@pytest.mark.asyncio
async def test_submission_creates_one_bound_metadata_record_and_one_job(import_queue):
    c = import_queue
    book = await create_book(c)
    ready_file(c, book)
    commits = c.session.commits
    queued = await submit(c, book)
    assert c.session.commits == commits + 1
    assert await submit(c, book) == queued
    with pytest.raises(WorkPriceImportKeyConflictError):
        await submit(c, book, sheet_name="Other")
    c.source_files.get_downloadable_file.assert_awaited_once_with(
        tenant_id=c.tenant, owner_user_id=c.user, file_id=c.source_file_id,
    )
    info = c.sync.execute(select(c.imports)).mappings().one()
    job = c.sync.execute(select(c.jobs)).mappings().one()
    assert (info["id"], info["price_book_id"], info["source_file_id"]) == (queued.import_id, book.id, c.source_file_id)
    assert info["preview_file_id"] is None and info["applied_at"] is None
    assert (job["id"], job["resource_id"], job["resource_type"]) == (queued.job_id, queued.import_id, RESOURCE_TYPE)
    assert job["job_type"] == "BULK_IMPORT" and job["status"] == "QUEUED" and job["progress"] == 0
    assert job["tenant_id"] == c.tenant and job["user_id"] == c.user
    assert "work-import-client-key" not in job["idempotency_key"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["tenant_id", "owner_user_id", "entity_id", "status", "storage_path", "antivirus_status"])
async def test_unavailable_file_creates_neither_metadata_nor_job(import_queue, fault):
    c = import_queue
    book = await create_book(c)
    value = {
        "status": "pending_upload", "storage_path": "unrelated.xlsx", "antivirus_status": "quarantined",
    }.get(fault, uuid4())
    ready_file(c, book, **{fault: value})
    with pytest.raises(PriceBookNotFoundError, match="Work price import file is unavailable"):
        await submit(c, book)
    assert c.sync.execute(select(c.imports)).all() == c.sync.execute(select(c.jobs)).all() == []


@pytest.mark.asyncio
async def test_membership_revocation_after_enqueue_rolls_both_records_back(import_queue):
    c = import_queue
    book = await create_book(c)
    ready_file(c, book)
    enqueue = c.queue.enqueue

    async def revoke(**kwargs):
        job_id = await enqueue(**kwargs)
        c.membership = False
        return job_id

    c.queue.enqueue = revoke
    with pytest.raises(ConstructionPermissionDeniedError):
        await submit(c, book)
    assert c.sync.execute(select(c.imports)).all() == c.sync.execute(select(c.jobs)).all() == []
