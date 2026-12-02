"""CON-027 fixed work lines from selected canonical price books."""
from datetime import date
from decimal import Decimal, Inexact, Rounded, localcontext
from uuid import uuid4

import pytest

from services.construction.construction_price_books import PriceBookState
from services.construction.construction_work_prices import WorkPriceState
from services.construction.construction_work_pricing import (
    ConstructionWorkPricingValidationError, calculate_fixed_work_line,
)
from test_construction_02_work_pricing import pricing_input


@pytest.fixture
def fixed_line(pricing_input):
    c = pricing_input
    book = PriceBookState(
        id=uuid4(), tenant_id=c.tenant, name="Lisbon prices", currency="EUR",
        country_id=uuid4(), region_name="Lisbon", valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31), active=True, row_version=3,
        created_by=c.profile.created_by, created_at=c.profile.created_at, updated_at=c.profile.updated_at,
    )
    price = WorkPriceState(
        id=uuid4(), tenant_id=c.tenant, price_book_id=book.id, organization_work_item_id=uuid4(),
        base_sell_price=Decimal("100.12345"), currency=book.currency, row_version=7,
        created_by=c.profile.created_by, created_at=c.profile.created_at, updated_at=c.profile.updated_at,
    )
    return dict(
        tenant_id=c.tenant, project_id=c.project, work_item_id=price.organization_work_item_id,
        price_book=book, work_price=price, profile=c.profile, adjustments=(c.second, c.disabled, c.first),
        quantity=Decimal("2.5"),
    )


def test_fixed_line_uses_exact_unit_price_and_subtotal(fixed_line):
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        result = calculate_fixed_work_line(**fixed_line)
    assert result.pricing.effective_unit_price == Decimal("125.55480630")
    assert result.line_subtotal == Decimal("313.887015750")
    assert result.pricing.applied_adjustment_ids == (
        fixed_line["adjustments"][2].id, fixed_line["adjustments"][0].id,
    )


def test_snapshot_retains_exact_source_versions(fixed_line):
    original = calculate_fixed_work_line(**fixed_line)
    snapshot = original.as_snapshot()
    book, price = fixed_line["price_book"], fixed_line["work_price"]
    refreshed = calculate_fixed_work_line(**(fixed_line | {
        "price_book": book.model_copy(update={"row_version": 4}),
        "work_price": price.model_copy(update={"row_version": 8, "base_sell_price": Decimal("200")}),
    }))
    assert snapshot == original.as_snapshot()
    assert snapshot["price_book_id"] == str(book.id) and snapshot["price_book_row_version"] == 3
    assert snapshot["work_price_id"] == str(price.id) and snapshot["work_price_row_version"] == 7
    assert snapshot["currency"] == "EUR" and Decimal(snapshot["line_subtotal"]) == original.line_subtotal
    assert refreshed.line_subtotal == Decimal("627")
    assert refreshed.as_snapshot()["work_price_row_version"] == 8


@pytest.mark.parametrize("field", ["tenant_id", "price_book_id", "organization_work_item_id", "currency", "row_version"])
def test_malformed_or_mismatched_price_is_rejected(fixed_line, field):
    value = {"currency": "USD", "row_version": 0}.get(field, uuid4())
    price = fixed_line["work_price"].model_copy(update={field: value})
    with pytest.raises(ConstructionWorkPricingValidationError):
        calculate_fixed_work_line(**(fixed_line | {"work_price": price}))


@pytest.mark.parametrize("quantity", [None, 2.5, Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_quantity_is_rejected(fixed_line, quantity):
    with pytest.raises(ConstructionWorkPricingValidationError):
        calculate_fixed_work_line(**(fixed_line | {"quantity": quantity}))


def test_explicit_zero_quantity_gives_zero_subtotal(fixed_line):
    result = calculate_fixed_work_line(**(fixed_line | {"quantity": Decimal("0")}))
    assert result.line_subtotal == Decimal("0")
    assert result.pricing.effective_unit_price == Decimal("125.55480630")
