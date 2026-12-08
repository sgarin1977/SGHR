"""Work prices scoped to an organization price book."""
import base64
from decimal import Decimal, DecimalException
from typing import Literal
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.errors import ApiHttpError
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from api.routes.construction_calculation_settings import CurrencyText, DecimalText
from api.routes.construction_price_books import (
    PriceBookPageMeta, WRITE_ERRORS, check_query, require_price_book_key, respond, route_error,
)
from api.settings import ApiConfigurationError, ApiIdempotencySettings
from services.construction.construction_price_books import EDIT, READ, PriceBookValidationError
from services.construction.construction_work_price_workflow import build_construction_work_price_workflow
from services.construction.construction_work_prices import (
    WorkPriceAlreadyExistsError, WorkPriceChange, WorkPriceCostState, WorkPriceCurrencyChangedError,
    WorkPricePage, WorkPriceState,
    build_construction_work_price_service,
)

CURSOR_PREFIX = b"WP\x01"
CURSOR_LENGTH = 92


class WorkPriceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_work_item_id: UUID
    base_sell_price: DecimalText
    expected_currency: CurrencyText | None = None


class WorkCostPlusCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_work_item_id: UUID
    pricing_model: Literal["COST_PLUS"]
    internal_cost_unit: DecimalText
    markup_percent: DecimalText
    expected_currency: CurrencyText | None = None


class WorkPriceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: SettingsVersion
    base_sell_price: DecimalText
    expected_currency: CurrencyText | None = None


class WorkFixedPriceUpdateRequest(WorkPriceUpdateRequest):
    pricing_model: Literal["FIXED_SELL_PRICE"]


class WorkCostUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: SettingsVersion
    internal_cost_unit: DecimalText | None
    expected_currency: CurrencyText | None = None


class WorkCostPlusUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: SettingsVersion
    pricing_model: Literal["COST_PLUS"]
    internal_cost_unit: DecimalText
    markup_percent: DecimalText
    expected_currency: CurrencyText | None = None


class WorkPriceData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: UUID
    price_book_id: UUID
    organization_work_item_id: UUID
    base_sell_price: DecimalText
    currency: StrictStr
    row_version: SettingsVersion


class WorkPriceWriteData(WorkPriceData):
    changed: StrictBool


class WorkPriceEnvelope(BaseModel):
    data: WorkPriceData
    meta: dict
    request_id: str


class WorkPriceWriteEnvelope(WorkPriceEnvelope):
    data: WorkPriceWriteData


class WorkPriceListEnvelope(BaseModel):
    data: list[WorkPriceData]
    meta: PriceBookPageMeta
    request_id: str


def cursor_for(actor, book_id, price_id):
    return base64.urlsafe_b64encode(
        CURSOR_PREFIX + actor.tenant_id.bytes + actor.user_id.bytes + book_id.bytes + price_id.bytes,
    ).decode("ascii")


def cursor_position(actor, book_id, cursor):
    if cursor is None:
        return None
    try:
        data = base64.b64decode(cursor, altchars=b"-_", validate=True)
        price_id = UUID(bytes=data[-16:])
        if cursor_for(actor, book_id, price_id) != cursor:
            raise ValueError()
        return price_id
    except ValueError:
        raise PriceBookValidationError("Invalid work price cursor.") from None


def public_price(price, actor, book_id, price_id=None):
    if (not isinstance(price, WorkPriceState) or price.tenant_id != actor.tenant_id
            or price.price_book_id != book_id or (price_id is not None and price.id != price_id)):
        raise ValueError("Work price response context differs.")
    data = price.model_dump(include=set(WorkPriceData.model_fields))
    return WorkPriceData.model_validate(data | {"base_sell_price": format(price.base_sell_price, "f")})


def public_write(result, actor, book_id, price_id=None):
    if not isinstance(result, WorkPriceChange) or type(result.changed) is not bool:
        raise ValueError("Work price write response differs.")
    data = public_price(result.price, actor, book_id, price_id)
    return WorkPriceWriteData.model_validate(data.model_dump() | {"changed": result.changed})


def work_price_error(error):
    if isinstance(error, WorkPriceCurrencyChangedError):
        return ApiHttpError(
            status_code=409, code="PRICE_BOOK_CURRENCY_CHANGED", message="Price book currency changed.",
        )
    if isinstance(error, WorkPriceAlreadyExistsError):
        return ApiHttpError(
            status_code=409, code="WORK_PRICE_ALREADY_EXISTS", message="This work already has a price in the price book.",
        )
    if isinstance(error, DecimalException):
        return route_error(PriceBookValidationError())
    mapped = route_error(error)
    if mapped.status_code == 500:
        return ApiHttpError(status_code=500, code="internal_error", message="Work price operation failed.")
    return mapped


def get_work_price_service(session=Depends(get_construction_scoped_session)):
    return build_construction_work_price_service(session=session)


def get_work_price_workflow(
    _key=Depends(require_price_book_key), service=Depends(get_work_price_service),
):
    try:
        settings = ApiIdempotencySettings.from_env()
        return build_construction_work_price_workflow(service=service, idempotency_encryption_key=settings.encryption_key)
    except (ApiConfigurationError, TypeError, ValueError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Work price write runtime is unavailable.",
        ) from None


router = ConstructionAPIRouter(prefix="/construction/settings/price-books/{book_id}/work-prices", dependencies=[
    Depends(get_current_actor),
    Depends(require_suite("construction", error_code="MODULE_DISABLED")),
    Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
], responses={
    401: {"description": "Authentication required"},
    403: {"description": "Module disabled or permission required"},
    404: {"description": "not_found"},
    422: {"description": "validation_error"},
    500: {"description": "internal_error"},
})
read_permission = require_construction_permission(READ)
edit_permission = require_construction_permission(EDIT)
WORK_PRICE_WRITE_ERRORS = WRITE_ERRORS | {
    409: {"description": WRITE_ERRORS[409]["description"] + " or WORK_PRICE_ALREADY_EXISTS or PRICE_BOOK_CURRENCY_CHANGED"},
}
WORK_PRICE_UPDATE_ERRORS = WRITE_ERRORS | {
    409: {"description": WRITE_ERRORS[409]["description"] + " or PRICE_BOOK_CURRENCY_CHANGED"},
}


@router.get("", response_model=WorkPriceListEnvelope, dependencies=[Depends(read_permission)])
async def list_work_prices(
    book_id: UUID, request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=CURSOR_LENGTH, max_length=CURSOR_LENGTH),
    actor=Depends(get_current_actor), service=Depends(get_work_price_service),
):
    try:
        check_query(request, ("limit", "cursor"))
        page = await service.list_prices(
            actor=actor, book_id=book_id, limit=limit, after_id=cursor_position(actor, book_id, cursor),
        )
        if not isinstance(page, WorkPricePage) or len(page.items) > limit:
            raise ValueError("Invalid work price page.")
        data = [public_price(price, actor, book_id) for price in page.items]
        continuation = None
        if page.next_after_id is not None:
            if len(data) != limit or data[-1].id != page.next_after_id:
                raise ValueError("Invalid work price continuation.")
            continuation = cursor_for(actor, book_id, page.next_after_id)
    except Exception as error:
        raise work_price_error(error) from None
    return respond(request, response, data, {"pagination": {"next_cursor": continuation}})


@router.get("/{price_id}", response_model=WorkPriceEnvelope, dependencies=[Depends(read_permission)])
async def get_work_price(
    book_id: UUID, price_id: UUID, request: Request, response: Response,
    include_cost: Literal["true", "false"] = Query(
        default="false", description="Include internal pricing fields with construction.costs.read.",
    ),
    actor=Depends(get_current_actor), service=Depends(get_work_price_service),
):
    try:
        check_query(request, ("include_cost",))
        meta = None
        if include_cost == "true":
            cost = await service.get_cost(actor=actor, book_id=book_id, price_id=price_id)
            if not isinstance(cost, WorkPriceCostState):
                raise ValueError("Work cost response context differs.")
            price = cost.price
            meta = {"cost": {
                "pricing_model": cost.pricing_model,
                "internal_cost_unit": None if cost.internal_cost_unit is None else format(cost.internal_cost_unit, "f"),
                "markup_percent": None if cost.markup_percent is None else format(cost.markup_percent, "f"),
            }}
        else:
            price = await service.get_price(actor=actor, book_id=book_id, price_id=price_id)
        data = public_price(price, actor, book_id, price_id)
    except Exception as error:
        raise work_price_error(error) from None
    return respond(request, response, data, meta)


@router.post("", status_code=201, response_model=WorkPriceWriteEnvelope,
             dependencies=[Depends(edit_permission)], responses=WORK_PRICE_WRITE_ERRORS)
async def create_work_price(
    book_id: UUID, body: WorkPriceCreateRequest | WorkCostPlusCreateRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_price_book_key),
    workflow=Depends(get_work_price_workflow),
):
    try:
        options = dict(
            actor=actor, book_id=book_id, work_item_id=body.organization_work_item_id,
            idempotency_key=key, trace_id=request.state.request_id,
        )
        if body.expected_currency is not None:
            options["expected_currency"] = body.expected_currency
        if isinstance(body, WorkCostPlusCreateRequest):
            result = await workflow.create_cost_plus(
                internal_cost_unit=Decimal(body.internal_cost_unit), markup_percent=Decimal(body.markup_percent),
                **options,
            )
        else:
            result = await workflow.create_price(base_sell_price=Decimal(body.base_sell_price), **options)
        data = public_write(result, actor, book_id)
    except Exception as error:
        raise work_price_error(error) from None
    return respond(request, response, data)


@router.patch("/{price_id}", response_model=WorkPriceWriteEnvelope,
              dependencies=[Depends(edit_permission)], responses=WORK_PRICE_UPDATE_ERRORS)
async def update_work_price(
    book_id: UUID, price_id: UUID,
    body: WorkPriceUpdateRequest | WorkFixedPriceUpdateRequest | WorkCostUpdateRequest | WorkCostPlusUpdateRequest,
    request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_price_book_key),
    workflow=Depends(get_work_price_workflow),
):
    try:
        options = dict(
            actor=actor, book_id=book_id, price_id=price_id, expected_row_version=body.expected_row_version,
            idempotency_key=key, trace_id=request.state.request_id,
        )
        if body.expected_currency is not None:
            options["expected_currency"] = body.expected_currency
        if isinstance(body, WorkPriceUpdateRequest):
            model = body.pricing_model if isinstance(body, WorkFixedPriceUpdateRequest) else None
            result = await workflow.update_price(
                base_sell_price=Decimal(body.base_sell_price), pricing_model=model, **options,
            )
        else:
            cost = None if body.internal_cost_unit is None else Decimal(body.internal_cost_unit)
            markup = Decimal(body.markup_percent) if isinstance(body, WorkCostPlusUpdateRequest) else None
            result = await workflow.update_cost(internal_cost_unit=cost, markup_percent=markup, **options)
        data = public_write(result, actor, book_id, price_id)
    except Exception as error:
        raise work_price_error(error) from None
    return respond(request, response, data)
