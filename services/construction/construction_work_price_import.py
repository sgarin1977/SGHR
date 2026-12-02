"""Read-only preview of normalized work-price import rows."""
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

from services.construction.construction_organization_work_items import WorkItemState
from services.construction.construction_price_books import PriceBookState, PriceBookValidationError
from services.construction.construction_work_prices import WorkPriceState, _amount


@dataclass(frozen=True)
class WorkPriceImportRow:
    number: int
    work_item_id: UUID | None
    unit_code: str | None
    amount: Decimal | None
    source_issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkPriceImportPreviewRow:
    row: WorkPriceImportRow
    action: Literal["CREATE", "UPDATE", "UNCHANGED", "INVALID"]
    issues: tuple[str, ...]
    current_price: WorkPriceState | None


@dataclass(frozen=True)
class WorkPriceImportPreview:
    book: PriceBookState
    rows: tuple[WorkPriceImportPreviewRow, ...]


def preview_work_price_import(*, book, rows, work_items, existing_prices, cost_plus_items=()):
    """Classify rows using the caller's authorized reads for the selected book."""
    if not isinstance(book, PriceBookState):
        raise PriceBookValidationError("A canonical price book is required.")
    rows = tuple(rows)
    if any(
        not isinstance(row, WorkPriceImportRow) or type(row.number) is not int or row.number < 1
        or (row.work_item_id is not None and not isinstance(row.work_item_id, UUID))
        for row in rows
    ) or len({row.number for row in rows}) != len(rows):
        raise PriceBookValidationError("Workbook row references are invalid.")

    items = {}
    for item in work_items:
        if not isinstance(item, WorkItemState) or item.tenant_id != book.tenant_id or item.id in items:
            raise PriceBookValidationError("Work item preview scope differs.")
        items[item.id] = item

    prices = {}
    for price in existing_prices:
        if (
            not isinstance(price, WorkPriceState) or price.tenant_id != book.tenant_id
            or price.price_book_id != book.id or price.currency != book.currency
            or price.organization_work_item_id not in items or price.organization_work_item_id in prices
        ):
            raise PriceBookValidationError("Work price preview scope differs.")
        prices[price.organization_work_item_id] = price

    blocked = frozenset(cost_plus_items)
    if not blocked.issubset(prices):
        raise PriceBookValidationError("Cost-plus import exclusions differ from the selected book.")

    counts = Counter(row.work_item_id for row in rows if row.work_item_id is not None)
    result = []
    for row in rows:
        item = items.get(row.work_item_id)
        current = prices.get(row.work_item_id)
        issues = list(row.source_issues)
        if row.work_item_id in blocked:
            issues.append("COST_PLUS_PRICE")
        if counts[row.work_item_id] > 1:
            issues.append("DUPLICATE_WORK_ITEM")
        if item is None:
            issues.append("WORK_ITEM_NOT_FOUND")
        elif row.unit_code != item.unit_code:
            issues.append("UNIT_MISMATCH")
        if row.amount is None:
            if "INVALID_PRICE" not in issues:
                issues.append("PRICE_REQUIRED")
        else:
            try:
                _amount(row.amount)
            except PriceBookValidationError:
                issues.append("INVALID_PRICE")

        if issues:
            action = "INVALID"
        elif current is None:
            action = "CREATE"
        elif current.base_sell_price == row.amount:
            action = "UNCHANGED"
        else:
            action = "UPDATE"
        result.append(WorkPriceImportPreviewRow(row, action, tuple(issues), current))

    return WorkPriceImportPreview(book, tuple(result))
