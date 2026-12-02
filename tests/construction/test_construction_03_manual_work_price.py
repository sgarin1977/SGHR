"""CON-029 manual unit-price precedence and reason policy."""
from decimal import Decimal

import pytest

from services.construction.construction_work_pricing import (
    ConstructionWorkPricingValidationError as Invalid, select_work_unit_price,
)


def select(calculated="125.55480630", manual=None, reason=None, required=False):
    return select_work_unit_price(
        calculated_unit_price=Decimal(calculated) if calculated is not None else None,
        manual_unit_price=manual, reason=reason, require_manual_reason=required,
    )


def test_manual_price_replaces_the_effective_calculated_price():
    selected = select(manual=Decimal("100.12345"), reason="  Agreed price  ", required=True)
    assert selected.effective_unit_price == Decimal("100.12345")
    assert selected.is_manual is True
    assert selected.reason == "Agreed price"


def test_explicit_manual_zero_has_priority():
    selected = select(manual=Decimal("0"), reason="Included with other work")
    assert selected.effective_unit_price == Decimal("0") and selected.is_manual is True
    assert selected.reason == "Included with other work"


def test_missing_auto_price_can_be_entered_manually():
    selected = select(calculated=None, manual=Decimal("50"))
    assert selected.effective_unit_price == Decimal("50") and selected.is_manual is True
    assert selected.reason is None


def test_no_manual_input_preserves_calculation_and_missing_value():
    automatic = select(required=True)
    assert automatic.effective_unit_price == Decimal("125.55480630")
    assert automatic.is_manual is False and automatic.reason is None
    missing = select(calculated=None)
    assert missing.effective_unit_price is None and missing.is_manual is False


@pytest.mark.parametrize("reason", [None, "", "  ", 123, "\x00"])
def test_organization_requires_a_valid_reason_for_manual_change(reason):
    with pytest.raises(Invalid):
        select(manual=Decimal("20"), reason=reason, required=True)


@pytest.mark.parametrize("price", [20.5, Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_manual_price_must_be_exact_and_nonnegative(price):
    with pytest.raises(Invalid):
        select(manual=price)


def test_reason_cannot_be_sent_without_manual_price():
    with pytest.raises(Invalid):
        select(reason="No price was supplied")
