"""Authorized previews and atomic application of confirmed work-price imports."""
from dataclasses import dataclass
from uuid import UUID

from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_organization_work_items import _state as work_item_state
from services.construction.construction_price_books import (
    EDIT, PriceBookNotFoundError, PriceBookOperationError, PriceBookValidationError,
)
from services.construction.construction_price_books import _state as price_book_state
from services.construction.construction_work_price_import import (
    WorkPriceImportPreview, WorkPriceImportPreviewRow, WorkPriceImportRow, preview_work_price_import,
)
from services.construction.construction_work_prices import (
    ConstructionWorkPriceService, WorkPriceAlreadyExistsError, WorkPriceState,
    build_construction_work_price_service,
)
from services.construction.construction_work_prices import _state as work_price_state

BATCH_SIZE = 500


class WorkPriceImportConflictError(PriceBookOperationError):
    pass


@dataclass(frozen=True)
class WorkPriceImportResult:
    changed_prices: tuple[WorkPriceState, ...]
    unchanged_count: int


def _normalized_rows(rows):
    try:
        inputs = tuple(rows)
    except TypeError:
        raise PriceBookValidationError("Work price import rows are invalid.") from None
    if any(
        not isinstance(row, WorkPriceImportRow)
        or (row.work_item_id is not None and not isinstance(row.work_item_id, UUID))
        for row in inputs
    ):
        raise PriceBookValidationError("Work price import rows are invalid.")
    return inputs


class ConstructionWorkPriceImportService:
    def __init__(self, *, prices):
        if not isinstance(prices, ConstructionWorkPriceService):
            raise ValueError("Work price import requires the authorized work price service.")
        self.prices = prices

    async def _read_preview(self, *, actor, book_id, rows, transaction, lock=False):
        item_ids = tuple(sorted({row.work_item_id for row in rows if row.work_item_id is not None}))
        repo = self.prices.repository
        book_row = await repo.get_import_book(tenant_id=actor.tenant_id, book_id=book_id, lock=lock)
        await self.prices._authorize(actor, EDIT, transaction)
        book = price_book_state(book_row, actor.tenant_id, book_id)
        items, prices, cost_plus_items = [], [], set()
        for start in range(0, len(item_ids), BATCH_SIZE):
            batch = item_ids[start:start + BATCH_SIZE]
            item_rows, price_rows = await repo.load_import_batch(
                tenant_id=actor.tenant_id, book_id=book_id, work_item_ids=batch, lock=lock,
            )
            await self.prices._authorize(actor, EDIT, transaction)
            expected = set(batch)
            if (
                any(row["id"] not in expected for row in item_rows)
                or any(row["organization_work_item_id"] not in expected for row in price_rows)
            ):
                raise PriceBookOperationError("Work price import sources differ from the requested batch.")
            items.extend(work_item_state(row, actor.tenant_id, row["id"]) for row in item_rows)
            for row in price_rows:
                if row["pricing_model"] == "COST_PLUS":
                    cost_plus_items.add(row["organization_work_item_id"])
                elif row["pricing_model"] != "FIXED_SELL_PRICE":
                    raise PriceBookOperationError("Stored work pricing model is invalid.")
            prices.extend(work_price_state(
                row, tenant_id=actor.tenant_id, book_id=book_id,
                price_id=row["id"], currency=book.currency,
            ) for row in price_rows)

        return preview_work_price_import(
            book=book, rows=rows, work_items=items, existing_prices=prices, cost_plus_items=cost_plus_items,
        )

    async def preview_rows(self, *, actor, book_id, rows):
        if not isinstance(book_id, UUID):
            raise PriceBookValidationError("A price book UUID is required.")
        inputs = _normalized_rows(rows)
        async with self.prices._operation(actor, EDIT) as transaction:
            return await self._read_preview(actor=actor, book_id=book_id, rows=inputs, transaction=transaction)

    async def apply_confirmed_preview(self, *, actor, preview, trace_id=None, manage_transaction=True):
        """Apply the server-owned preview selected by an explicit confirmation."""
        if (not isinstance(preview, WorkPriceImportPreview) or type(manage_transaction) is not bool
                or any(not isinstance(entry, WorkPriceImportPreviewRow) or entry.issues
                       or entry.action not in ("CREATE", "UPDATE", "UNCHANGED") for entry in preview.rows)):
            raise PriceBookValidationError("A confirmed work price preview without errors is required.")
        inputs = _normalized_rows(entry.row for entry in preview.rows)
        book_id = preview.book.id

        async with self.prices._operation(actor, EDIT) as transaction:
            if preview.book.tenant_id != actor.tenant_id:
                raise PriceBookNotFoundError("Price book is unavailable.")
            current = await self._read_preview(
                actor=actor, book_id=book_id, rows=inputs, transaction=transaction, lock=True,
            )
            if current != preview:
                raise WorkPriceImportConflictError("Work price import preview changed. Review it again.")

            changes = sorted(
                (entry for entry in current.rows if entry.action != "UNCHANGED"),
                key=lambda entry: entry.row.work_item_id,
            )
            changed = []
            for entry in changes:
                options = dict(
                    actor=actor, book_id=book_id, base_sell_price=entry.row.amount,
                    trace_id=trace_id, manage_transaction=False,
                )
                try:
                    if entry.action == "CREATE":
                        result = await self.prices.create_price(work_item_id=entry.row.work_item_id, **options)
                    else:
                        result = await self.prices.update_price(
                            price_id=entry.current_price.id,
                            expected_row_version=entry.current_price.row_version,
                            **options,
                        )
                except (ConstructionRowVersionConflictError, WorkPriceAlreadyExistsError):
                    raise WorkPriceImportConflictError(
                        "Work price import preview changed. Review it again."
                    ) from None
                if result.changed is not True:
                    raise PriceBookOperationError("Work price import write differs from the confirmed preview.")
                changed.append(result.price)

            await self.prices._authorize(actor, EDIT, transaction)
            if manage_transaction:
                await self.prices.session.commit()
            return WorkPriceImportResult(tuple(changed), len(current.rows) - len(changed))


def build_construction_work_price_import_service(*, session):
    return ConstructionWorkPriceImportService(prices=build_construction_work_price_service(session=session))
