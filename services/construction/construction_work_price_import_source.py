"""Private source-file scope for a work-price import."""
from uuid import UUID

from services.construction.construction_permissions import ConstructionPermissionDeniedError

SOURCE_FILE_ENTITY_TYPE = "construction_work_price_import_source"
PREVIEW_FILE_ENTITY_TYPE = "construction_work_price_import_preview"
XLSX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def work_price_import_source_prefix(*, tenant_id, book_id):
    return f"organization/{tenant_id}/construction/price-books/{book_id}/imports/"


def is_work_price_import_source_path(*, tenant_id, book_id, storage_path):
    prefix = work_price_import_source_prefix(tenant_id=tenant_id, book_id=book_id)
    if not isinstance(storage_path, str) or not storage_path.startswith(prefix):
        return False
    filename = storage_path.removeprefix(prefix)
    try:
        storage_id = UUID(filename.removesuffix(".xlsx"))
    except ValueError:
        return False
    return filename == f"{storage_id}.xlsx"


async def require_work_price_source_access(*, actor, book_id, platform_session):
    if (
        getattr(actor, "status", None) != "active"
        or not isinstance(getattr(actor, "tenant_id", None), UUID)
        or not isinstance(getattr(actor, "user_id", None), UUID)
        or not isinstance(book_id, UUID)
    ):
        raise ConstructionPermissionDeniedError("Work price source file access is unavailable.")

    from database.construction_session import construction_transaction
    from services.construction.construction_price_books import EDIT, _state
    from services.construction.construction_work_prices import build_construction_work_price_service
    from services.module_access import build_tenant_module_access_service, build_tenant_suite_access_service

    await build_tenant_suite_access_service(platform_session).require_enabled(
        tenant_id=actor.tenant_id, suite_code="construction",
    )
    await build_tenant_module_access_service(platform_session).require_enabled(
        tenant_id=actor.tenant_id, module_code="construction.core",
    )
    async with construction_transaction(tenant_id=actor.tenant_id) as session:
        prices = build_construction_work_price_service(session=session)
        async with prices._operation(actor, EDIT) as transaction:
            row = await prices.repository.get_import_book(tenant_id=actor.tenant_id, book_id=book_id)
            await prices._authorize(actor, EDIT, transaction)
            _state(row, actor.tenant_id, book_id)
