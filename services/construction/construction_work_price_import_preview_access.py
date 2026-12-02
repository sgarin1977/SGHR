"""Authorize an attached CON-030 preview through the Platform download flow."""
import re
from uuid import UUID

from database.construction_session import construction_transaction
from database.repositories.construction.construction_work_price_imports import ConstructionWorkPriceImportRepository
from database.repositories.files import FileStorageObjectNotFoundError
from services.construction.construction_jobs import ConstructionJobType
from services.construction.construction_price_books import READ
from services.construction.construction_work_price_import_artifact_storage import MAX_PREVIEW_BYTES, PREVIEW_MIME_TYPE
from services.construction.construction_work_price_import_queue import RESOURCE_TYPE
from services.construction.construction_work_price_import_source import PREVIEW_FILE_ENTITY_TYPE, work_price_import_source_prefix
from services.construction.construction_work_prices import build_construction_work_price_service
from services.module_access import build_tenant_module_access_service, build_tenant_suite_access_service


async def require_work_price_preview_download(*, actor, tenant_id, user_id, file_id, file, platform_session, provider):
    import_id = getattr(file, "entity_id", None)
    if (
        getattr(actor, "status", None) != "active"
        or getattr(actor, "tenant_id", None) != tenant_id or getattr(actor, "user_id", None) != user_id
        or any(not isinstance(value, UUID) for value in (tenant_id, user_id, file_id, import_id))
        or getattr(file, "id", None) != file_id or file.tenant_id != tenant_id or file.owner_user_id != user_id
        or file.entity_type != PREVIEW_FILE_ENTITY_TYPE or file.file_type != "json"
        or file.mime_type != PREVIEW_MIME_TYPE or file.visibility_scope != "private" or file.public_url is not None
        or file.status != "ready" or file.antivirus_status not in ("clean", "not_scanned")
        or file.storage_provider != provider or provider != "supabase"
        or type(file.size_bytes) is not int or not 1 <= file.size_bytes <= MAX_PREVIEW_BYTES
    ):
        raise FileStorageObjectNotFoundError("Work price import preview is unavailable.")

    await build_tenant_suite_access_service(platform_session).require_enabled(
        tenant_id=tenant_id, suite_code="construction",
    )
    await build_tenant_module_access_service(platform_session).require_enabled(
        tenant_id=tenant_id, module_code="construction.core",
    )
    async with construction_transaction(tenant_id=tenant_id) as session:
        prices = build_construction_work_price_service(session=session)
        async with prices._operation(actor, READ) as transaction:
            published = await ConstructionWorkPriceImportRepository(session).get_ready_preview_file(
                import_id=import_id, file_id=file_id, tenant_id=tenant_id, user_id=user_id,
                job_type=ConstructionJobType.BULK_IMPORT.value, resource_type=RESOURCE_TYPE,
            )
            await prices._authorize(actor, READ, transaction)
        if published is None or published["result_reference"] != f"{RESOURCE_TYPE}:{import_id}":
            raise FileStorageObjectNotFoundError("Work price import preview is unavailable.")
        book_id, digest = published["price_book_id"], published["preview_sha256"]
        if (
            not isinstance(book_id, UUID) or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or not isinstance(file.provider_metadata, dict) or file.provider_metadata.get("sha256") != digest
        ):
            raise FileStorageObjectNotFoundError("Work price import preview is unavailable.")
        prefix = work_price_import_source_prefix(tenant_id=tenant_id, book_id=book_id)
        if file.storage_path != f"{prefix}previews/{import_id}/{digest}.json":
            raise FileStorageObjectNotFoundError("Work price import preview is unavailable.")
