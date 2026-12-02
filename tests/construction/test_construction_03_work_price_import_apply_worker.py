"""Local transactions for the CON-030 application worker."""
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from database.repositories.job_queue import JobLeaseLostError
from services.construction import construction_work_price_import_apply_worker as worker
from services.construction.construction_work_price_import import WorkPriceImportRow
from services.construction.construction_work_price_import_confirmation import ConstructionWorkPriceImportConfirmation
from services.construction.construction_work_price_import_queue import APPLY_RESOURCE_TYPE, RESOURCE_TYPE
from services.construction.construction_work_price_import_service import ConstructionWorkPriceImportService
from services.module_access import SuiteDisabledError
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books
from test_construction_03_work_price_import_queue import import_queue, ready_file, submit
from test_construction_03_work_prices import audits, create, create_book, work_prices


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ready", "stale", "denied_before_commit", "lease_lost", "preview_only"])
async def test_apply_worker_claims_and_finalizes_confirmed_jobs(import_queue, monkeypatch, scenario):
    c = import_queue
    c.jobs.c.lease_expires_at.type = LocalUTC()
    c.imports.c.applied_at.type = LocalUTC()
    c.session.flush = AsyncMock(side_effect=c.sync.flush)
    repository = c.import_queue.repository
    monkeypatch.setattr(repository, "table", c.imports)
    book = await create_book(c)
    ready_file(c, book)
    preview = await submit(c, book)

    imports = ConstructionWorkPriceImportService(prices=c.price_service)
    amount = Decimal("23.00000001")
    begin(c)
    shown = await imports.preview_rows(
        actor=c.actor, book_id=book.id, rows=(WorkPriceImportRow(2, c.item, "M2", amount),),
    )
    c.sync.rollback()
    queued = None
    if scenario != "preview_only":
        file_id = uuid4()
        c.sync.execute(insert(c.imports.metadata.tables["file_storage_objects"]), {"id": file_id})
        c.sync.execute(c.imports.update().where(c.imports.c.id == preview.import_id).values(
            preview_file_id=file_id, preview_sha256="a" * 64, row_version=2,
        ))
        c.sync.execute(c.jobs.update().where(c.jobs.c.id == preview.job_id).values(
            status="READY", progress=100, result_reference=f"{RESOURCE_TYPE}:{preview.import_id}",
        ))
        c.sync.commit()
        begin(c)
        queued = await c.import_queue.submit_confirmation(
            actor=c.actor, import_id=preview.import_id, idempotency_key="confirm-worker",
        )
    if scenario == "stale":
        await create(c, book, Decimal("99"))

    now = c.now
    duration = timedelta(seconds=30)
    commits_before = c.session.commits
    access_checks = 0
    platform = object()

    @asynccontextmanager
    async def local_scope(*, tenant_id):
        assert tenant_id == c.tenant
        begin(c)
        try:
            yield c.session
        except BaseException:
            if c.session.in_transaction():
                await c.session.rollback()
            raise
        else:
            await c.session.commit()

    async def read_preview(**kwargs):
        assert c.session.commits == commits_before + 1
        assert kwargs["binding"].job_id == preview.job_id
        return shown

    async def check_modules(session, tenant_id):
        nonlocal access_checks, now
        assert session is platform and tenant_id == c.tenant
        access_checks += 1
        if access_checks == 2:
            assert c.sync.execute(select(c.prices.c.base_sell_price)).scalar_one() == amount
            if scenario == "denied_before_commit":
                raise SuiteDisabledError("Disabled during final authorization.")
            if scenario == "lease_lost":
                now += duration

    storage = SimpleNamespace(files=SimpleNamespace(session=platform), _read_published_preview=AsyncMock(side_effect=read_preview))
    confirmation = ConstructionWorkPriceImportConfirmation(imports=imports, repository=repository, storage=storage)
    identity = AsyncMock(return_value=c.actor)
    monkeypatch.setattr(worker, "ApiIdentityService", lambda session: SimpleNamespace(require_actor=identity))
    monkeypatch.setattr(worker, "_require_modules", check_modules)
    monkeypatch.setattr(worker, "build_work_price_import_confirmation", lambda **kwargs: confirmation)

    async def process():
        return await worker.run_work_price_apply_once(
            tenant_id=c.tenant, platform_session=platform, lease_owner="worker-test",
            lease_duration=duration, clock=lambda: now, scoped_transaction=local_scope, model=c.queue.model,
        )

    if scenario == "lease_lost":
        with pytest.raises(JobLeaseLostError):
            await process()
    else:
        assert await process() == (None if queued is None else queued.job_id)

    if queued is None:
        only_job = c.sync.execute(select(c.jobs)).mappings().one()
        assert only_job["id"] == preview.job_id and only_job["status"] == "QUEUED"
        identity.assert_not_awaited()
        storage._read_published_preview.assert_not_awaited()
        return

    job = c.sync.execute(select(c.jobs).where(c.jobs.c.id == queued.job_id)).mappings().one()
    assert job["resource_type"] == APPLY_RESOURCE_TYPE and job["attempts"] == 1
    snapshot = c.sync.execute(select(c.imports)).mappings().one()
    actual_prices = c.sync.execute(select(c.prices.c.base_sell_price)).scalars().all()

    if scenario == "ready":
        assert job["status"] == "READY" and job["progress"] == 100
        assert job["result_reference"] == f"{APPLY_RESOURCE_TYPE}:{preview.import_id}"
        assert snapshot["applied_at"] == c.now and snapshot["row_version"] == 3
        assert actual_prices == [amount]
        assert [event["trace_id"] for event in audits(c)] == [str(queued.job_id)]
        assert c.session.commits == commits_before + 2
    else:
        assert job["result_reference"] is None
        assert snapshot["applied_at"] is None and snapshot["row_version"] == 2
        assert actual_prices == ([Decimal("99")] if scenario == "stale" else [])
        assert len(audits(c)) == (1 if scenario == "stale" else 0)
        if scenario == "lease_lost":
            assert job["status"] == "RUNNING" and job["error_code"] is None
            assert c.session.commits == commits_before + 1
        else:
            assert job["status"] == "FAILED"
            code = "WORK_PRICE_IMPORT_PREVIEW_CHANGED" if scenario == "stale" else "WORK_PRICE_IMPORT_ACCESS_UNAVAILABLE"
            assert job["error_code"] == code
            assert c.session.commits == commits_before + 2
