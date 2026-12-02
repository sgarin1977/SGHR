"""CON-030 private source uploads through the existing Platform file service."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.schemas import FileUploadRequest
from services import files
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_work_price_import_source import (
    SOURCE_FILE_ENTITY_TYPE, XLSX_MIME_TYPE, is_work_price_import_source_path,
)


@pytest.fixture
def uploads(monkeypatch):
    actor = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4(), status="active")
    session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    repository = SimpleNamespace(
        session=session, create_pending_upload=AsyncMock(), get_pending_upload_for_update=AsyncMock(),
        complete_upload=AsyncMock(), get_downloadable_file=AsyncMock(),
    )
    storage = SimpleNamespace(
        create_signed_upload_url=AsyncMock(return_value="https://storage.example/upload"),
        create_signed_download_url=AsyncMock(return_value="https://storage.example/download"),
        inspect_object=AsyncMock(return_value=SimpleNamespace(
            exists=True, size_bytes=1024, mime_type=XLSX_MIME_TYPE, provider_metadata={},
        )),
    )
    authority = AsyncMock()
    monkeypatch.setattr(files, "require_work_price_source_access", authority)
    c = SimpleNamespace(
        actor=actor, book_id=uuid4(), file_id=uuid4(), repository=repository, storage=storage,
        authority=authority, session=session,
    )

    async def reserve(**kwargs):
        record = SimpleNamespace(**kwargs, id=c.file_id, status="pending_upload", visibility_scope="private",
                                 public_url=None, antivirus_status="pending")
        c.record = record
        repository.get_pending_upload_for_update.return_value = record
        return record

    async def complete(*, storage_object, provider_metadata, completed_at):
        storage_object.status = "ready"
        storage_object.antivirus_status = "not_scanned"
        storage_object.completed_at = completed_at
        repository.get_downloadable_file.return_value = storage_object
        return storage_object

    repository.create_pending_upload.side_effect = reserve
    repository.complete_upload.side_effect = complete
    c.service = files.FileService(repository=repository, storage=storage, storage_provider_name="supabase")
    return c


async def reserve(c):
    payload = FileUploadRequest(
        object_type=SOURCE_FILE_ENTITY_TYPE, entity_id=c.book_id, filename="work prices.xlsx",
        mime_type=XLSX_MIME_TYPE, size_bytes=1024,
    )
    return await c.service.create_upload_request(
        tenant_id=c.actor.tenant_id, owner_user_id=c.actor.user_id, actor=c.actor, **payload.model_dump(),
    )


async def finish(c):
    return await c.service.complete_upload(
        tenant_id=c.actor.tenant_id, owner_user_id=c.actor.user_id, actor=c.actor, file_id=c.file_id,
    )


@pytest.mark.asyncio
async def test_shared_file_service_reserves_completes_and_signs_private_xlsx(uploads):
    c = uploads
    ticket = await reserve(c)
    assert ticket.id == c.file_id and ticket.status == "pending_upload"
    assert c.authority.await_count == 2
    assert c.record.entity_id == c.book_id and c.record.mime_type == XLSX_MIME_TYPE
    assert is_work_price_import_source_path(
        tenant_id=c.actor.tenant_id, book_id=c.book_id, storage_path=c.record.storage_path,
    )
    completed = await finish(c)
    assert completed.id == c.file_id and completed.status == "ready"
    assert c.authority.await_count == 4
    download = await c.service.create_download_url(
        tenant_id=c.actor.tenant_id, owner_user_id=c.actor.user_id, actor=c.actor, file_id=c.file_id,
    )
    assert download.id == c.file_id and c.authority.await_count == 5
    assert c.session.commit.await_count == 2


@pytest.mark.parametrize(("object_type", "filename", "mime_type"), [
    ("document", "prices.xlsx", XLSX_MIME_TYPE),
    (SOURCE_FILE_ENTITY_TYPE, "bad.pdf", "application/pdf"),
])
def test_xlsx_allowed_only_for_the_work_price_source(object_type, filename, mime_type):
    with pytest.raises(files.FileUploadValidationError):
        files.validate_file_upload(
            object_type=object_type, filename=filename, mime_type=mime_type, size_bytes=1024,
        )


@pytest.mark.asyncio
async def test_missing_pricing_authority_denies_before_file_reservation(uploads):
    c = uploads
    c.authority.side_effect = ConstructionPermissionDeniedError()
    with pytest.raises(ConstructionPermissionDeniedError):
        await reserve(c)
    c.repository.create_pending_upload.assert_not_awaited()
    c.storage.create_signed_upload_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_authority_is_rechecked_after_storage_inspection(uploads):
    c = uploads
    await reserve(c)
    c.authority.reset_mock()
    c.authority.side_effect = [None, ConstructionPermissionDeniedError()]
    with pytest.raises(ConstructionPermissionDeniedError):
        await finish(c)
    c.storage.inspect_object.assert_awaited_once()
    c.repository.complete_upload.assert_not_awaited()
    c.session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_unrelated_object_path_is_rejected_before_storage(uploads):
    c = uploads
    await reserve(c)
    c.record.storage_path = "organization/unrelated.xlsx"
    with pytest.raises(files.FileStorageObjectNotFoundError):
        await finish(c)
    c.storage.inspect_object.assert_not_awaited()
