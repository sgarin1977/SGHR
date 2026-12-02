"""CON-028 exact markup on internal cost."""
from decimal import Decimal, Inexact, Rounded, localcontext

import pytest

from services.construction.construction_work_pricing import (
    ConstructionWorkPricingValidationError, apply_work_pricing, calculate_cost_plus_base_price,
)
from test_construction_02_work_pricing import pricing_input


@pytest.mark.parametrize(("cost", "markup", "expected"), [
    ("100", "10", "110"),
    ("80.25", "0", "80.25"),
    ("80.25", "100", "160.50"),
    ("100", "100.01", "200.01"),
    ("80.25", "150", "200.625"),
    ("100", "900", "1000"),
    ("0", "25", "0"),
])
def test_cost_plus_markup(cost, markup, expected):
    assert calculate_cost_plus_base_price(
        internal_unit_cost=Decimal(cost), markup_percent=Decimal(markup),
    ) == Decimal(expected)


def test_fractional_markup_is_independent_of_decimal_context():
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        actual = calculate_cost_plus_base_price(
            internal_unit_cost=Decimal("100"),
            markup_percent=Decimal("0.123456789012345678901234567890"),
        )
    assert actual == Decimal("100.123456789012345678901234567890")


def test_profile_and_adjustments_apply_to_sale_price(pricing_input):
    c = pricing_input
    cost = Decimal("100")
    sale = calculate_cost_plus_base_price(internal_unit_cost=cost, markup_percent=Decimal("10"))
    pricing = apply_work_pricing(
        tenant_id=c.tenant, project_id=c.project, base_sell_price=sale,
        profile=c.profile, adjustments=(c.first, c.second, c.disabled),
    )
    assert cost == Decimal("100")
    assert pricing.base_sell_price == Decimal("110")
    assert pricing.effective_unit_price == Decimal("137.94")


@pytest.mark.parametrize("value", [None, 1, 1.5, Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_missing_or_invalid_values_are_rejected(value):
    for cost, markup in ((value, Decimal("10")), (Decimal("100"), value)):
        with pytest.raises(ConstructionWorkPricingValidationError):
            calculate_cost_plus_base_price(internal_unit_cost=cost, markup_percent=markup)
