"""Atomic CON-025 mutations with encrypted replay receipts."""
import json
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from services.api_idempotency import build_api_idempotency_service, hash_request_payload
from services.construction.construction_price_book_workflow import (
    PriceBookKeyedWorkflow, PriceBookWriteAuthority, encode_receipt,
)
from services.construction.construction_price_books import (
    COST_EDIT, EDIT, MAX_VERSION, PriceBookOperationError, PriceBookValidationError,
)
from services.construction.construction_pricing_profile_workflow import _decimal_text
from services.construction.construction_work_prices import (
    ConstructionWorkPriceService, WorkPriceChange, WorkPriceCostChange, WorkPriceState, _amount, _ids,
)

CREATE = "construction.work_price.create"
UPDATE = "construction.work_price.update"


class WorkCostWriteAuthority(PriceBookWriteAuthority):
    def __init__(self, service, *, cost_plus):
        super().__init__(service)
        self.cost_plus = cost_plus

    async def _authorize(self, actor):
        transaction = self.session.get_transaction()
        await self.service._authorize(actor, COST_EDIT, transaction)
        if self.cost_plus:
            await self.service._authorize(actor, EDIT, transaction)

    @asynccontextmanager
    async def _operation(self, actor, *, write):
        async with self.service._operation(actor, COST_EDIT) as transaction:
            if self.cost_plus:
                await self.service._authorize(actor, EDIT, transaction)
            yield transaction


class WorkPriceKeyedWorkflow(PriceBookKeyedWorkflow):
    operation_namespace = "work_price"
    resource_name = "work price"


class WorkPriceReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1]
    user_id: UUID
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    price: WorkPriceState
    changed: bool


def decode_receipt(payload, *, actor, request):
    try:
        receipt = WorkPriceReceipt.model_validate_json(json.dumps(payload, allow_nan=False))
        price = receipt.price
        if (
            receipt.model_dump(mode="json") != payload
            or receipt.user_id != actor.user_id or price.tenant_id != actor.tenant_id
            or str(price.price_book_id) != request["book_id"] or price.updated_at < price.created_at
            or receipt.request_hash != hash_request_payload(request)
            or ("expected_currency" in request and price.currency != request["expected_currency"])
            or (request["amount"] is not None
                and _decimal_text(_amount(price.base_sell_price)) != request["amount"])
        ):
            raise ValueError()
        if request["price_id"] is None:
            if (not receipt.changed or price.created_by != actor.user_id or price.row_version != 1
                    or str(price.organization_work_item_id) != request["work_item_id"]):
                raise ValueError()
        elif (
            str(price.id) != request["price_id"]
            or price.row_version != request["expected_row_version"] + int(receipt.changed)
        ):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise PriceBookOperationError("Work price receipt is invalid.") from None
    return WorkPriceChange(price, receipt.changed)


class ConstructionWorkPriceWorkflow:
    def __init__(self, *, session, service, idempotency_service):
        if not isinstance(service, ConstructionWorkPriceService) or service.session is not session:
            raise ValueError("Work price workflow requires a shared Construction transaction.")
        self.service = service
        authority = PriceBookWriteAuthority(service)
        self.runners = {
            operation: WorkPriceKeyedWorkflow(
                session=session, authorizer=authority, idempotency_service=idempotency_service,
                operation=operation, response_status=status,
                encode_result=encode_receipt, decode_result=decode_receipt,
            )
            for operation, status in ((CREATE, 201), (UPDATE, 200))
        }

        self.cost_runners = {
            cost_plus: WorkPriceKeyedWorkflow(
                session=session, authorizer=WorkCostWriteAuthority(service, cost_plus=cost_plus),
                idempotency_service=idempotency_service, operation=UPDATE, response_status=200,
                encode_result=encode_receipt, decode_result=decode_receipt,
            )
            for cost_plus in (False, True)
        }

        self.cost_create_runner = WorkPriceKeyedWorkflow(
            session=session, authorizer=WorkCostWriteAuthority(service, cost_plus=True),
            idempotency_service=idempotency_service, operation=CREATE, response_status=201,
            encode_result=encode_receipt, decode_result=decode_receipt,
        )

    async def create_price(
        self, *, actor, book_id, work_item_id, base_sell_price, idempotency_key, trace_id=None, expected_currency=None,
    ):
        _ids(book_id, work_item_id)
        return await self._write(
            actor=actor, book_id=book_id, work_item_id=work_item_id, amount=_amount(base_sell_price),
            idempotency_key=idempotency_key, trace_id=trace_id, expected_currency=expected_currency,
        )

    async def create_cost_plus(
        self, *, actor, book_id, work_item_id, internal_cost_unit, markup_percent,
        idempotency_key, trace_id=None, expected_currency=None,
    ):
        _ids(book_id, work_item_id)
        return await self._write(
            actor=actor, book_id=book_id, work_item_id=work_item_id, amount=None,
            idempotency_key=idempotency_key, trace_id=trace_id, expected_currency=expected_currency,
            cost_fields={"internal_cost_unit": _amount(internal_cost_unit), "markup_percent": _amount(markup_percent)},
        )

    async def update_price(self, *, actor, book_id, price_id, expected_row_version, base_sell_price,
                           idempotency_key, trace_id=None, pricing_model=None, expected_currency=None):
        _ids(book_id, price_id)
        if type(expected_row_version) is not int or not 1 <= expected_row_version <= MAX_VERSION:
            raise PriceBookValidationError("Work price version is invalid.")
        return await self._write(
            actor=actor, book_id=book_id, price_id=price_id, expected_row_version=expected_row_version,
            amount=_amount(base_sell_price), idempotency_key=idempotency_key, trace_id=trace_id,
            pricing_model=pricing_model, expected_currency=expected_currency,
        )

    async def update_cost(
        self, *, actor, book_id, price_id, expected_row_version, internal_cost_unit,
        idempotency_key, trace_id=None, markup_percent=None, expected_currency=None,
    ):
        _ids(book_id, price_id)
        if type(expected_row_version) is not int or not 1 <= expected_row_version <= MAX_VERSION:
            raise PriceBookValidationError("Work price version is invalid.")
        cost = None if internal_cost_unit is None else _amount(internal_cost_unit)
        fields = {"internal_cost_unit": cost}
        if markup_percent is not None:
            fields["internal_cost_unit"] = _amount(cost)
            fields["markup_percent"] = _amount(markup_percent)
        return await self._write(
            actor=actor, book_id=book_id, price_id=price_id, expected_row_version=expected_row_version,
            amount=None, cost_fields=fields, idempotency_key=idempotency_key, trace_id=trace_id,
            expected_currency=expected_currency,
        )

    async def _write(self, *, actor, book_id, amount, idempotency_key, trace_id,
                     work_item_id=None, price_id=None, expected_row_version=None,
                     cost_fields=None, pricing_model=None, expected_currency=None):
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 255:
            raise PriceBookValidationError("Work price idempotency key is invalid.")
        request = {
            "book_id": str(book_id),
            "work_item_id": str(work_item_id) if work_item_id is not None else None,
            "price_id": str(price_id) if price_id is not None else None,
            "expected_row_version": expected_row_version,
            "amount": _decimal_text(amount) if amount is not None else None,
        }
        cost_plus = False
        if cost_fields is not None:
            request["cost_fields"] = {
                name: None if value is None else _decimal_text(value) for name, value in cost_fields.items()
            }
            cost_plus = "markup_percent" in cost_fields
        if pricing_model is not None:
            request["pricing_model"] = pricing_model
        if expected_currency is not None:
            request["expected_currency"] = expected_currency
        request_hash = hash_request_payload(request)

        async def perform():
            options = dict(actor=actor, book_id=book_id, trace_id=trace_id, manage_transaction=False)
            if expected_currency is not None:
                options["expected_currency"] = expected_currency
            if cost_fields is not None and price_id is None:
                result = await self.service.create_price(work_item_id=work_item_id, **cost_fields, **options)
            elif cost_fields is not None:
                update = self.service.update_cost_plus if cost_plus else self.service.update_fixed_cost
                saved = await update(
                    price_id=price_id, expected_row_version=expected_row_version,
                    **cost_fields, **options,
                )
                if not isinstance(saved, WorkPriceCostChange):
                    raise PriceBookOperationError("Work cost result is invalid.")
                result = WorkPriceChange(saved.cost.price, saved.changed)
            elif price_id is None:
                result = await self.service.create_price(
                    work_item_id=work_item_id, base_sell_price=amount, **options,
                )
            else:
                result = await self.service.update_price(
                    price_id=price_id, expected_row_version=expected_row_version, base_sell_price=amount,
                    pricing_model=pricing_model, **options,
                )
            if not isinstance(result, WorkPriceChange) or type(result.changed) is not bool:
                raise PriceBookOperationError("Work price result is invalid.")
            return WorkPriceReceipt(
                schema_version=1, user_id=actor.user_id, request_hash=request_hash,
                price=result.price, changed=result.changed,
            )

        if pricing_model is not None:
            runner = self.cost_runners[True]
        elif cost_fields is None:
            runner = self.runners[CREATE if price_id is None else UPDATE]
        elif price_id is None:
            runner = self.cost_create_runner
        else:
            runner = self.cost_runners[cost_plus]
        return await runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


def build_construction_work_price_workflow(*, service, idempotency_encryption_key):
    return ConstructionWorkPriceWorkflow(
        session=service.session, service=service,
        idempotency_service=build_api_idempotency_service(service.session, encryption_key=idempotency_encryption_key),
    )
