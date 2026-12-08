from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from handlers.construction import construction_stage2_settings as shell
from handlers.construction import construction_work_catalog as handler
from test_construction_bot_stage2_settings import language_data, screen

from services.construction.construction_jobs import ConstructionJobStatus
from services.construction.construction_price_books import PriceBookState
from services.construction.construction_work_price_import import (
    WorkPriceImportPreview, WorkPriceImportPreviewRow, WorkPriceImportRow,
)
from services.construction.construction_work_price_import_artifact import (
    WorkPricePreviewBinding, encode_work_price_preview,
)
from services.construction.construction_api_client import (
    ConstructionApiClientError, ConstructionApiResult, PlatformApiClientSession,
)
from services.construction.construction_work_price_import_bot_api import WorkPriceImportBotApi
from services.construction.construction_work_price_import_source import SOURCE_FILE_ENTITY_TYPE, XLSX_MIME_TYPE


def reply(**data):
    return ConstructionApiResult(data, {}, "work-price-import-bot")


@pytest.fixture
def client():
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    http = SimpleNamespace(
        _request=AsyncMock(),
        company_profile_capabilities=AsyncMock(return_value=reply(
            tenant_id=str(session.tenant_id), storage_origin="https://storage.example",
        )),
    )
    home = {"can_edit_pricing_profiles": True}
    entry = SimpleNamespace(
        _presentation=AsyncMock(return_value=(session, home)),
        api=SimpleNamespace(construction=http),
    )
    transfer = SimpleNamespace(put=AsyncMock(), get=AsyncMock())
    binding = dict(telegram_user_id=123, tenant_id=session.tenant_id, expected_user_id=session.user_id)
    return SimpleNamespace(
        api=WorkPriceImportBotApi(entry, transfer=transfer), http=http, binding=binding,
        session=session, transfer=transfer, home=home,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["storage.example", "wrong.example"])
async def test_upload_uses_the_selected_price_book_and_verified_storage(client, host):
    book, file = uuid4(), uuid4()
    data = b"PK\x03\x04"
    client.http._request.side_effect = [
        reply(id=str(file), status="pending_upload", mime_type=XLSX_MIME_TYPE,
              size_bytes=len(data), expires_in=60,
              upload_url=f"https://{host}/storage/v1/object/upload/sign/private/source?token=test"),
        reply(id=str(file), status="ready", mime_type=XLSX_MIME_TYPE,
              size_bytes=len(data), antivirus_status="not_scanned", completed_at="2026-01-01T00:00:00Z"),
    ]
    options = dict(book_id=book, filename="prices.xlsx", content=data, **client.binding)
    if host == "wrong.example":
        with pytest.raises(ConstructionApiClientError) as error:
            await client.api.upload_source(**options)
        assert error.value.code == "invalid_storage_url"
        assert client.http._request.await_count == 1
        client.transfer.put.assert_not_awaited()
        return

    assert await client.api.upload_source(**options) == file
    reserve, complete = client.http._request.await_args_list
    assert reserve.args == ("POST", "files/upload-request")
    assert reserve.kwargs == dict(session=client.session, json_body={
        "object_type": SOURCE_FILE_ENTITY_TYPE, "entity_id": str(book),
        "filename": "prices.xlsx", "mime_type": XLSX_MIME_TYPE, "size_bytes": len(data),
    })
    assert complete.args == ("POST", f"files/{file}/complete")
    assert client.transfer.put.await_args.kwargs["content"] == data
    assert "session" not in client.transfer.put.await_args.kwargs


@pytest.mark.asyncio
async def test_preview_retry_keeps_exact_request_and_key(client):
    job, record, source, book, key = (uuid4() for _ in range(5))
    client.http._request.return_value = reply(job_id=str(job), import_id=str(record))
    for _ in range(2):
        result = await client.api.submit_preview(
            book_id=book, source_file_id=source, sheet_name=" Work prices ", key=key, **client.binding,
        )
        assert (result.job_id, result.import_id) == (job, record)
    first, second = client.http._request.await_args_list
    assert first == second
    assert first.args == ("POST", "construction/imports")
    assert first.kwargs == dict(session=client.session, idempotency_key=str(key), json_body={
        "price_book_id": str(book), "source_file_id": str(source), "sheet_name": " Work prices ",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["actor", "pricing"])
async def test_upload_rejects_stale_actor_or_permission_before_file_request(client, mismatch):
    if mismatch == "actor":
        client.binding["expected_user_id"] = uuid4()
    else:
        client.home["can_edit_pricing_profiles"] = False
    with pytest.raises(ConstructionApiClientError) as error:
        await client.api.upload_source(
            book_id=uuid4(), filename="prices.xlsx", content=b"PK\x03\x04", **client.binding,
        )
    assert error.value.status_code == 403
    client.http.company_profile_capabilities.assert_not_awaited()
    client.http._request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["queued", "ready", "wrong_import", "external_url"])
async def test_status_returns_only_a_matching_preview_file(client, kind):
    job, record, file = uuid4(), uuid4(), uuid4()
    data = dict(job_id=str(job), import_id=str(record), status="QUEUED", progress=0, error_code=None)
    if kind != "queued":
        data.update(status="READY", progress=100, result_url=f"/api/v1/files/{file}/download-url")
    if kind == "wrong_import":
        data["import_id"] = str(uuid4())
    if kind == "external_url":
        data["result_url"] = "https://storage.example" + data["result_url"]
    client.http._request.return_value = reply(**data)
    if kind in ("wrong_import", "external_url"):
        with pytest.raises(ConstructionApiClientError) as error:
            await client.api.preview_status(job_id=job, import_id=record, **client.binding)
        assert error.value.status_code == 502
    else:
        result, preview = await client.api.preview_status(job_id=job, import_id=record, **client.binding)
        assert result.job_id == job
        assert preview == (file if kind == "ready" else None)
    client.http._request.assert_awaited_once_with("GET", f"construction/jobs/{job}", session=client.session)


@pytest.fixture
def import_menu(screen, monkeypatch):
    c = screen
    c.book_id = uuid4()
    view = {
        "telegram_user_id": 123, "tenant_id": c.result["item"]["tenant_id"],
        "actor_user_id": c.result["actor_user_id"], "menu_id": 10,
        "nonce": uuid4().hex, "phase": "book", "language": "uk", "book_can_edit": True,
        "book": {"id": str(c.book_id), "name": "<April>"},
    }
    c.data[handler.VIEW] = view
    c.jobs = SimpleNamespace(
        upload_source=AsyncMock(return_value=uuid4()),
        submit_preview=AsyncMock(),
        preview_status=AsyncMock(), read_preview=AsyncMock(),
        submit_confirmation=AsyncMock(), apply_status=AsyncMock(),
    )
    monkeypatch.setattr(handler, "WorkPriceImportBotApi", lambda service: c.jobs)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    c.message = SimpleNamespace(
        from_user=c.callback.from_user, chat=c.callback.message.chat,
        answer=AsyncMock(return_value=SimpleNamespace(message_id=10)),
        document=SimpleNamespace(file_id="telegram-file", file_name="prices.xlsx", file_size=4),
    )
    c.bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="documents/test.xlsx", file_size=4)),
        download_file=AsyncMock(side_effect=lambda path, destination: destination.write(bytes((80, 75, 3, 4)))),
    )
    return c


async def import_action(c, action):
    c.callback.data = handler.cb(c.data[handler.VIEW], action)
    await handler.catalog_callback(c.callback, c.state, bot=c.bot)


@pytest.mark.asyncio
async def test_telegram_import_requests_preview_only_after_sheet_review(import_menu):
    c = import_menu
    await import_action(c, "book_import")
    assert c.data[handler.VIEW]["phase"] == "import_file"
    assert "&lt;April&gt;" in c.sent.await_args.kwargs["text"]

    await handler.import_document_message(c.message, c.state, bot=c.bot)
    assert c.data[handler.VIEW]["phase"] == "import_sheet"
    assert c.jobs.upload_source.await_args.kwargs["book_id"] == c.book_id
    c.jobs.submit_preview.assert_not_awaited()
    c.message.text = " Work prices "
    await handler.catalog_text_message(c.message, c.state, bot=c.bot)
    assert c.data[handler.VIEW]["phase"] == "import_review"
    c.jobs.submit_preview.assert_not_awaited()

    job_id, import_id = uuid4(), uuid4()
    c.jobs.submit_preview.side_effect = [
        ConstructionApiClientError(status_code=503, code="api_unavailable"),
        SimpleNamespace(job_id=job_id, import_id=import_id),
    ]
    await import_action(c, "import_submit")
    assert c.data[handler.VIEW]["phase"] == "import_review"
    await import_action(c, "import_submit")
    first, second = c.jobs.submit_preview.await_args_list
    assert first == second
    assert first.kwargs["sheet_name"] == " Work prices "
    assert first.kwargs["source_file_id"] == c.jobs.upload_source.return_value
    assert c.data[handler.VIEW]["phase"] == "import_job"

    await handler.catalog_callback(c.callback, c.state, bot=c.bot)
    assert c.jobs.submit_preview.await_count == 2
    c.jobs.preview_status.return_value = (
        SimpleNamespace(status=ConstructionJobStatus.READY, progress=100, error_code=None), uuid4(),
    )
    tenant, user = UUID(c.result["item"]["tenant_id"]), UUID(c.result["actor_user_id"])
    preview = sample_preview(c.book_id, tenant, user)
    c.jobs.read_preview.return_value = preview
    await import_action(c, "import_status")
    assert c.jobs.preview_status.await_args.kwargs["job_id"] == job_id
    assert c.jobs.preview_status.await_args.kwargs["import_id"] == import_id
    text = c.sent.await_args.kwargs["text"]
    assert "Попередній перегляд підготовлено" in text
    assert "Нові: 6" in text and "Дублікати: 1" in text and "Помилки одиниць: 1" in text
    assert "import_apply_open" not in str(c.sent.await_args.kwargs["reply_markup"])
    await import_action(c, "import_apply_open")
    c.jobs.submit_confirmation.assert_not_awaited()
    assert "№ 2 · Нові · 1.2500 EUR" in text and "№ 8" not in text
    assert c.jobs.read_preview.await_args.kwargs["source_file_id"] == c.jobs.upload_source.return_value
    await import_action(c, "import_next")
    assert "№ 8 · З помилками · Дублікати, Помилки одиниць" in c.sent.await_args.kwargs["text"]
    await import_action(c, "import_previous")
    assert "№ 2 · Нові · 1.2500 EUR" in c.sent.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["read_only", "wrong_extension", "oversized", "organization_changed"])
async def test_telegram_import_rejects_invalid_or_stale_document(import_menu, case):
    c = import_menu
    if case == "read_only":
        c.data[handler.VIEW]["book_can_edit"] = False
    await import_action(c, "book_import")
    if case == "wrong_extension":
        c.message.document.file_name = "prices.xls"
    if case == "oversized":
        c.message.document.file_size = handler.DOCUMENT_MAX_SIZE_BYTES + 1
    if case == "organization_changed":
        async def switch_during_download(path, destination):
            c.data[shell.CONTEXT]["tenant_id"] = str(uuid4())
            destination.write(bytes((80, 75, 3, 4)))
        c.bot.download_file.side_effect = switch_during_download

    await handler.import_document_message(c.message, c.state, bot=c.bot)
    c.jobs.upload_source.assert_not_awaited()
    if case != "organization_changed":
        c.bot.get_file.assert_not_awaited()


def sample_preview(book_id, tenant, user):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    book = PriceBookState(
        id=book_id, tenant_id=tenant, created_by=user, row_version=1, created_at=now, updated_at=now,
        name="April", currency="EUR", country_id=uuid4(), active=True,
        valid_from=date(2026, 1, 1), valid_until=date(2026, 12, 31),
    )
    rows = [
        WorkPriceImportPreviewRow(
            WorkPriceImportRow(number, uuid4(), "M2", Decimal("1.2500")), "CREATE", (), None,
        )
        for number in range(2, 8)
    ]
    rows.append(WorkPriceImportPreviewRow(
        WorkPriceImportRow(8, uuid4(), "M", Decimal("7")), "INVALID",
        ("DUPLICATE_WORK_ITEM", "UNIT_MISMATCH"), None,
    ))
    return WorkPriceImportPreview(book, tuple(rows))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "foreign_path", "wrong_digest", "wrong_sheet"])
async def test_preview_download_checks_server_digest_and_full_import_binding(client, case):
    tenant, user = client.session.tenant_id, client.session.user_id
    file_id, job_id, import_id, book_id, source_id = (uuid4() for _ in range(5))
    preview = sample_preview(book_id, tenant, user)
    binding = WorkPricePreviewBinding(
        job_id=job_id, import_id=import_id, tenant_id=tenant, user_id=user, book_id=book_id,
        source_file_id=source_id, sheet_name="Other sheet" if case == "wrong_sheet" else "Prices",
    )
    artifact = encode_work_price_preview(binding=binding, preview=preview)
    content = artifact.content + (b" " if case == "wrong_digest" else b"")
    path_book = uuid4() if case == "foreign_path" else book_id
    url = (
        "https://storage.example/storage/v1/object/sign/private/"
        f"organization/{tenant}/construction/price-books/{path_book}/imports/"
        f"previews/{import_id}/{artifact.sha256_hex}.json?token=test"
    )
    client.http._request.return_value = reply(
        id=str(file_id), download_url=url, mime_type="application/json",
        size_bytes=len(content), expires_in=60,
    )
    client.transfer.get.return_value = content
    args = dict(
        file_id=file_id, job_id=job_id, import_id=import_id, book_id=book_id,
        source_file_id=source_id, sheet_name="Prices", **client.binding,
    )
    if case == "ok":
        result = await client.api.read_preview(**args)
        assert result == preview and str(result.rows[0].row.amount) == "1.2500"
    else:
        with pytest.raises(ConstructionApiClientError) as error:
            await client.api.read_preview(**args)
        assert error.value.status_code == 502
    client.http._request.assert_awaited_once_with("GET", f"files/{file_id}/download-url", session=client.session)
    if case == "foreign_path":
        client.transfer.get.assert_not_awaited()
    else:
        assert client.transfer.get.await_args.kwargs["size"] == len(content)


@pytest.mark.asyncio
async def test_apply_confirmation_posts_literal_true_and_reuses_its_own_key(client):
    record, preview, apply_job, key = (uuid4() for _ in range(4))
    client.http._request.return_value = reply(job_id=str(apply_job), import_id=str(record))
    for _ in range(2):
        result = await client.api.submit_confirmation(
            import_id=record, preview_job_id=preview, key=key, **client.binding,
        )
        assert result.job_id == apply_job
    expected = dict(
        session=client.session, json_body={"import_id": str(record), "confirm": True},
        idempotency_key=str(key),
    )
    for call in client.http._request.await_args_list:
        assert call.args == ("POST", "construction/imports") and call.kwargs == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["applied", "queued", "missing_time", "preview_file", "naive_time"])
async def test_apply_status_requires_a_completed_write_receipt(client, kind):
    job, record = uuid4(), uuid4()
    data = dict(job_id=str(job), import_id=str(record), status="QUEUED", progress=0, error_code=None)
    if kind != "queued":
        data.update(status="READY", progress=100)
    if kind in ("applied", "naive_time"):
        data["applied_at"] = "2026-01-01T00:00:00" + ("Z" if kind == "applied" else "")
    if kind == "preview_file":
        data["result_url"] = f"/api/v1/files/{uuid4()}/download-url"
    client.http._request.return_value = reply(**data)
    if kind in ("applied", "queued"):
        result = await client.api.apply_status(job_id=job, import_id=record, **client.binding)
        assert (result.applied_at is not None) == (kind == "applied")
    else:
        with pytest.raises(ConstructionApiClientError) as error:
            await client.api.apply_status(job_id=job, import_id=record, **client.binding)
        assert error.value.status_code == 502


@pytest.mark.asyncio
async def test_telegram_requires_confirmation_and_checks_the_apply_job(import_menu):
    c = import_menu
    job, record, apply_job, source_file = (uuid4() for _ in range(4))
    view = c.data[handler.VIEW]
    view.update(phase="import_job", import_job_id=str(job), import_id=str(record),
                import_source=str(source_file), import_sheet="Prices")
    tenant, user = UUID(view["tenant_id"]), UUID(view["actor_user_id"])
    preview = sample_preview(c.book_id, tenant, user)
    c.jobs.read_preview.return_value = WorkPriceImportPreview(preview.book, preview.rows[:-1])
    c.jobs.preview_status.return_value = (
        SimpleNamespace(status=ConstructionJobStatus.READY, progress=100, error_code=None), uuid4(),
    )

    await import_action(c, "import_apply_submit")
    await import_action(c, "import_status")
    await import_action(c, "import_apply_open")
    assert c.data[handler.VIEW]["phase"] == "import_apply_review"
    await import_action(c, "import_apply_cancel")
    assert c.data[handler.VIEW]["phase"] == "import_job"
    c.jobs.submit_confirmation.assert_not_awaited()

    await import_action(c, "import_apply_open")
    c.jobs.submit_confirmation.side_effect = [
        ConstructionApiClientError(status_code=503, code="api_unavailable"),
        SimpleNamespace(job_id=apply_job, import_id=record),
    ]
    await import_action(c, "import_apply_submit")
    assert c.data[handler.VIEW]["phase"] == "import_apply_review"
    await import_action(c, "import_apply_submit")
    first, second = c.jobs.submit_confirmation.await_args_list
    assert first == second
    assert first.kwargs["import_id"] == record and first.kwargs["preview_job_id"] == job
    assert "Ціни з імпорту застосовано." not in c.sent.await_args.kwargs["text"]
    await handler.catalog_callback(c.callback, c.state, bot=c.bot)
    assert c.jobs.submit_confirmation.await_count == 2

    c.jobs.apply_status.return_value = SimpleNamespace(
        status=ConstructionJobStatus.READY, progress=100, error_code=None,
    )
    await import_action(c, "import_apply_status")
    assert c.jobs.apply_status.await_args.kwargs["job_id"] == apply_job
    assert "Ціни з імпорту застосовано." in c.sent.await_args.kwargs["text"]
