"""Apply the price changes from a published CON-030 preview."""
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from database.repositories.construction.construction_work_price_imports import ConstructionWorkPriceImportRepository
from services.construction.construction_jobs import ConstructionJobType
from services.construction.construction_price_books import (
    EDIT, MAX_VERSION, PriceBookNotFoundError, PriceBookOperationError, PriceBookValidationError,
)
from services.construction.construction_work_price_import_artifact import WorkPricePreviewBinding
from services.construction.construction_work_price_import_artifact_storage import build_work_price_import_artifact_storage
from services.construction.construction_work_price_import_queue import RESOURCE_TYPE
from services.construction.construction_work_price_import_service import (
    WorkPriceImportConflictError, build_construction_work_price_import_service,
)


@dataclass(frozen=True)
class WorkPriceImportConfirmation:
    import_id: UUID
    applied_at: datetime


class ConstructionWorkPriceImportConfirmation:
    def __init__(self, *, imports, repository, storage):
        prices = imports.prices
        if repository.session is not prices.session or storage.files.session is prices.session:
            raise ValueError("Work price confirmation requires scoped writes and separate private file reads.")
        self.imports, self.prices, self.repository, self.storage = imports, prices, repository, storage

    async def confirm(self, *, actor, import_id, trace_id=None, manage_transaction=True):
        if not isinstance(import_id, UUID) or type(manage_transaction) is not bool:
            raise PriceBookValidationError("Work price import confirmation is invalid.")

        async with self.prices._operation(actor, EDIT) as transaction:
            scope = dict(import_id=import_id, tenant_id=actor.tenant_id, user_id=actor.user_id)
            state = await self.repository.get(**scope, lock=True)
            await self.prices._authorize(actor, EDIT, transaction)
            if state is None:
                raise PriceBookNotFoundError("Work price import is unavailable.")
            file_id = state["preview_file_id"]
            if not isinstance(file_id, UUID):
                raise WorkPriceImportConflictError("Work price import preview is not ready.")
            publication = await self.repository.get_ready_preview_file(
                **scope, file_id=file_id, job_type=ConstructionJobType.BULK_IMPORT.value, resource_type=RESOURCE_TYPE,
            )
            await self.prices._authorize(actor, EDIT, transaction)
            if publication is None or publication["result_reference"] != f"{RESOURCE_TYPE}:{import_id}":
                raise WorkPriceImportConflictError("Work price import preview is not ready.")

            applied_at = state["applied_at"]
            if applied_at is None:
                applied_at = await self._apply(
                    actor=actor, scope=scope, state=state, publication=publication,
                    file_id=file_id, transaction=transaction, trace_id=trace_id,
                )
            elif not isinstance(applied_at, datetime) or applied_at.utcoffset() is None:
                raise PriceBookOperationError("Stored work price import confirmation differs.")

            if manage_transaction:
                await self.prices.session.commit()
            return WorkPriceImportConfirmation(import_id=import_id, applied_at=applied_at)

    async def _apply(self, *, actor, scope, state, publication, file_id, transaction, trace_id):
        version, updated_at = state["row_version"], state["updated_at"]
        if type(version) is not int or not 1 <= version < MAX_VERSION:
            raise PriceBookOperationError("Work price import version is unavailable.")
        if not isinstance(updated_at, datetime) or updated_at.utcoffset() is None:
            raise PriceBookOperationError("Stored work price import time differs.")

        binding = WorkPricePreviewBinding(
            job_id=publication["job_id"], import_id=scope["import_id"],
            tenant_id=scope["tenant_id"], user_id=scope["user_id"], book_id=state["price_book_id"],
            source_file_id=state["source_file_id"], sheet_name=state["sheet_name"],
        )
        preview = await self.storage._read_published_preview(
            binding=binding, file_id=file_id, expected_sha256=state["preview_sha256"],
        )
        await self.prices._authorize(actor, EDIT, transaction)
        await self.imports.apply_confirmed_preview(
            actor=actor, preview=preview, trace_id=trace_id, manage_transaction=False,
        )

        applied_at = max(self.prices._now(), updated_at)
        saved_id = await self.repository.mark_applied(
            **scope, expected_row_version=version, preview_file_id=file_id,
            preview_sha256=state["preview_sha256"], as_of=applied_at,
        )
        if saved_id != scope["import_id"]:
            raise WorkPriceImportConflictError("Work price import changed before confirmation.")
        await self.prices._authorize(actor, EDIT, transaction)
        return applied_at


def build_work_price_import_confirmation(*, session, platform_session):
    return ConstructionWorkPriceImportConfirmation(
        imports=build_construction_work_price_import_service(session=session),
        repository=ConstructionWorkPriceImportRepository(session),
        storage=build_work_price_import_artifact_storage(platform_session=platform_session),
    )
