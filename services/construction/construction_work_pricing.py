"""Exact work unit-price formula from rev.12 section 14.2.

The calling domain owns authorization, fresh canonical reads and selection of
the price-book base price. This pure function grants no access and performs no
IO. No implicit profile, geography multiplier, tax, discount or currency rounding.
"""
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, DecimalException, Inexact, Rounded
from uuid import UUID

from pydantic import ValidationError

from services.construction.construction_price_books import PriceBookState, PriceBookValidationError
from services.construction.construction_work_prices import WorkPriceState, _amount
from services.construction.construction_pricing_profiles import (
    ConstructionPricingProfileState,
    ConstructionPricingProfileService,
    ConstructionPricingProfileOperationError,
)
from services.construction.construction_project_pricing_adjustments import (
    ConstructionProjectPricingAdjustmentState,
    ConstructionProjectPricingAdjustmentService,
    ConstructionProjectPricingAdjustmentOperationError,
)
from services.construction.construction_unit_conversion import (
    _multiply_exact, ConstructionUnitArithmeticError,
)


class ConstructionWorkPricingValidationError(ValueError):
    pass


@dataclass(frozen=True)
class ConstructionWorkPricingResult:
    tenant_id: UUID
    project_id: UUID
    base_sell_price: Decimal
    profile: ConstructionPricingProfileState
    adjustments: tuple[ConstructionProjectPricingAdjustmentState, ...]
    work_multiplier: Decimal
    effective_unit_price: Decimal

    @property
    def applied_adjustment_ids(self):
        return tuple(item.id for item in self.adjustments if item.enabled)

    def as_snapshot(self):
        return {
            "schema_version": 1,
            "tenant_id": str(self.tenant_id),
            "project_id": str(self.project_id),
            "base_sell_price": format(self.base_sell_price, "E"),
            "pricing_profile": {
                "id": str(self.profile.id),
                "row_version": self.profile.row_version,
                "code": self.profile.code,
                "work_coefficient": format(self.profile.work_coefficient, "E"),
            },
            "adjustments": [
                {
                    "id": str(item.id),
                    "row_version": item.row_version,
                    "name": item.name,
                    "coefficient": format(item.coefficient, "E"),
                    "enabled": item.enabled,
                }
                for item in self.adjustments
            ],
            "applied_adjustment_ids": [
                str(identifier) for identifier in self.applied_adjustment_ids],
            "work_multiplier": format(self.work_multiplier, "E"),
            "effective_unit_price": format(self.effective_unit_price, "E"),
        }


def apply_work_pricing(
    *, tenant_id, project_id, base_sell_price, profile, adjustments,
):
    if not isinstance(tenant_id, UUID) or not isinstance(project_id, UUID):
        raise ConstructionWorkPricingValidationError(
            "Canonical tenant and project UUIDs are required.")
    if (
        not isinstance(base_sell_price, Decimal)
        or not base_sell_price.is_finite() or base_sell_price < 0
    ):
        raise ConstructionWorkPricingValidationError(
            "An explicit finite non-negative Decimal base price is required.")
    if (
        not isinstance(profile, ConstructionPricingProfileState)
        or not isinstance(adjustments, tuple)
        or any(
            not isinstance(item, ConstructionProjectPricingAdjustmentState)
            for item in adjustments)
    ):
        raise ConstructionWorkPricingValidationError(
            "An explicit canonical pricing profile and adjustment tuple are required.")

    try:
        checked_profile = ConstructionPricingProfileService._state(
            asdict(profile), tenant_id=tenant_id, profile_id=profile.id)
        checked_adjustments, seen = [], set()
        for item in adjustments:
            checked = ConstructionProjectPricingAdjustmentService._state(
                asdict(item), tenant_id=tenant_id,
                project_id=project_id, adjustment_id=item.id)
            if checked.id in seen:
                raise ConstructionWorkPricingValidationError(
                    "A project adjustment cannot be supplied twice.")
            seen.add(checked.id)
            checked_adjustments.append(checked)
    except (
        ConstructionPricingProfileOperationError,
        ConstructionProjectPricingAdjustmentOperationError,
        TypeError, ValueError,
    ):
        raise ConstructionWorkPricingValidationError(
            "Pricing source context is invalid or duplicated.") from None

    ordered = tuple(sorted(checked_adjustments, key=lambda item: item.id))
    multiplier = checked_profile.work_coefficient
    try:
        for item in ordered:
            if item.enabled:
                multiplier = _multiply_exact(multiplier, item.coefficient)
        effective = _multiply_exact(base_sell_price, multiplier)
    except ConstructionUnitArithmeticError:
        raise ConstructionWorkPricingValidationError(
            "Work pricing exceeds exact Decimal arithmetic bounds.") from None

    return ConstructionWorkPricingResult(
        tenant_id=tenant_id, project_id=project_id,
        base_sell_price=base_sell_price,
        profile=checked_profile, adjustments=ordered,
        work_multiplier=multiplier, effective_unit_price=effective)


@dataclass(frozen=True)
class ConstructionFixedWorkLine:
    price_book: PriceBookState
    work_price: WorkPriceState
    pricing: ConstructionWorkPricingResult
    quantity: Decimal
    line_subtotal: Decimal

    def as_snapshot(self):
        return {
            "schema_version": 1,
            "price_book_id": str(self.price_book.id),
            "price_book_row_version": self.price_book.row_version,
            "work_price_id": str(self.work_price.id),
            "work_price_row_version": self.work_price.row_version,
            "organization_work_item_id": str(self.work_price.organization_work_item_id),
            "currency": self.work_price.currency,
            "quantity": format(self.quantity, "E"),
            "line_subtotal": format(self.line_subtotal, "E"),
            "pricing": self.pricing.as_snapshot(),
        }


def calculate_fixed_work_line(
    *, tenant_id, project_id, work_item_id, price_book, work_price,
    profile, adjustments, quantity,
):
    """Calculate the subtotal before discount and tax from canonical selected sources.

    The caller owns authorization, price-book selection and quantity in the work unit.
    """
    if not isinstance(quantity, Decimal) or not quantity.is_finite() or quantity < 0:
        raise ConstructionWorkPricingValidationError("A finite non-negative Decimal quantity is required.")
    if (
        not isinstance(work_item_id, UUID)
        or not isinstance(price_book, PriceBookState)
        or not isinstance(work_price, WorkPriceState)
    ):
        raise ConstructionWorkPricingValidationError("Canonical book and work price are required.")
    try:
        book = PriceBookState.model_validate(dict(price_book))
        price = WorkPriceState.model_validate(dict(work_price))
    except ValidationError:
        raise ConstructionWorkPricingValidationError("Stored price source is invalid.") from None

    if (
        book.tenant_id != tenant_id or price.tenant_id != tenant_id
        or price.price_book_id != book.id or price.organization_work_item_id != work_item_id
        or price.currency != book.currency or book.updated_at < book.created_at
        or price.updated_at < price.created_at
    ):
        raise ConstructionWorkPricingValidationError("Price book and work price context differs.")

    pricing = apply_work_pricing(
        tenant_id=tenant_id, project_id=project_id, base_sell_price=price.base_sell_price,
        profile=profile, adjustments=adjustments,
    )
    try:
        subtotal = _multiply_exact(quantity, pricing.effective_unit_price)
    except ConstructionUnitArithmeticError:
        raise ConstructionWorkPricingValidationError("Work subtotal exceeds exact Decimal arithmetic bounds.") from None

    return ConstructionFixedWorkLine(
        price_book=book, work_price=price, pricing=pricing, quantity=quantity, line_subtotal=subtotal,
    )



def calculate_cost_plus_base_price(*, internal_unit_cost, markup_percent):
    """CON-028 base sale price before the profile and project adjustments."""
    try:
        cost = _amount(internal_unit_cost)
        markup = _amount(markup_percent)
    except PriceBookValidationError:
        raise ConstructionWorkPricingValidationError(
            "Cost and markup must be finite non-negative Decimal values."
        ) from None
    if cost.is_zero() or markup.is_zero():
        return cost

    try:
        rate = _multiply_exact(markup, Decimal("0.01"))
        integer_digits = max(1, rate.adjusted() + 1)
        fractional_digits = max(0, -rate.as_tuple().exponent)
        precision = integer_digits + fractional_digits + 1
        context = Context(prec=precision, traps=[Inexact, Rounded])
        multiplier = context.add(Decimal(1), rate)
        return _multiply_exact(cost, multiplier)
    except (DecimalException, ConstructionUnitArithmeticError):
        raise ConstructionWorkPricingValidationError(
            "Cost-plus pricing exceeds exact Decimal arithmetic bounds."
        ) from None



@dataclass(frozen=True)
class ConstructionWorkUnitPriceSelection:
    effective_unit_price: Decimal | None
    is_manual: bool
    reason: str | None


def select_work_unit_price(
    *, calculated_unit_price, manual_unit_price, reason, require_manual_reason,
):
    """Select the effective unit price before discount and tax."""
    if type(require_manual_reason) is not bool:
        raise ConstructionWorkPricingValidationError("An explicit manual-price reason policy is required.")
    if manual_unit_price is None:
        if reason is not None:
            raise ConstructionWorkPricingValidationError("A manual-price reason requires an explicit manual price.")
        if calculated_unit_price is not None and (
            not isinstance(calculated_unit_price, Decimal)
            or not calculated_unit_price.is_finite() or calculated_unit_price < 0
        ):
            raise ConstructionWorkPricingValidationError("The calculated work price is invalid.")
        return ConstructionWorkUnitPriceSelection(calculated_unit_price, False, None)

    try:
        price = _amount(manual_unit_price)
    except PriceBookValidationError:
        raise ConstructionWorkPricingValidationError("An exact non-negative manual work price is required.") from None
    if reason is not None and (not isinstance(reason, str) or "\x00" in reason):
        raise ConstructionWorkPricingValidationError("The manual-price reason is invalid.")
    normalized_reason = (reason.strip() or None) if reason is not None else None
    if require_manual_reason and normalized_reason is None:
        raise ConstructionWorkPricingValidationError("A manual-price reason is required.")
    return ConstructionWorkUnitPriceSelection(price, True, normalized_reason)
