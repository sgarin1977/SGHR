"""Authorized submission and polling for background work-price imports."""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from database.repositories.files import FileStorageObjectNotFoundError
from database.repositories.job_queue import JobIdempotencyConflictError
from services.construction.construction_jobs import ConstructionBackgroundJob, ConstructionJobStatus, ConstructionJobType
from services.construction.construction_price_books import (
    EDIT, READ, PriceBookNotFoundError, PriceBookOperationError, PriceBookValidationError,
)
from services.construction.construction_price_books import _state as price_book_state
from services.construction.construction_work_prices import ConstructionWorkPriceService
from services.construction.construction_work_price_import_source import (
    SOURCE_FILE_ENTITY_TYPE, XLSX_MIME_TYPE, is_work_price_import_source_path, work_price_import_source_prefix,
)
from services.files import DOCUMENT_MAX_SIZE_BYTES

RESOURCE_TYPE = "construction_work_price_import"
APPLY_RESOURCE_TYPE = "construction_work_price_import_apply"
PREVIEW_ERRORS = (
    "WORK_PRICE_PREVIEW_UNAVAILABLE", "WORK_PRICE_WORKBOOK_INVALID", "WORK_PRICE_IMPORT_ACCESS_UNAVAILABLE",
)
APPLY_ERRORS = (
    "WORK_PRICE_IMPORT_APPLY_UNAVAILABLE", "WORK_PRICE_IMPORT_PREVIEW_CHANGED",
    "WORK_PRICE_IMPORT_PREVIEW_INVALID", "WORK_PRICE_IMPORT_ACCESS_UNAVAILABLE",
)


class WorkPriceImportKeyConflictError(PriceBookOperationError):
    pass


class WorkPriceImportNotReadyError(PriceBookOperationError):
    pass


@dataclass(frozen=True)
class WorkPriceImportQueued:
    import_id: UUID
    job_id: UUID


@dataclass(frozen=True)
class WorkPriceImportJobStatus:
    job_id: UUID
    import_id: UUID
    status: ConstructionJobStatus
    progress: int
    error_code: str | None
    preview_file_id: UUID | None = None
    applied_at: datetime | None = None


def _key_for(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise PriceBookValidationError("Work price import key is invalid.")
    try:
        return "work-price-import:" + sha256(value.encode("utf-8")).hexdigest()
    except UnicodeError:
        raise PriceBookValidationError("Work price import key is invalid.") from None


def _check_file(file, *, actor, book_id, file_id):
    if (
        getattr(file, "id", None) != file_id or getattr(file, "tenant_id", None) != actor.tenant_id
        or getattr(file, "owner_user_id", None) != actor.user_id
        or getattr(file, "entity_type", None) != SOURCE_FILE_ENTITY_TYPE
        or getattr(file, "entity_id", None) != book_id or getattr(file, "file_type", None) != "xlsx"
        or getattr(file, "mime_type", None) != XLSX_MIME_TYPE
        or getattr(file, "status", None) != "ready" or getattr(file, "visibility_scope", None) != "private"
        or getattr(file, "public_url", None) is not None
        or getattr(file, "antivirus_status", None) not in ("clean", "not_scanned")
        or type(getattr(file, "size_bytes", None)) is not int
        or not 1 <= file.size_bytes <= DOCUMENT_MAX_SIZE_BYTES
        or not is_work_price_import_source_path(
            tenant_id=actor.tenant_id, book_id=book_id, storage_path=getattr(file, "storage_path", None),
        )
    ):
        raise PriceBookNotFoundError("Work price import file is unavailable.")


class ConstructionWorkPriceImportQueue:
    def __init__(self, *, prices, repository, queue, files):
        if not isinstance(prices, ConstructionWorkPriceService):
            raise ValueError("Work price imports require the authorized price service.")
        session = prices.session
        file_session = getattr(files, "session", None)
        if repository.session is not session or queue.session is not session or file_session is None or file_session is session:
            raise ValueError("Work price imports require shared Construction writes and separate Platform file reads.")
        self.prices, self.repository, self.queue, self.files = prices, repository, queue, files

    async def get_status(self, *, actor, job_id):
        if not isinstance(job_id, UUID):
            raise PriceBookValidationError("A work price import job UUID is required.")
        async with self.prices._operation(actor, READ) as transaction:
            row = await self.repository.get_job_status(
                job_id=job_id, tenant_id=actor.tenant_id, user_id=actor.user_id,
                job_type=ConstructionJobType.BULK_IMPORT.value, resource_types=(RESOURCE_TYPE, APPLY_RESOURCE_TYPE),
            )
            await self.prices._authorize(actor, READ, transaction)
            if row is None:
                raise PriceBookNotFoundError("Work price import job is unavailable.")
            if row["id"] != job_id or not isinstance(row["resource_id"], UUID):
                raise PriceBookOperationError("Stored work price import job differs.")

            applying = row["resource_type"] == APPLY_RESOURCE_TYPE
            status = ConstructionJobStatus(row["status"])
            progress = row["progress"]
            if type(progress) is not int or not 0 <= progress <= 100:
                raise PriceBookOperationError("Stored work price import progress is invalid.")
            error_code = None
            if status is ConstructionJobStatus.FAILED:
                public_errors = APPLY_ERRORS if applying else PREVIEW_ERRORS
                code = row["error_code"]
                error_code = code if code in public_errors else public_errors[0]

            preview_file_id, applied_at = None, None
            if status is ConstructionJobStatus.READY:
                reference = f"{row['resource_type']}:{row['resource_id']}"
                if progress != 100 or row["result_reference"] != reference:
                    raise PriceBookOperationError("Stored work price import result is invalid.")
                if applying:
                    applied_at = row["applied_at"]
                    if not isinstance(applied_at, datetime) or applied_at.utcoffset() is None:
                        raise PriceBookOperationError("Stored work price import confirmation differs.")
                else:
                    preview_file_id = row["preview_file_id"]
                    if not isinstance(preview_file_id, UUID):
                        raise PriceBookOperationError("Stored work price import preview is unavailable.")
            return WorkPriceImportJobStatus(
                job_id, row["resource_id"], status, progress, error_code, preview_file_id, applied_at,
            )

    async def submit_confirmation(self, *, actor, import_id, idempotency_key):
        if not isinstance(import_id, UUID):
            raise PriceBookValidationError("Work price import confirmation is invalid.")
        key = _key_for(idempotency_key)
        async with self.prices._operation(actor, EDIT) as transaction:
            scope = dict(tenant_id=actor.tenant_id, user_id=actor.user_id)
            existing = await self.repository.get_job_by_key(
                **scope, job_type=ConstructionJobType.BULK_IMPORT.value, key=key,
            )
            await self.prices._authorize(actor, EDIT, transaction)
            if existing is not None and (
                existing["resource_type"] != APPLY_RESOURCE_TYPE or existing["resource_id"] != import_id
            ):
                raise WorkPriceImportKeyConflictError("Idempotency key was reused for a different work price import.")

            state = await self.repository.get(**scope, import_id=import_id)
            await self.prices._authorize(actor, EDIT, transaction)
            if state is None:
                raise PriceBookNotFoundError("Work price import is unavailable.")
            if existing is None:
                file_id = state["preview_file_id"]
                if not isinstance(file_id, UUID):
                    raise WorkPriceImportNotReadyError("Work price import preview is not ready.")
                publication = await self.repository.get_ready_preview_file(
                    **scope, import_id=import_id, file_id=file_id,
                    job_type=ConstructionJobType.BULK_IMPORT.value, resource_type=RESOURCE_TYPE,
                )
                await self.prices._authorize(actor, EDIT, transaction)
                if publication is None or publication["result_reference"] != f"{RESOURCE_TYPE}:{import_id}":
                    raise WorkPriceImportNotReadyError("Work price import preview is not ready.")
                result = await self._enqueue_job(actor, import_id, APPLY_RESOURCE_TYPE, key, transaction)
            else:
                job_id = existing["id"]
                if not isinstance(job_id, UUID):
                    raise PriceBookOperationError("Stored work price confirmation job differs.")
                result = WorkPriceImportQueued(import_id, job_id)

            await self.prices.session.commit()
            return result

    async def submit(self, *, actor, book_id, source_file_id, sheet_name, idempotency_key,
                     manage_transaction=True):
        if (
            not isinstance(book_id, UUID) or not isinstance(source_file_id, UUID)
            or not isinstance(sheet_name, str) or not sheet_name.strip()
            or not 1 <= len(sheet_name) <= 31 or "\x00" in sheet_name
            or type(manage_transaction) is not bool
        ):
            raise PriceBookValidationError("Work price import request is invalid.")
        key = _key_for(idempotency_key)
        job_type = ConstructionJobType.BULK_IMPORT
        expected = (book_id, source_file_id, sheet_name)

        async with self.prices._operation(actor, EDIT) as transaction:
            scope = dict(tenant_id=actor.tenant_id, user_id=actor.user_id)
            existing = await self.repository.get_job_by_key(**scope, job_type=job_type.value, key=key)
            await self.prices._authorize(actor, EDIT, transaction)
            if existing is not None:
                result = await self._replay(actor, existing, expected, transaction)
            else:
                result = await self._enqueue(actor, book_id, source_file_id, sheet_name, key, transaction)
            if manage_transaction:
                await self.prices.session.commit()
            return result

    async def _replay(self, actor, job, expected, transaction):
        import_id, job_id = job["resource_id"], job["id"]
        if job["resource_type"] != RESOURCE_TYPE:
            raise WorkPriceImportKeyConflictError("Idempotency key was reused for a different work price import.")
        if not isinstance(import_id, UUID) or not isinstance(job_id, UUID):
            raise PriceBookOperationError("Stored work price import job differs.")
        state = await self.repository.get(import_id=import_id, tenant_id=actor.tenant_id, user_id=actor.user_id)
        await self.prices._authorize(actor, EDIT, transaction)
        if state is None or (state["id"], state["tenant_id"], state["created_by"]) != (
            import_id, actor.tenant_id, actor.user_id,
        ):
            raise PriceBookOperationError("Stored work price import is unavailable.")
        if (state["price_book_id"], state["source_file_id"], state["sheet_name"]) != expected:
            raise WorkPriceImportKeyConflictError("Idempotency key was reused for a different work price import.")
        return WorkPriceImportQueued(import_id, job_id)

    async def _enqueue(self, actor, book_id, source_file_id, sheet_name, key, transaction):
        row = await self.prices.repository.get_import_book(tenant_id=actor.tenant_id, book_id=book_id)
        await self.prices._authorize(actor, EDIT, transaction)
        price_book_state(row, actor.tenant_id, book_id)
        try:
            with self.files.session.no_autoflush:
                self.files.session.expire_all()
                file = await self.files.get_downloadable_file(
                    tenant_id=actor.tenant_id, owner_user_id=actor.user_id, file_id=source_file_id,
                )
        except FileStorageObjectNotFoundError:
            raise PriceBookNotFoundError("Work price import file is unavailable.") from None
        _check_file(file, actor=actor, book_id=book_id, file_id=source_file_id)
        await self.prices._authorize(actor, EDIT, transaction)

        import_id = uuid4()
        state = await self.repository.create(
            import_id=import_id, tenant_id=actor.tenant_id, user_id=actor.user_id,
            book_id=book_id, source_file_id=source_file_id, sheet_name=sheet_name,
        )
        if (
            (state["id"], state["tenant_id"], state["created_by"], state["price_book_id"],
             state["source_file_id"], state["sheet_name"], state["row_version"])
            != (import_id, actor.tenant_id, actor.user_id, book_id, source_file_id, sheet_name, 1)
            or any(state[field] is not None for field in ("preview_file_id", "preview_sha256", "applied_at"))
        ):
            raise PriceBookOperationError("Created work price import differs.")
        return await self._enqueue_job(actor, import_id, RESOURCE_TYPE, key, transaction)

    async def _enqueue_job(self, actor, import_id, resource_type, key, transaction):
        job_id = uuid4()
        job = ConstructionBackgroundJob(
            id=job_id, tenant_id=actor.tenant_id, user_id=actor.user_id,
            resource_type=resource_type, resource_id=import_id,
            job_type=ConstructionJobType.BULK_IMPORT, status=ConstructionJobStatus.QUEUED,
            idempotency_key=key, attempts=0, available_at=self.prices._now(),
            lease_owner=None, lease_expires_at=None, progress=0, error_code=None, result_reference=None,
        )
        try:
            saved_job_id = await self.queue.enqueue(job=job)
        except JobIdempotencyConflictError:
            raise WorkPriceImportKeyConflictError("Idempotency key was reused for a different work price import.") from None
        if saved_job_id != job_id:
            raise PriceBookOperationError("Queued work price import job differs.")
        await self.prices._authorize(actor, EDIT, transaction)
        return WorkPriceImportQueued(import_id, job_id)


def build_construction_work_price_import_queue(*, session, platform_session):
    from database.repositories.construction.construction_work_price_imports import ConstructionWorkPriceImportRepository
    from database.repositories.files import FileRepository
    from services.construction.construction_jobs import build_construction_job_queue
    from services.construction.construction_work_prices import build_construction_work_price_service

    return ConstructionWorkPriceImportQueue(
        prices=build_construction_work_price_service(session=session),
        repository=ConstructionWorkPriceImportRepository(session),
        queue=build_construction_job_queue(session=session),
        files=FileRepository(platform_session),
    )
