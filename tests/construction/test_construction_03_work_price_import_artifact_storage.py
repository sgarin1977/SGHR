"""Private CON-030 artifacts with local data and a mocked Storage provider."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from database.repositories.files import FileStorageObjectNotFoundError
from services import files
from services.construction import construction_work_price_import_artifact_storage as artifacts
from services.construction.construction_work_price_import import WorkPriceImportRow
from services.construction.construction_work_price_import_artifact import encode_work_price_preview
from services.construction.construction_work_price_import_source import (
    PREVIEW_FILE_ENTITY_TYPE, SOURCE_FILE_ENTITY_TYPE, XLSX_MIME_TYPE, work_price_import_source_prefix,
)
from services.portfolio_storage import PortfolioStorageError, SupabasePortfolioStorage
from test_construction_02_tax_profiles import case
from test_construction_03_price_books import books
from test_construction_03_work_price_import_artifact import binding_for
from test_construction_03_work_price_import_service import imports, preview
from test_construction_03_work_prices import create_book, work_prices


@pytest.fixture
def private_files(monkeypatch):
    repository = SimpleNamespace(
        session=SimpleNamespace(), get_owned_file_at_path=AsyncMock(return_value=None),
        create_pending_upload=AsyncMock(), complete_upload=AsyncMock(),
        get_downloadable_file=AsyncMock(),
    )
    storage = SimpleNamespace(upload=AsyncMock(), download_private=AsyncMock())
    authority = AsyncMock()
    monkeypatch.setattr(artifacts, "require_work_price_source_access", authority)

    async def reserve(**metadata):
        return SimpleNamespace(**metadata, id=uuid4(), status="pending_upload",
                               visibility_scope="private", public_url=None, antivirus_status="pending")

    async def complete(*, storage_object, **metadata):
        storage_object.status = "ready"
        storage_object.antivirus_status = "not_scanned"
        return storage_object

    repository.create_pending_upload.side_effect = reserve
    repository.complete_upload.side_effect = complete
    adapter = artifacts.ConstructionWorkPriceImportArtifactStorage(
        files=repository, storage=storage, storage_provider_name="supabase",
    )
    return SimpleNamespace(repository=repository, storage=storage, authority=authority, adapter=adapter)


def source_file(c, binding, **overrides):
    prefix = work_price_import_source_prefix(tenant_id=c.tenant, book_id=binding.book_id)
    values = dict(
        id=binding.source_file_id, tenant_id=c.tenant, owner_user_id=c.user,
        entity_type=SOURCE_FILE_ENTITY_TYPE, entity_id=binding.book_id, file_type="xlsx",
        mime_type=XLSX_MIME_TYPE, status="ready", visibility_scope="private", public_url=None,
        antivirus_status="clean", size_bytes=4, storage_path=prefix + f"{uuid4()}.xlsx",
        storage_provider="supabase",
    )
    return SimpleNamespace(**(values | overrides))


@pytest.mark.asyncio
async def test_private_source_matches_file_metadata_before_and_after_read(imports, private_files):
    c, io = imports, private_files
    book = await create_book(c)
    binding = binding_for(c, book)
    file = source_file(c, binding)
    io.repository.get_downloadable_file.return_value = file
    io.storage.download_private.return_value = b"xlsx"
    assert await io.adapter.read_source(actor=c.actor, binding=binding) == b"xlsx"
    io.storage.download_private.assert_awaited_once_with(storage_path=file.storage_path, max_bytes=4)
    assert io.authority.await_count == 2

    io.storage.download_private.reset_mock()
    io.repository.get_downloadable_file.return_value = source_file(c, binding, tenant_id=uuid4())
    with pytest.raises(artifacts.PriceBookNotFoundError):
        await io.adapter.read_source(actor=c.actor, binding=binding)
    io.storage.download_private.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_is_reused_from_private_storage_without_overwrite(imports, private_files):
    c, io = imports, private_files
    book = await create_book(c)
    binding = binding_for(c, book)
    shown = await preview(c, book.id, (WorkPriceImportRow(2, c.item, "M2", Decimal("1.23")),))
    artifact = encode_work_price_preview(binding=binding, preview=shown)

    # Simulate an object already uploaded by an attempt whose metadata was rolled back.
    io.storage.upload.side_effect = PortfolioStorageError("object exists")
    io.storage.download_private.return_value = artifact.content
    file_id = await io.adapter.write_preview(actor=c.actor, binding=binding, artifact=artifact)
    metadata = io.repository.complete_upload.await_args.kwargs
    file = metadata["storage_object"]
    assert file.id == file_id and file.entity_type == PREVIEW_FILE_ENTITY_TYPE
    assert file.visibility_scope == "private" and file.entity_id == binding.import_id
    assert file.storage_path.endswith(f"/previews/{binding.import_id}/{artifact.sha256_hex}.json")
    assert metadata["provider_metadata"] == {"sha256": artifact.sha256_hex}

    io.repository.get_owned_file_at_path.return_value = file
    assert await io.adapter.write_preview(actor=c.actor, binding=binding, artifact=artifact) == file_id
    io.storage.upload.assert_awaited_once()
    io.repository.create_pending_upload.assert_awaited_once()

    io.storage.download_private.return_value = b"x" * len(artifact.content)
    with pytest.raises(artifacts.WorkPriceImportStorageError, match="content differs"):
        await io.adapter.write_preview(actor=c.actor, binding=binding, artifact=artifact)
    io.repository.create_pending_upload.assert_awaited_once()


@pytest.mark.asyncio
async def test_generated_preview_is_not_exposed_by_generic_file_download(private_files):
    io = private_files
    io.repository.get_downloadable_file.return_value = SimpleNamespace(entity_type=PREVIEW_FILE_ENTITY_TYPE)
    storage = SimpleNamespace(create_signed_download_url=AsyncMock())
    service = files.FileService(repository=io.repository, storage=storage, storage_provider_name="supabase")
    with pytest.raises(FileStorageObjectNotFoundError):
        await service.create_download_url(tenant_id=uuid4(), owner_user_id=uuid4(), file_id=uuid4())
    storage.create_signed_download_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_supabase_download_is_authenticated_bounded_and_never_follows_redirects():
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/redirect"):
            return httpx.Response(302, headers={"Location": "https://other.example/file"})
        return httpx.Response(200, content=b"test")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        storage = SupabasePortfolioStorage(
            base_url="https://storage.example", service_role_key="test-key", bucket="private", client=client,
        )
        assert await storage.download_private(storage_path="a/b", max_bytes=4) == b"test"
        with pytest.raises(PortfolioStorageError, match="size limit"):
            await storage.download_private(storage_path="a/b", max_bytes=3)
        with pytest.raises(PortfolioStorageError, match="download failed"):
            await storage.download_private(storage_path="redirect", max_bytes=4)
    assert len(requests) == 3
    assert requests[0].url.path == "/storage/v1/object/authenticated/private/a/b"
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert all(request.url.host == "storage.example" for request in requests)
