"""Booking and message endpoints for the trusted Telegram transport."""
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.auth import invalid_token_error
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.marketplace_chat_notifications import notify_chat_message
from api.pagination import decode_page_cursor, encode_page_cursor
from api.responses import success_envelope
from api.routes.marketplace_rental_listings import require_rental_bot_principal
from services.api_platform_principal import ApiPlatformPrincipal, ApiPlatformPrincipalOperationError
from services.marketplace_rental_bookings import (
    BookingAccessError, BookingDateConflict, BookingDecisionInput, BookingInputError, BookingListItem,
    BookingMessageConflict, BookingMessageInput, BookingMessageView, BookingNotFoundError,
    BookingRequestInput, BookingRole, BookingStateConflict, BookingView, MarketplaceRentalBookingService,
)

from services.marketplace_rental_search import RentalListingLanguage

router = APIRouter(prefix="/platform/bot/marketplace/rental-bookings", include_in_schema=False)


def get_rental_booking_service(session=Depends(get_api_session)):
    return MarketplaceRentalBookingService(session)


Principal = Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)]
Service = Annotated[MarketplaceRentalBookingService, Depends(get_rental_booking_service)]


class BookingQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: BookingRole = "guest"
    language: RentalListingLanguage | None = None
    limit: int = Field(default=10, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class MessageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=20, ge=1, le=50)
    before_id: UUID | None = None


class BookingListResponse(BaseModel):
    data: tuple[BookingListItem, ...]
    meta: dict
    request_id: str


class BookingResponse(BaseModel):
    data: BookingView
    meta: dict
    request_id: str


class MessageListResponse(BaseModel):
    data: tuple[BookingMessageView, ...]
    meta: dict
    request_id: str


class MessageResponse(BaseModel):
    data: BookingMessageView
    meta: dict
    request_id: str


@contextmanager
def translate_booking_errors():
    try:
        yield
    except BookingAccessError:
        raise invalid_token_error() from None
    except BookingNotFoundError:
        raise ApiHttpError(status_code=404, code="not_found", message="Booking not found.") from None
    except BookingInputError:
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid booking request.") from None
    except BookingDateConflict:
        raise ApiHttpError(status_code=409, code="booking_dates_unavailable", message="These dates are already booked.") from None
    except BookingStateConflict:
        raise ApiHttpError(status_code=409, code="booking_state_conflict", message="Booking changed.") from None
    except BookingMessageConflict:
        raise ApiHttpError(status_code=409, code="message_conflict", message="Message identifier already used.") from None
    except (ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(status_code=503, code="service_unavailable", message="Bookings are unavailable.") from None


def booking_envelope(request, response, *, data, meta=None):
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


@router.get("", response_model=BookingListResponse)
async def list_bookings(request: Request, response: Response, principal: Principal, service: Service,
                        query: Annotated[BookingQuery, Query()]):
    with translate_booking_errors():
        page = decode_page_cursor(query.cursor)
        data, has_more = await service.list_bookings(
            principal=principal, role=query.role, page=page, limit=query.limit, language=query.language,
        )
    return booking_envelope(request, response, data=data, meta={
        "next_cursor": encode_page_cursor(page + 1) if has_more else None,
    })


@router.post("", response_model=BookingResponse)
async def create_booking(request: Request, response: Response, principal: Principal, service: Service,
                         body: BookingRequestInput):
    with translate_booking_errors():
        data, created = await service.create_request(principal=principal, request=body, report_insert=True)
    await notify_chat_message(
        request, service=service, principal=principal, kind="r", thread_id=data.id,
        created=created, notice_key="marketplace_booking_requested_notice",
    )
    return booking_envelope(request, response, data=data)


@router.post("/{booking_id}/decision", response_model=BookingResponse)
async def decide_booking(booking_id: UUID, request: Request, response: Response,
                         principal: Principal, service: Service, body: BookingDecisionInput):
    with translate_booking_errors():
        data, changed = await service.decide_request(
            principal=principal, booking_id=booking_id, decision=body, report_change=True,
        )
    await notify_chat_message(
        request, service=service, principal=principal, kind="r", thread_id=booking_id,
        created=changed and data.status == "confirmed", notice_key="marketplace_booking_confirmed_notice",
    )
    return booking_envelope(request, response, data=data)


@router.get("/{booking_id}", response_model=BookingResponse)
async def read_booking(booking_id: UUID, request: Request, response: Response,
                       principal: Principal, service: Service):
    with translate_booking_errors():
        data = await service.read_booking(principal=principal, booking_id=booking_id)
    return booking_envelope(request, response, data=data)


@router.get("/{booking_id}/messages", response_model=MessageListResponse)
async def list_messages(booking_id: UUID, request: Request, response: Response,
                        principal: Principal, service: Service, query: Annotated[MessageQuery, Query()]):
    with translate_booking_errors():
        data, next_id = await service.list_messages(
            principal=principal, booking_id=booking_id, before_id=query.before_id, limit=query.limit,
        )
    return booking_envelope(request, response, data=data, meta={"next_before_id": next_id})


@router.post("/{booking_id}/messages", response_model=MessageResponse)
async def send_message(booking_id: UUID, request: Request, response: Response, message: BookingMessageInput,
                       principal: Principal, service: Service):
    with translate_booking_errors():
        data, created = await service.send_message(
            principal=principal, booking_id=booking_id, message=message, report_insert=True,
        )
    await notify_chat_message(
        request, service=service, principal=principal, kind="r", thread_id=booking_id, created=created,
    )
    return booking_envelope(request, response, data=data)
