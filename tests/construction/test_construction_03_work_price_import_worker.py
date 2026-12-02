"""Local processing of the CON-030 price preview queue."""
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from database.repositories.job_queue import JobLeaseLostError, PostgresJobQueue
from services.construction import construction_work_price_import_worker as worker_module
from services.construction.construction_jobs import ConstructionBackgroundJobWorker
from services.construction.construction_work_price_import_artifact import decode_work_price_preview
from services.construction.construction_work_price_import_queue import RESOURCE_TYPE
from services.construction.construction_work_price_import_service import ConstructionWorkPriceImportService
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books
from test_construction_03_work_price_import_queue import import_queue, ready_file, submit
from test_construction_03_work_price_xlsx import row, workbook
from test_construction_03_work_prices import create_book, work_prices


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ready", "malformed", "lost_lease", "expired_during_preview", "different_resource"])
async def test_work_price_preview_worker(import_queue, monkeypatch, outcome):
    c = import_queue
    c.jobs.c.lease_expires_at.type = LocalUTC()
    c.session.flush = AsyncMock(side_effect=c.sync.flush)
    book = await create_book(c)
    ready_file(c, book)
    queued = await submit(c, book)
    file_id = uuid4()
    c.sync.execute(insert(c.imports.metadata.tables["file_storage_objects"]), {"id": file_id})
    if outcome == "different_resource":
        c.sync.execute(c.jobs.update().where(c.jobs.c.id == queued.job_id).values(resource_type="other_import"))
    c.sync.commit()

    source = b"invalid XLSX" if outcome == "malformed" else workbook(
        row(5, c.item, '<c r="C5"><v>100.00000001</v></c>'),
    )
    storage = SimpleNamespace(read_source=AsyncMock(return_value=source), write_preview=AsyncMock(return_value=file_id))
    platform = SimpleNamespace(commit=AsyncMock())
    identity = SimpleNamespace(require_actor=AsyncMock(return_value=c.actor))
    now = c.now
    preview_scope = False

    def clock():
        return now

    async def read_source(**kwargs):
        nonlocal now
        if outcome == "expired_during_preview":
            now += timedelta(seconds=30)
        return source

    storage.read_source.side_effect = read_source

    @asynccontextmanager
    async def scoped_transaction(*, tenant_id):
        nonlocal preview_scope
        assert tenant_id == c.tenant
        preview_scope = True
        try:
            yield c.session
        finally:
            preview_scope = False

    async def write_preview(**kwargs):
        assert not preview_scope
        return file_id

    storage.write_preview.side_effect = write_preview
    monkeypatch.setattr(
        worker_module, "build_construction_work_price_import_service",
        lambda *, session: ConstructionWorkPriceImportService(prices=c.price_service),
    )
    repository = c.import_queue.repository
    # Use the SQLite fixture table so updated_at is returned as UTC.
    monkeypatch.setattr(repository, "table", c.imports)
    queue = worker_module.WorkPricePreviewQueue(
        session=c.session, tenant_id=c.tenant, prices=c.price_service, repository=repository,
        identity=identity, model=c.queue.model, clock=clock,
    )
    handler = worker_module.WorkPricePreviewHandler(
        repository=repository, platform_session=platform, identity=identity,
        artifact_storage=storage, scoped_transaction=scoped_transaction,
        lease_owner="local-test", clock=clock,
    )
    worker = ConstructionBackgroundJobWorker(
        queue=queue, handlers={worker_module.JOB_TYPE: handler}, lease_owner="local-test",
        lease_duration=timedelta(seconds=30), clock=clock,
    )
    if outcome == "lost_lease":
        async def lose_lease(*args, **kwargs):
            assert c.sync.execute(select(c.imports.c.preview_file_id)).scalar_one() == file_id
            raise JobLeaseLostError("Local controlled lease failure.")
        monkeypatch.setattr(PostgresJobQueue, "mark_ready", lose_lease)

    begin(c)
    if outcome in {"lost_lease", "expired_during_preview"}:
        with pytest.raises(JobLeaseLostError):
            await worker.run_once()
        if outcome == "expired_during_preview":
            await c.session.rollback()
        assert c.session.in_transaction() is False
    else:
        assert await worker.run_once() == (None if outcome == "different_resource" else queued.job_id)
        await c.session.commit()

    info = c.sync.execute(select(c.imports)).mappings().one()
    job = c.sync.execute(select(c.jobs)).mappings().one()
    assert info["applied_at"] is None
    if outcome == "ready":
        stored = storage.write_preview.await_args.kwargs
        preview = decode_work_price_preview(
            content=stored["artifact"].content, expected_sha256=info["preview_sha256"], binding=stored["binding"],
        )
        assert preview.rows[0].row.amount == Decimal("100.00000001")
        assert (info["preview_file_id"], info["row_version"]) == (file_id, 2)
        assert (job["status"], job["result_reference"]) == ("READY", f"{RESOURCE_TYPE}:{queued.import_id}")
    else:
        assert (info["preview_file_id"], info["preview_sha256"], info["row_version"]) == (None, None, 1)
        assert job["result_reference"] is None
        assert job["status"] == ("FAILED" if outcome == "malformed" else "QUEUED")

    if outcome in {"ready", "lost_lease"}:
        platform.commit.assert_awaited_once()
    else:
        storage.write_preview.assert_not_awaited()
        platform.commit.assert_not_awaited()
    if outcome == "different_resource":
        storage.read_source.assert_not_awaited()
    if outcome == "malformed":
        assert job["error_code"] == "WORK_PRICE_WORKBOOK_INVALID"
