"""Local HTTP integration for the CON-030 submission and status routes."""
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import Depends
import httpx
import pytest
from sqlalchemy import insert, select

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_file_service, get_tenant_module_access_service, get_tenant_suite_access_service,
)
from api.routes import construction_work_price_imports as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from services.construction import construction_work_price_import_preview_access as preview_access
from services.construction.construction_work_price_import_queue import APPLY_RESOURCE_TYPE, RESOURCE_TYPE
from services.construction.construction_work_price_import_source import PREVIEW_FILE_ENTITY_TYPE, work_price_import_source_prefix
from services.files import FileService
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books
from test_construction_03_work_price_import_queue import import_queue, ready_file
from test_construction_03_work_prices import create_book, work_prices

PREFIX = "/api/v1/construction"


@pytest.fixture
def import_http(import_queue):
    c = import_queue

    async def session():
        begin(c)
        try:
            yield c.session
        finally:
            if c.sync.in_transaction():
                c.sync.rollback()

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.price_service.resolver.resolve(actor=c.actor)

    c.app = create_app()
    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_work_price_import_queue: lambda: c.import_queue,
        get_api_request_rate_limit_service: lambda: SimpleNamespace(ensure_authenticated_user_allowed=AsyncMock()),
        get_tenant_suite_access_service: lambda: SimpleNamespace(require_enabled=AsyncMock()),
        get_tenant_module_access_service: lambda: SimpleNamespace(require_enabled=AsyncMock()),
    })
    return c


async def call(c, method, path, *, body=None, key=None, params=None):
    headers = {"X-Request-ID": "work-price-import-http"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(method, PREFIX + path, json=body, headers=headers, params=params)


async def prepare(c):
    book = await create_book(c)
    ready_file(c, book)
    return {"price_book_id": str(book.id), "source_file_id": str(c.source_file_id), "sheet_name": "Prices"}


@pytest.mark.asyncio
async def test_submit_replay_and_poll_job_without_internal_fields(import_http):
    c = import_http
    body = await prepare(c)
    created = await call(c, "POST", "/imports", body=body, key="one-upload")
    assert created.status_code == 202, created.text
    assert created.headers["cache-control"] == "private, no-store"
    queued = created.json()["data"]
    assert set(queued) == {"job_id", "import_id"}
    replay = await call(c, "POST", "/imports", body=body, key="one-upload")
    assert replay.status_code == 202 and replay.json()["data"] == queued
    conflict = await call(c, "POST", "/imports", body=body | {"sheet_name": "Another"}, key="one-upload")
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    path = f"/jobs/{queued['job_id']}"
    polled = await call(c, "GET", path)
    assert polled.status_code == 200, polled.text
    assert polled.headers["cache-control"] == "private, no-store"
    assert polled.json()["data"] == queued | {"status": "QUEUED", "progress": 0, "error_code": None}
    assert (await call(c, "GET", path, params={"tenant_id": str(c.tenant)})).status_code == 422

    c.sync.execute(c.jobs.update().values(
        status="FAILED", progress=20, error_code="internal provider path", result_reference="private storage path",
    ))
    c.sync.commit()
    failed = await call(c, "GET", path)
    assert failed.status_code == 200, failed.text
    assert failed.json()["data"] == queued | {
        "status": "FAILED", "progress": 20, "error_code": "WORK_PRICE_PREVIEW_UNAVAILABLE",
    }
    assert len(c.sync.execute(select(c.jobs)).all()) == len(c.sync.execute(select(c.imports)).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["tenant_id", "user_id", "resource_type", "resource_id"])
async def test_other_jobs_are_hidden_even_with_a_valid_uuid(import_http, field):
    c = import_http
    body = await prepare(c)
    created = await call(c, "POST", "/imports", body=body, key="one-upload")
    assert created.status_code == 202, created.text
    value = {"tenant_id": c.foreign, "resource_type": "other_import"}.get(field, uuid4())
    if field == "user_id":
        c.sync.execute(insert(c.imports.metadata.tables["users"]), {"id": value})
    job_id = UUID(created.json()["data"]["job_id"])
    c.sync.execute(c.jobs.update().where(c.jobs.c.id == job_id).values({field: value}))
    c.sync.commit()
    unavailable = await call(c, "GET", f"/jobs/{job_id}")
    assert unavailable.status_code == 404, unavailable.text


@pytest.mark.asyncio
async def test_invalid_submission_and_revoked_membership(import_http):
    c = import_http
    body = await prepare(c)
    assert (await call(c, "POST", "/imports", body=body)).status_code == 422
    assert (await call(c, "POST", "/imports", body=body | {"tenant_id": str(c.tenant)}, key="client")).status_code == 422
    assert c.sync.execute(select(c.jobs)).all() == []
    c.sync.rollback()
    created = await call(c, "POST", "/imports", body=body, key="client")
    assert created.status_code == 202, created.text
    c.membership = False
    assert (await call(c, "GET", f"/jobs/{created.json()['data']['job_id']}")).status_code == 403
    assert (await call(c, "POST", "/imports", body=body, key="client")).status_code == 403



@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ready", "queued", "unattached", "wrong_path", "revoked", "revoked_during_sign"])
async def test_preview_download_checks_ready_binding_and_fresh_authority(import_http, monkeypatch, scenario):
    c = import_http
    body = await prepare(c)
    created = await call(c, "POST", "/imports", body=body, key="download")
    assert created.status_code == 202, created.text
    identifiers = created.json()["data"]
    import_id, job_id = UUID(identifiers["import_id"]), UUID(identifiers["job_id"])
    book_id, file_id = UUID(body["price_book_id"]), uuid4()
    prefix = work_price_import_source_prefix(tenant_id=c.tenant, book_id=book_id)
    digest = "a" * 64
    expected_path = f"{prefix}previews/{import_id}/{digest}.json"
    file = SimpleNamespace(
        id=file_id, tenant_id=c.tenant, owner_user_id=c.user, entity_id=import_id,
        entity_type=PREVIEW_FILE_ENTITY_TYPE, file_type="json", mime_type="application/json",
        visibility_scope="private", public_url=None, status="ready", antivirus_status="clean",
        storage_provider="supabase", size_bytes=150, provider_metadata={"sha256": digest},
        storage_path="wrong/private/object.json" if scenario == "wrong_path" else expected_path,
    )
    c.sync.execute(insert(c.imports.metadata.tables["file_storage_objects"]), {"id": file_id})
    if scenario != "unattached":
        c.sync.execute(c.imports.update().where(c.imports.c.id == import_id).values(
            preview_file_id=file_id, preview_sha256=digest, row_version=2,
        ))
    published = scenario not in {"queued", "unattached"}
    if published:
        c.sync.execute(c.jobs.update().where(c.jobs.c.id == job_id).values(
            status="READY", progress=100, result_reference=f"{RESOURCE_TYPE}:{import_id}",
        ))
    c.sync.commit()

    @asynccontextmanager
    async def construction_scope(*, tenant_id):
        assert tenant_id == c.tenant
        begin(c)
        try:
            yield c.session
        finally:
            if c.sync.in_transaction():
                c.sync.rollback()

    signed = "https://storage.example/authorized-preview"

    async def sign(**kwargs):
        if scenario == "revoked_during_sign":
            c.membership = False
        return signed

    provider = SimpleNamespace(create_signed_download_url=AsyncMock(side_effect=sign))
    repository = SimpleNamespace(session=object(), get_downloadable_file=AsyncMock(return_value=file))
    file_service = FileService(repository=repository, storage=provider, storage_provider_name="supabase")
    c.app.dependency_overrides[get_file_service] = lambda: file_service
    monkeypatch.setattr(preview_access, "construction_transaction", construction_scope)
    monkeypatch.setattr(preview_access, "build_construction_work_price_service", lambda *, session: c.price_service)
    monkeypatch.setattr(preview_access, "build_tenant_module_access_service", lambda session: SimpleNamespace(require_enabled=AsyncMock()))
    monkeypatch.setattr(preview_access, "build_tenant_suite_access_service", lambda session: SimpleNamespace(require_enabled=AsyncMock()))

    status = await call(c, "GET", f"/jobs/{job_id}")
    assert status.status_code == 200, status.text
    path = f"/api/v1/files/{file_id}/download-url"
    if published:
        assert status.json()["data"]["result_url"] == path
    else:
        assert "result_url" not in status.json()["data"]
    provider.create_signed_download_url.assert_not_awaited()

    if scenario == "revoked":
        c.membership = False
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        download = await client.get(path)
    if scenario == "ready":
        assert download.status_code == 200, download.text
        assert download.headers["cache-control"] == "private, no-store"
        assert download.json()["data"]["download_url"] == signed
        provider.create_signed_download_url.assert_awaited_once()
        assert provider.create_signed_download_url.await_args.kwargs["storage_path"] == expected_path
    else:
        expected_status = 403 if scenario in {"revoked", "revoked_during_sign"} else 404
        assert download.status_code == expected_status, download.text
        assert signed not in download.text
        if scenario == "revoked_during_sign":
            provider.create_signed_download_url.assert_awaited_once()
        else:
            provider.create_signed_download_url.assert_not_awaited()



@pytest.mark.asyncio
async def test_confirmation_queues_a_separate_job_only_after_preview(import_http, monkeypatch):
    c = import_http
    c.imports.c.applied_at.type = LocalUTC()
    monkeypatch.setattr(c.import_queue.repository, "table", c.imports)
    body = await prepare(c)
    submitted = await call(c, "POST", "/imports", body=body, key="preview")
    assert submitted.status_code == 202, submitted.text
    preview = submitted.json()["data"]
    import_id = UUID(preview["import_id"])
    preview_job_id = UUID(preview["job_id"])
    confirmation = {"import_id": str(import_id), "confirm": True}

    for invalid in (
        {"import_id": str(import_id), "confirm": False},
        {"import_id": str(import_id), "confirm": 1},
        confirmation | {"source_file_id": body["source_file_id"]},
    ):
        denied = await call(c, "POST", "/imports", body=invalid, key="confirm")
        assert denied.status_code == 422, denied.text
    unready = await call(c, "POST", "/imports", body=confirmation, key="confirm")
    assert unready.status_code == 409, unready.text
    assert unready.json()["error"]["code"] == "WORK_PRICE_IMPORT_NOT_READY"
    assert len(c.sync.execute(select(c.jobs)).all()) == 1

    file_id = uuid4()
    c.sync.execute(insert(c.imports.metadata.tables["file_storage_objects"]), {"id": file_id})
    c.sync.execute(c.imports.update().where(c.imports.c.id == import_id).values(
        preview_file_id=file_id, preview_sha256="a" * 64, row_version=2,
    ))
    c.sync.execute(c.jobs.update().where(c.jobs.c.id == preview_job_id).values(
        status="READY", progress=100, result_reference=f"{RESOURCE_TYPE}:{import_id}",
    ))
    c.sync.commit()

    reused = await call(c, "POST", "/imports", body=confirmation, key="preview")
    assert reused.status_code == 409, reused.text
    assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    queued = await call(c, "POST", "/imports", body=confirmation, key="confirm")
    assert queued.status_code == 202, queued.text
    apply_job = queued.json()["data"]
    assert apply_job["import_id"] == str(import_id) and apply_job["job_id"] != preview["job_id"]
    replay = await call(c, "POST", "/imports", body=confirmation, key="confirm")
    assert replay.status_code == 202 and replay.json()["data"] == apply_job
    reverse_reuse = await call(c, "POST", "/imports", body=body, key="confirm")
    assert reverse_reuse.status_code == 409 and reverse_reuse.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    unknown = await call(c, "POST", "/imports", body=confirmation | {"import_id": str(uuid4())}, key="unknown")
    assert unknown.status_code == 404, unknown.text

    path = f"/jobs/{apply_job['job_id']}"
    status = await call(c, "GET", path)
    assert status.status_code == 200, status.text
    assert status.json()["data"] == apply_job | {"status": "QUEUED", "progress": 0, "error_code": None}
    assert c.sync.execute(select(c.prices)).all() == []
    assert len(c.sync.execute(select(c.jobs)).all()) == 2
    assert c.sync.execute(select(c.imports.c.applied_at)).scalar_one() is None

    c.sync.execute(c.imports.update().where(c.imports.c.id == import_id).values(
        applied_at=c.now, updated_at=c.now, row_version=3,
    ))
    c.sync.execute(c.jobs.update().where(c.jobs.c.id == UUID(apply_job["job_id"])).values(
        status="READY", progress=100, result_reference=f"{APPLY_RESOURCE_TYPE}:{import_id}",
    ))
    c.sync.commit()
    finished = await call(c, "GET", path)
    assert finished.status_code == 200, finished.text
    data = finished.json()["data"]
    assert data["status"] == "READY" and data["progress"] == 100
    assert datetime.fromisoformat(data["applied_at"]) == c.now
    assert "result_url" not in data
