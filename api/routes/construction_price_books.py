"""Manage price books for the current Construction organization."""
import base64
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictStr

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from api.settings import ApiConfigurationError, ApiIdempotencySettings
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_price_book_workflow import (
    PriceBookKeyReusedError, PriceBookWriteInProgressError, build_construction_price_book_workflow,
)
from services.construction.construction_price_books import (
    EDIT, READ, PriceBookChange, PriceBookDefinition, PriceBookNotFoundError, PriceBookPage,
    PriceBookState, PriceBookValidationError, build_construction_price_book_service,
)

CURSOR_PREFIX = b"PB\x01"
CURSOR_LENGTH = 68


def parse_date(value):
    if type(value) is date:
        return value
    if not isinstance(value, str):
        raise ValueError("Use YYYY-MM-DD.")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Use YYYY-MM-DD.")
    return parsed


CalendarDate = Annotated[date, BeforeValidator(parse_date)]
CurrencyCode = Annotated[StrictStr, Field(pattern=r"^[A-Z]{3}$")]


class PriceBookCreate(PriceBookDefinition):
    model_config = ConfigDict(strict=False)
    name: StrictStr
    currency: CurrencyCode
    region_name: StrictStr | None = None
    valid_from: CalendarDate
    valid_until: CalendarDate
    active: StrictBool


class PriceBookPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: SettingsVersion
    name: StrictStr | None = None
    currency: CurrencyCode | None = None
    country_id: UUID | None = None
    region_name: StrictStr | None = None
    city_id: UUID | None = None
    valid_from: CalendarDate | None = None
    valid_until: CalendarDate | None = None
    active: StrictBool | None = None


class PriceBookData(PriceBookDefinition):
    id: UUID
    row_version: SettingsVersion


class PriceBookWriteData(PriceBookData):
    changed: StrictBool


class PriceBookEnvelope(BaseModel):
    data: PriceBookData
    meta: dict
    request_id: str


class PriceBookWriteEnvelope(PriceBookEnvelope):
    data: PriceBookWriteData


class PriceBookPagination(BaseModel):
    next_cursor: str | None


class PriceBookPageMeta(BaseModel):
    pagination: PriceBookPagination


class PriceBookListEnvelope(BaseModel):
    data: list[PriceBookData]
    meta: PriceBookPageMeta
    request_id: str


def cursor_for(actor, book_id):
    return base64.urlsafe_b64encode(
        CURSOR_PREFIX + actor.tenant_id.bytes + actor.user_id.bytes + book_id.bytes,
    ).decode("ascii")


def cursor_position(actor, cursor):
    if cursor is None:
        return None
    try:
        data = base64.b64decode(cursor, altchars=b"-_", validate=True)
        book_id = UUID(bytes=data[-16:])
        if cursor_for(actor, book_id) != cursor:
            raise ValueError()
        return book_id
    except ValueError:
        raise PriceBookValidationError("Invalid price book cursor.") from None


def public_book(book, actor, book_id=None):
    if (not isinstance(book, PriceBookState) or book.tenant_id != actor.tenant_id
            or (book_id is not None and book.id != book_id)):
        raise ValueError("Price book response context differs.")
    return PriceBookData.model_validate(book.model_dump(include=set(PriceBookData.model_fields)))


def route_error(error):
    if isinstance(error, (ConstructionScopeDeniedError, ConstructionPermissionDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Price book access is unavailable.")
    if isinstance(error, PriceBookNotFoundError):
        return ApiHttpError(status_code=404, code="not_found", message="Price book is unavailable.")
    if isinstance(error, PriceBookValidationError):
        return ApiHttpError(status_code=422, code="validation_error", message="Price book request is invalid.")
    if isinstance(error, ConstructionRowVersionConflictError):
        return ApiHttpError(status_code=409, code=error.code, message=str(error))
    if isinstance(error, PriceBookKeyReusedError):
        return ApiHttpError(status_code=409, code="IDEMPOTENCY_KEY_REUSED", message="Idempotency key was reused.")
    if isinstance(error, PriceBookWriteInProgressError):
        return ApiHttpError(status_code=409, code="idempotency_in_progress", message="Price book write is processing.")
    return ApiHttpError(status_code=500, code="internal_error", message="Price book operation failed.")


def respond(request, response, data, meta=None):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


def check_query(request, fields=()):
    params = request.query_params
    if set(params).difference(fields) or any(len(params.getlist(name)) != 1 for name in params):
        raise PriceBookValidationError("Invalid price book query.")


def require_price_book_key(
    request: Request, key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
):
    try:
        check_query(request)
        if len(request.headers.getlist("Idempotency-Key")) != 1 or not key.strip():
            raise PriceBookValidationError("Invalid price book idempotency key.")
    except PriceBookValidationError as error:
        raise route_error(error) from None
    return key


def get_price_book_service(
    session=Depends(get_construction_scoped_session), platform_session=Depends(get_api_session),
):
    return build_construction_price_book_service(session=session, platform_session=platform_session)


def get_price_book_workflow(
    _key=Depends(require_price_book_key), service=Depends(get_price_book_service),
):
    try:
        settings = ApiIdempotencySettings.from_env()
        return build_construction_price_book_workflow(service=service, idempotency_encryption_key=settings.encryption_key)
    except (ApiConfigurationError, TypeError, ValueError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Price book write runtime is unavailable.",
        ) from None


router = ConstructionAPIRouter(prefix="/construction/settings/price-books", dependencies=[
    Depends(get_current_actor),
    Depends(require_suite("construction", error_code="MODULE_DISABLED")),
    Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
], responses={
    401: {"description": "Authentication required"},
    403: {"description": "Module disabled or permission required"},
    422: {"description": "validation_error"},
    500: {"description": "internal_error"},
})
read_permission = require_construction_permission(READ)
edit_permission = require_construction_permission(EDIT)
NOT_FOUND = {404: {"description": "not_found"}}
WRITE_ERRORS = {
    409: {"description": "ROW_VERSION_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"},
    503: {"description": "service_unavailable"},
}


@router.get("", response_model=PriceBookListEnvelope, dependencies=[Depends(read_permission)])
async def list_price_books(
    request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=CURSOR_LENGTH, max_length=CURSOR_LENGTH),
    actor=Depends(get_current_actor), service=Depends(get_price_book_service),
):
    try:
        check_query(request, ("limit", "cursor"))
        page = await service.list_books(actor=actor, limit=limit, after_id=cursor_position(actor, cursor))
        if not isinstance(page, PriceBookPage) or len(page.items) > limit:
            raise ValueError("Invalid price book page.")
        data = [public_book(book, actor) for book in page.items]
        continuation = None
        if page.next_after_id is not None:
            if len(data) != limit or data[-1].id != page.next_after_id:
                raise ValueError("Invalid price book continuation.")
            continuation = cursor_for(actor, page.next_after_id)
    except Exception as error:
        raise route_error(error) from None
    return respond(request, response, data, {"pagination": {"next_cursor": continuation}})


@router.get("/{book_id}", response_model=PriceBookEnvelope,
            dependencies=[Depends(read_permission)], responses=NOT_FOUND)
async def get_price_book(
    book_id: UUID, request: Request, response: Response,
    actor=Depends(get_current_actor), service=Depends(get_price_book_service),
):
    try:
        check_query(request)
        data = public_book(await service.get_book(actor=actor, book_id=book_id), actor, book_id)
    except Exception as error:
        raise route_error(error) from None
    return respond(request, response, data)


def public_write(result, actor, book_id=None):
    if not isinstance(result, PriceBookChange) or type(result.changed) is not bool:
        raise ValueError("Price book write response differs.")
    data = public_book(result.book, actor, book_id)
    return PriceBookWriteData.model_validate(data.model_dump() | {"changed": result.changed})


@router.post("", status_code=201, response_model=PriceBookWriteEnvelope,
             dependencies=[Depends(edit_permission)], responses=WRITE_ERRORS)
async def create_price_book(
    body: PriceBookCreate, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_price_book_key),
    workflow=Depends(get_price_book_workflow),
):
    try:
        result = await workflow.create_book(
            actor=actor, fields=body.model_dump(), idempotency_key=key, trace_id=request.state.request_id,
        )
        data = public_write(result, actor)
    except Exception as error:
        raise route_error(error) from None
    return respond(request, response, data)


@router.patch("/{book_id}", response_model=PriceBookWriteEnvelope,
              dependencies=[Depends(edit_permission)], responses=NOT_FOUND | WRITE_ERRORS)
async def update_price_book(
    book_id: UUID, body: PriceBookPatch, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_price_book_key),
    workflow=Depends(get_price_book_workflow),
):
    try:
        result = await workflow.update_book(
            actor=actor, book_id=book_id, expected_row_version=body.expected_row_version,
            fields=body.model_dump(exclude_unset=True, exclude={"expected_row_version"}),
            idempotency_key=key, trace_id=request.state.request_id,
        )
        data = public_write(result, actor, book_id)
    except Exception as error:
        raise route_error(error) from None
    return respond(request, response, data)
