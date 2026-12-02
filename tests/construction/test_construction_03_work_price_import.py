"""CON-030 preview domain tests with explicitly selected canonical sources."""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from services.construction.construction_organization_work_items import WorkItemState
from services.construction.construction_price_books import PriceBookState, PriceBookValidationError
from services.construction.construction_work_price_import import WorkPriceImportRow, preview_work_price_import
from services.construction.construction_work_prices import WorkPriceState


@pytest.fixture
def sources():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    common = dict(tenant_id=uuid4(), row_version=1, created_by=uuid4(), created_at=now, updated_at=now)
    book = PriceBookState(
        id=uuid4(), name="Lisbon 2026", currency="EUR", country_id=uuid4(),
        valid_from=date(2026, 1, 1), valid_until=date(2026, 12, 31), active=True, **common,
    )
    items = tuple(WorkItemState(
        id=uuid4(), name=name, unit_code="M2", work_phase_code="PAINT_FINISH",
        source_language="en", active=True, **common,
    ) for name in ("Prime", "Paint", "Finish"))
    prices = tuple(WorkPriceState(
        id=uuid4(), price_book_id=book.id, organization_work_item_id=item.id,
        base_sell_price=Decimal("12.50"), currency=book.currency, **(common | {"row_version": 3}),
    ) for item in items[1:])
    return dict(book=book, work_items=items, existing_prices=prices)


def test_preview_distinguishes_new_updated_and_unchanged_prices(sources):
    a, b, c = sources["work_items"]
    rows = (
        WorkPriceImportRow(2, a.id, "M2", Decimal("0")),
        WorkPriceImportRow(5, b.id, "M2", Decimal("15.1234567890123456789")),
        WorkPriceImportRow(6, c.id, "M2", Decimal("12.5")),
    )
    result = preview_work_price_import(rows=rows, **sources)
    assert [r.action for r in result.rows] == ["CREATE", "UPDATE", "UNCHANGED"]
    assert result.rows[0].row.amount == Decimal("0") and result.rows[0].current_price is None
    assert result.rows[1].row.amount == Decimal("15.1234567890123456789")
    assert result.rows[1].current_price == sources["existing_prices"][0]
    assert result.rows[1].current_price.row_version == 3
    assert tuple(r.row.number for r in result.rows) == (2, 5, 6)


def test_preview_marks_all_duplicates_missing_prices_and_unit_mismatches(sources):
    item = sources["work_items"][0]
    rows = (
        WorkPriceImportRow(2, item.id, "M2", Decimal("10")),
        WorkPriceImportRow(4, item.id, "M", None),
        WorkPriceImportRow(8, uuid4(), "M2", Decimal("NaN")),
    )
    result = preview_work_price_import(rows=rows, **sources)
    assert [r.action for r in result.rows] == ["INVALID"] * 3
    assert [r.issues for r in result.rows] == [
        ("DUPLICATE_WORK_ITEM",),
        ("DUPLICATE_WORK_ITEM", "UNIT_MISMATCH", "PRICE_REQUIRED"),
        ("WORK_ITEM_NOT_FOUND", "INVALID_PRICE"),
    ]


@pytest.mark.parametrize("field", ["tenant_id", "price_book_id", "currency"])
def test_preview_rejects_price_data_from_another_scope(sources, field):
    original = sources["existing_prices"][0]
    foreign = original.model_copy(update={field: "USD" if field == "currency" else uuid4()})
    with pytest.raises(PriceBookValidationError):
        preview_work_price_import(rows=(), **(sources | {"existing_prices": (foreign,)}))


def test_preview_rejects_duplicate_physical_row_numbers(sources):
    item = sources["work_items"][0]
    row = WorkPriceImportRow(2, item.id, "M2", Decimal("10"))
    with pytest.raises(PriceBookValidationError):
        preview_work_price_import(rows=(row, row), **sources)
