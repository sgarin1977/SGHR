"""CON-025 base sales prices, authorized within an organization price book."""
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from services.construction.construction_audit import ConstructionAuditChange
from services.construction.construction_foundation import (
    ConstructionRowVersionConflictError, require_expected_row_version,
)
from services.construction.construction_price_books import (
    COST_EDIT, EDIT, MAX_VERSION, READ, ConstructionPriceBookAccess,
    PriceBookNotFoundError, PriceBookOperationError, PriceBookValidationError,
)


class WorkPriceAlreadyExistsError(PriceBookOperationError):
    pass


class WorkPriceCurrencyChangedError(PriceBookOperationError):
    pass


COST_READ = "construction.costs.read"
COST_FIELDS = frozenset(("internal_cost_unit", "pricing_model", "markup_percent"))


class WorkPriceState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: UUID
    tenant_id: UUID
    price_book_id: UUID
    organization_work_item_id: UUID
    base_sell_price: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    row_version: int = Field(ge=1, le=MAX_VERSION)
    created_by: UUID
    created_at: AwareDatetime
    updated_at: AwareDatetime


@dataclass(frozen=True)
class WorkPriceChange:
    price: WorkPriceState
    changed: bool


@dataclass(frozen=True)
class WorkPricePage:
    items: tuple[WorkPriceState, ...]
    next_after_id: UUID | None


@dataclass(frozen=True)
class WorkPriceCostState:
    price: WorkPriceState
    internal_cost_unit: Decimal | None
    pricing_model: Literal["FIXED_SELL_PRICE", "COST_PLUS"]
    markup_percent: Decimal | None


@dataclass(frozen=True)
class WorkPriceCostChange:
    cost: WorkPriceCostState
    changed: bool


def _ids(*values):
    if not all(isinstance(value, UUID) for value in values):
        raise PriceBookValidationError("Work price identifiers must be UUIDs.")


def _amount(value):
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise PriceBookValidationError("Work price must be a finite nonnegative Decimal.")
    if value.adjusted() >= 131072 or value.as_tuple().exponent < -16383:
        raise PriceBookValidationError("Work price exceeds numeric storage limits.")
    return value


def _cost_plus_sale(cost, markup):
    from services.construction.construction_work_pricing import (
        ConstructionWorkPricingValidationError, calculate_cost_plus_base_price,
    )

    try:
        return _amount(calculate_cost_plus_base_price(internal_unit_cost=cost, markup_percent=markup))
    except ConstructionWorkPricingValidationError as error:
        raise PriceBookValidationError(str(error)) from None


def _state(row, *, tenant_id, book_id, price_id, currency):
    if row is None or row.get("price_book_id") != book_id:
        raise PriceBookNotFoundError("Work price is unavailable.")
    try:
        sales_row = {key: value for key, value in row.items() if key not in COST_FIELDS}
        price = WorkPriceState.model_validate(sales_row | {"currency": currency})
    except ValidationError:
        raise PriceBookOperationError("Stored work price is invalid.") from None
    if (price.id != price_id or price.tenant_id != tenant_id
            or price.updated_at < price.created_at):
        raise PriceBookOperationError("Stored work price context differs.")
    return price


def _cost_state(row, price):
    try:
        cost = row["internal_cost_unit"]
        model = row["pricing_model"]
        markup = row["markup_percent"]
        if cost is not None:
            _amount(cost)
        if model == "COST_PLUS" and cost is not None:
            _amount(markup)
        elif model != "FIXED_SELL_PRICE" or markup is not None:
            raise ValueError()
    except (KeyError, ValueError):
        raise PriceBookOperationError("Stored work cost is invalid.") from None
    return WorkPriceCostState(price, cost, model, markup)


class ConstructionWorkPriceService(ConstructionPriceBookAccess):
    async def _book_currency(self, actor, book_id, *, lock=False, expected_currency=None):
        currency = await self.repository.book_currency(tenant_id=actor.tenant_id, book_id=book_id, lock=lock)
        if currency is None:
            raise PriceBookNotFoundError("Price book is unavailable.")
        if not isinstance(currency, str) or re.fullmatch(r"[A-Z]{3}", currency) is None:
            raise PriceBookOperationError("Stored price book currency is invalid.")
        if expected_currency is not None and currency != expected_currency:
            raise WorkPriceCurrencyChangedError("Price book currency changed.")
        return currency

    async def get_price(self, *, actor, book_id, price_id):
        _ids(book_id, price_id)
        async with self._operation(actor, READ) as transaction:
            currency = await self._book_currency(actor, book_id)
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=price_id)
            await self._authorize(actor, READ, transaction)
            return _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)

    async def get_cost(self, *, actor, book_id, price_id):
        _ids(book_id, price_id)
        async with self._operation(actor, COST_READ) as transaction:
            currency = await self._book_currency(actor, book_id)
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=price_id)
            await self._authorize(actor, COST_READ, transaction)
            price = _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)
            return _cost_state(row, price)

    async def list_prices(self, *, actor, book_id, limit=50, after_id=None):
        _ids(book_id)
        if (type(limit) is not int or not 1 <= limit <= 100
                or (after_id is not None and not isinstance(after_id, UUID))):
            raise PriceBookValidationError("Work price page is invalid.")
        async with self._operation(actor, READ) as transaction:
            currency = await self._book_currency(actor, book_id)
            rows = await self.repository.list_prices(
                tenant_id=actor.tenant_id, book_id=book_id, limit=limit + 1, after_id=after_id,
            )
            await self._authorize(actor, READ, transaction)
            prices = tuple(_state(row, tenant_id=actor.tenant_id, book_id=book_id,
                                  price_id=row["id"], currency=currency) for row in rows)
            ids = tuple(price.id for price in prices)
            if len(ids) > limit + 1 or ids != tuple(sorted(set(ids))) or (after_id and ids and ids[0] <= after_id):
                raise PriceBookOperationError("Stored work price page is invalid.")
            return WorkPricePage(prices[:limit], ids[limit - 1] if len(ids) > limit else None)

    async def create_price(
        self, *, actor, book_id, work_item_id, base_sell_price=None, internal_cost_unit=None,
        markup_percent=None, trace_id=None, manage_transaction=True, expected_currency=None,
    ):
        _ids(book_id, work_item_id)
        cost_fields = {}
        if markup_percent is None:
            if internal_cost_unit is not None:
                raise PriceBookValidationError("A cost-plus creation requires markup.")
            amount = _amount(base_sell_price)
        else:
            if base_sell_price is not None:
                raise PriceBookValidationError("A cost-plus sale price is derived.")
            cost, markup = _amount(internal_cost_unit), _amount(markup_percent)
            amount = _cost_plus_sale(cost, markup)
            cost_fields = {
                "pricing_model": "COST_PLUS", "internal_cost_unit": cost, "markup_percent": markup,
            }
        if type(manage_transaction) is not bool:
            raise PriceBookValidationError("Work price transaction mode is invalid.")
        async with self._operation(actor, EDIT) as transaction:
            if cost_fields:
                await self._authorize(actor, COST_EDIT, transaction)
            currency = await self._book_currency(actor, book_id, lock=True, expected_currency=expected_currency)
            exists = await self.repository.has_work_item(tenant_id=actor.tenant_id, work_item_id=work_item_id)
            await self._authorize(actor, EDIT, transaction)
            if cost_fields:
                await self._authorize(actor, COST_EDIT, transaction)
            if exists is not True:
                raise PriceBookNotFoundError("Organization work is unavailable.")
            price_id = uuid4()
            row = await self.repository.create_price(
                tenant_id=actor.tenant_id, price_id=price_id, book_id=book_id, work_item_id=work_item_id,
                amount=amount, created_by=actor.user_id, cost_fields=cost_fields,
            )
            if row is None:
                raise WorkPriceAlreadyExistsError("This work already has a price in the price book.")
            current = _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)
            if (current.created_by != actor.user_id or current.row_version != 1
                    or current.organization_work_item_id != work_item_id or current.base_sell_price != amount):
                raise PriceBookOperationError("Created work price differs.")
            changes = None
            if cost_fields:
                expected = WorkPriceCostState(current, cost, "COST_PLUS", markup)
                if _cost_state(row, current) != expected:
                    raise PriceBookOperationError("Created work cost differs.")
                changes = (
                    ConstructionAuditChange("base_sell_price", None, format(amount, "f")),
                    ConstructionAuditChange("pricing_model", None, "COST_PLUS"),
                    ConstructionAuditChange("internal_cost_unit", None, format(cost, "f")),
                    ConstructionAuditChange("markup_percent", None, format(markup, "f")),
                )
            await self._record_price_change(actor, current, None, trace_id, transaction, changes=changes)
            if cost_fields:
                await self._authorize(actor, COST_EDIT, transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkPriceChange(current, True)

    async def update_price(
        self, *, actor, book_id, price_id, expected_row_version, base_sell_price,
        trace_id=None, manage_transaction=True, pricing_model=None, expected_currency=None,
    ):
        _ids(book_id, price_id)
        amount = _amount(base_sell_price)
        if (type(manage_transaction) is not bool or type(expected_row_version) is not int
                or not 1 <= expected_row_version <= MAX_VERSION
                or pricing_model not in (None, "FIXED_SELL_PRICE")):
            raise PriceBookValidationError("Work price update is invalid.")
        async with self._operation(actor, EDIT) as transaction:
            if pricing_model is not None:
                await self._authorize(actor, COST_EDIT, transaction)
            currency = await self._book_currency(actor, book_id, lock=True, expected_currency=expected_currency)
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=price_id, for_update=True)
            await self._authorize(actor, EDIT, transaction)
            if pricing_model is not None:
                await self._authorize(actor, COST_EDIT, transaction)
            before = _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)
            require_expected_row_version(
                actual_row_version=before.row_version, expected_row_version=expected_row_version,
            )
            fields = {"base_sell_price": amount}
            previous_cost = None
            if row["pricing_model"] != "FIXED_SELL_PRICE":
                if pricing_model is None:
                    raise PriceBookValidationError("A cost-plus price requires a coordinated pricing update.")
                previous_cost = _cost_state(row, before)
                fields.update(pricing_model="FIXED_SELL_PRICE", markup_percent=None)
            if previous_cost is None and before.base_sell_price == amount:
                if manage_transaction:
                    await self.session.commit()
                return WorkPriceChange(before, False)
            if before.row_version == MAX_VERSION:
                raise PriceBookValidationError("Work price version is exhausted.")
            row = await self.repository.update_item(
                tenant_id=actor.tenant_id, item_id=price_id, expected_row_version=expected_row_version,
                fields=fields, as_of=max(self._now(), before.updated_at),
            )
            if row is None:
                raise ConstructionRowVersionConflictError()
            current = _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)
            if (current.row_version != before.row_version + 1 or current.base_sell_price != amount
                    or current.organization_work_item_id != before.organization_work_item_id
                    or current.created_by != before.created_by or current.created_at != before.created_at
                    or current.updated_at < before.updated_at):
                raise PriceBookOperationError("Updated work price differs.")
            changes = None
            if previous_cost is not None:
                expected = WorkPriceCostState(current, previous_cost.internal_cost_unit, "FIXED_SELL_PRICE", None)
                if _cost_state(row, current) != expected:
                    raise PriceBookOperationError("Updated fixed pricing model differs.")
                changes = (
                    ConstructionAuditChange("pricing_model", "COST_PLUS", "FIXED_SELL_PRICE"),
                    ConstructionAuditChange("markup_percent", format(previous_cost.markup_percent, "f"), None),
                )
                if before.base_sell_price != amount:
                    changes += (ConstructionAuditChange(
                        "base_sell_price", format(before.base_sell_price, "f"), format(amount, "f"),
                    ),)
            await self._record_price_change(actor, current, before, trace_id, transaction, changes=changes)
            if pricing_model is not None:
                await self._authorize(actor, COST_EDIT, transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkPriceChange(current, True)

    async def update_fixed_cost(
        self, *, actor, book_id, price_id, expected_row_version, internal_cost_unit,
        trace_id=None, manage_transaction=True, expected_currency=None,
    ):
        cost = None if internal_cost_unit is None else _amount(internal_cost_unit)
        return await self._update_cost(
            actor=actor, book_id=book_id, price_id=price_id, expected_row_version=expected_row_version,
            cost=cost, trace_id=trace_id, manage_transaction=manage_transaction,
            expected_currency=expected_currency,
        )

    async def update_cost_plus(
        self, *, actor, book_id, price_id, expected_row_version, internal_cost_unit, markup_percent,
        trace_id=None, manage_transaction=True, expected_currency=None,
    ):
        cost, markup = _amount(internal_cost_unit), _amount(markup_percent)
        sale = _cost_plus_sale(cost, markup)
        return await self._update_cost(
            actor=actor, book_id=book_id, price_id=price_id, expected_row_version=expected_row_version,
            cost=cost, markup=markup, sale=sale, trace_id=trace_id, manage_transaction=manage_transaction,
            expected_currency=expected_currency,
        )

    async def _update_cost(
        self, *, actor, book_id, price_id, expected_row_version, cost, trace_id, manage_transaction,
        markup=None, sale=None, expected_currency=None,
    ):
        _ids(book_id, price_id)
        cost_plus = sale is not None
        if (type(manage_transaction) is not bool or type(expected_row_version) is not int
                or not 1 <= expected_row_version <= MAX_VERSION):
            raise PriceBookValidationError("Work cost update is invalid.")

        async with self._operation(actor, COST_EDIT) as transaction:
            if cost_plus:
                await self._authorize(actor, EDIT, transaction)
            currency = await self._book_currency(actor, book_id, lock=True, expected_currency=expected_currency)
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=price_id, for_update=True)
            await self._authorize(actor, COST_EDIT, transaction)
            if cost_plus:
                await self._authorize(actor, EDIT, transaction)
            before = _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)
            require_expected_row_version(
                actual_row_version=before.row_version, expected_row_version=expected_row_version,
            )
            previous = _cost_state(row, before)
            if not cost_plus and previous.pricing_model != "FIXED_SELL_PRICE":
                raise PriceBookValidationError("A cost-plus price requires a coordinated pricing update.")

            model = "COST_PLUS" if cost_plus else "FIXED_SELL_PRICE"
            base_sell_price = sale if cost_plus else before.base_sell_price
            previous_fields = {
                "internal_cost_unit": previous.internal_cost_unit,
                "pricing_model": previous.pricing_model,
                "markup_percent": previous.markup_percent,
                "base_sell_price": before.base_sell_price,
            }
            requested_fields = {
                "internal_cost_unit": cost, "pricing_model": model,
                "markup_percent": markup, "base_sell_price": base_sell_price,
            }
            fields = {key: value for key, value in requested_fields.items() if value != previous_fields[key]}
            if not fields:
                if manage_transaction:
                    await self.session.commit()
                return WorkPriceCostChange(previous, False)
            if before.row_version == MAX_VERSION:
                raise PriceBookValidationError("Work price version is exhausted.")

            as_of = max(self._now(), before.updated_at)
            row = await self.repository.update_item(
                tenant_id=actor.tenant_id, item_id=price_id, expected_row_version=expected_row_version,
                fields=fields, as_of=as_of,
            )
            if row is None:
                raise ConstructionRowVersionConflictError()
            current = _state(row, tenant_id=actor.tenant_id, book_id=book_id, price_id=price_id, currency=currency)
            result = _cost_state(row, current)
            expected = before.model_copy(update={
                "row_version": before.row_version + 1, "updated_at": as_of, "base_sell_price": base_sell_price,
            })
            if result != WorkPriceCostState(expected, cost, model, markup):
                raise PriceBookOperationError("Updated work cost differs.")

            def audit_value(value):
                return format(value, "f") if isinstance(value, Decimal) else value

            changes = tuple(
                ConstructionAuditChange(key, audit_value(previous_fields[key]), audit_value(value))
                for key, value in fields.items()
            )
            await self._record_price_change(
                actor, current, before, trace_id, transaction, permission=COST_EDIT, changes=changes,
            )
            if cost_plus:
                await self._authorize(actor, EDIT, transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkPriceCostChange(result, True)

    async def _record_price_change(
        self, actor, current, before, trace_id, transaction, *, permission=EDIT, changes=None,
    ):
        self._same_transaction(transaction)
        if changes is None:
            changes = (ConstructionAuditChange(
                "base_sell_price", None if before is None else format(before.base_sell_price, "f"),
                format(current.base_sell_price, "f"),
            ),)
        await self.audit.record_operation(
            actor=actor, entity_type="construction_work_price", entity_id=current.id,
            event_type="construction_work_price_created" if before is None else "construction_work_price_updated",
            operation="create" if before is None else "update", trace_id=trace_id,
            changes=changes,
            details={
                "price_book_id": str(current.price_book_id),
                "organization_work_item_id": str(current.organization_work_item_id),
                "currency": current.currency,
                "row_version": current.row_version,
                "previous_row_version": None if before is None else before.row_version,
            },
        )
        await self._authorize(actor, permission, transaction)


def build_construction_work_price_service(*, session, now_provider=None):
    from database.repositories.construction import ConstructionAccessRepository
    from database.repositories.construction.construction_work_prices import ConstructionWorkPriceRepository
    from database.repositories.event import EventRepository
    from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository

    return ConstructionWorkPriceService(
        session=session, repository=ConstructionWorkPriceRepository(session),
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), now_provider=now_provider,
    )
