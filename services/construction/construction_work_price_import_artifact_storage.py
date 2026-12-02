"""Private object storage for the source and generated preview of a work-price import."""
from datetime import datetime, timezone
import re
from uuid import UUID

from database.repositories.files import FileStorageObjectNotFoundError
from services.construction.construction_price_books import PriceBookNotFoundError, PriceBookOperationError
from services.construction.construction_work_price_import_artifact import (
    EncodedWorkPricePreview, WorkPricePreviewBinding, decode_work_price_preview,
)
from services.construction.construction_work_price_import_queue import _check_file
from services.construction.construction_work_price_import_source import (
    PREVIEW_FILE_ENTITY_TYPE, require_work_price_source_access, work_price_import_source_prefix,
)
from services.portfolio_storage import PortfolioStorageError

PREVIEW_MIME_TYPE = "application/json"
MAX_PREVIEW_BYTES = 32 * 1024 * 1024


class WorkPriceImportStorageError(PriceBookOperationError):
    pass


class ConstructionWorkPriceImportArtifactStorage:
    def __init__(self, *, files, storage, storage_provider_name):
        if storage_provider_name != "supabase":
            raise ValueError("Work-price import artifacts require the configured Platform Storage provider.")
        self.files, self.storage, self.storage_provider_name = files, storage, storage_provider_name

    async def _authorize(self, actor, binding):
        if (
            not isinstance(binding, WorkPricePreviewBinding)
            or (getattr(actor, "tenant_id", None), getattr(actor, "user_id", None))
               != (binding.tenant_id, binding.user_id)
        ):
            raise PriceBookNotFoundError("Work price import file scope is unavailable.")
        await require_work_price_source_access(
            actor=actor, book_id=binding.book_id, platform_session=self.files.session,
        )

    async def _download(self, *, path, size):
        try:
            content = await self.storage.download_private(storage_path=path, max_bytes=size)
        except PortfolioStorageError:
            raise WorkPriceImportStorageError("Private work-price import content is unavailable.") from None
        if not isinstance(content, bytes) or len(content) != size:
            raise WorkPriceImportStorageError("Private work-price import content size differs.")
        return content

    async def read_source(self, *, actor, binding):
        await self._authorize(actor, binding)
        try:
            file = await self.files.get_downloadable_file(
                tenant_id=binding.tenant_id, owner_user_id=binding.user_id, file_id=binding.source_file_id,
            )
        except FileStorageObjectNotFoundError:
            raise PriceBookNotFoundError("Work price import file is unavailable.") from None
        _check_file(file, actor=actor, book_id=binding.book_id, file_id=binding.source_file_id)
        if file.storage_provider != self.storage_provider_name:
            raise PriceBookNotFoundError("Work price import file is unavailable.")
        content = await self._download(path=file.storage_path, size=file.size_bytes)
        await self._authorize(actor, binding)
        return content

    def _verify_preview_file(self, file, *, binding, path, size):
        if (
            not isinstance(getattr(file, "id", None), UUID)
            or file.tenant_id != binding.tenant_id or file.owner_user_id != binding.user_id
            or file.entity_type != PREVIEW_FILE_ENTITY_TYPE or file.entity_id != binding.import_id
            or file.file_type != "json" or file.mime_type != PREVIEW_MIME_TYPE or file.size_bytes != size
            or file.storage_provider != self.storage_provider_name or file.storage_path != path
            or file.status != "ready" or file.visibility_scope != "private" or file.public_url is not None
            or file.antivirus_status not in ("clean", "not_scanned")
        ):
            raise WorkPriceImportStorageError("Stored work-price preview file differs.")

    async def _read_published_preview(self, *, binding, file_id, expected_sha256):
        """Load the already authorized private artifact in the caller's workflow."""
        if (
            not isinstance(binding, WorkPricePreviewBinding) or not isinstance(file_id, UUID)
            or not isinstance(expected_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
        ):
            raise WorkPriceImportStorageError("Work-price preview reference is invalid.")
        try:
            file = await self.files.get_downloadable_file(
                tenant_id=binding.tenant_id, owner_user_id=binding.user_id, file_id=file_id,
            )
        except FileStorageObjectNotFoundError:
            raise PriceBookNotFoundError("Work price import preview file is unavailable.") from None
        size = getattr(file, "size_bytes", None)
        metadata = getattr(file, "provider_metadata", None)
        if (
            getattr(file, "id", None) != file_id or type(size) is not int or not 1 <= size <= MAX_PREVIEW_BYTES
            or not isinstance(metadata, dict) or metadata.get("sha256") != expected_sha256
        ):
            raise WorkPriceImportStorageError("Stored work-price preview file differs.")
        prefix = work_price_import_source_prefix(tenant_id=binding.tenant_id, book_id=binding.book_id)
        path = f"{prefix}previews/{binding.import_id}/{expected_sha256}.json"
        self._verify_preview_file(file, binding=binding, path=path, size=size)
        content = await self._download(path=path, size=size)
        return decode_work_price_preview(content=content, expected_sha256=expected_sha256, binding=binding)

    async def write_preview(self, *, actor, binding, artifact):
        """Stage private bytes and return a Platform file ID. The caller owns commit."""
        await self._authorize(actor, binding)
        if (
            not isinstance(artifact, EncodedWorkPricePreview)
            or not isinstance(artifact.content, bytes) or not 1 <= len(artifact.content) <= MAX_PREVIEW_BYTES
        ):
            raise WorkPriceImportStorageError("Work-price preview exceeds artifact bounds.")
        decode_work_price_preview(
            content=artifact.content, expected_sha256=artifact.sha256_hex, binding=binding,
        )
        size = len(artifact.content)
        prefix = work_price_import_source_prefix(tenant_id=binding.tenant_id, book_id=binding.book_id)
        path = f"{prefix}previews/{binding.import_id}/{artifact.sha256_hex}.json"
        scope = dict(tenant_id=binding.tenant_id, owner_user_id=binding.user_id,
                     storage_provider=self.storage_provider_name, storage_path=path)
        existing = await self.files.get_owned_file_at_path(**scope)
        if existing is not None:
            self._verify_preview_file(existing, binding=binding, path=path, size=size)
            if await self._download(path=path, size=size) != artifact.content:
                raise WorkPriceImportStorageError("Stored work-price preview content differs.")
            await self._authorize(actor, binding)
            return existing.id

        try:
            await self.storage.upload(storage_path=path, content=artifact.content, mime_type=PREVIEW_MIME_TYPE)
        except PortfolioStorageError:
            # A retry can find the object from an attempt whose database transaction rolled back.
            if await self._download(path=path, size=size) != artifact.content:
                raise WorkPriceImportStorageError("Stored work-price preview content differs.") from None
        await self._authorize(actor, binding)
        pending = await self.files.create_pending_upload(
            **scope, entity_type=PREVIEW_FILE_ENTITY_TYPE, entity_id=binding.import_id,
            file_type="json", mime_type=PREVIEW_MIME_TYPE, size_bytes=size,
        )
        saved = await self.files.complete_upload(
            storage_object=pending, provider_metadata={"sha256": artifact.sha256_hex},
            completed_at=datetime.now(timezone.utc),
        )
        self._verify_preview_file(saved, binding=binding, path=path, size=size)
        return saved.id


def build_work_price_import_artifact_storage(*, platform_session):
    from services.files import build_file_service

    service = build_file_service(platform_session)
    return ConstructionWorkPriceImportArtifactStorage(
        files=service.repository, storage=service.storage, storage_provider_name=service.storage_provider_name,
    )
