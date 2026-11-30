"""Authorized reading and messaging for rental bookings."""
from asyncio import CancelledError
from contextlib import suppress
from datetime import date, datetime, timezone
from typing import Literal, get_args
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError

from database.repositories.marketplace_rental_bookings import MarketplaceRentalBookingRepository
from services.api_identity import ApiIdentityAccessError
from services.api_platform_principal import ApiPlatformPrincipal, build_api_platform_principal_service
from services.marketplace_rental_search import RentalListingLanguage

BookingRole = Literal["guest", "owner"]
BookingStatus = Literal["pending", "confirmed", "declined", "cancelled"]


class BookingAccessError(PermissionError):
    pass


class BookingNotFoundError(LookupError):
    pass


class BookingInputError(ValueError):
    pass


class BookingMessageConflict(ValueError):
    pass


class BookingStateConflict(ValueError):
    pass


class BookingDateConflict(ValueError):
    pass


class BookingRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    booking_id: UUID
    listing_id: UUID
    check_in: date
    check_out: date


class BookingDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: int = Field(strict=True, ge=1, lt=2**63 - 1)
    decision: Literal["confirmed", "declined"]


def _is_confirmed_overlap(error):
    diagnostic = error.orig if isinstance(error, IntegrityError) else None
    checked = set()
    while diagnostic is not None and id(diagnostic) not in checked:
        checked.add(id(diagnostic))
        state = getattr(diagnostic, "sqlstate", None) or getattr(diagnostic, "pgcode", None)
        details = getattr(diagnostic, "diag", None)
        constraint = getattr(diagnostic, "constraint_name", None) or getattr(details, "constraint_name", None)
        if state == "23P01" and constraint == "rental_booking_no_confirmed_overlap":
            return True
        diagnostic = diagnostic.__cause__
    return False


class BookingView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    listing_id: UUID
    viewer_role: BookingRole
    check_in: date
    check_out: date
    status: BookingStatus
    row_version: int = Field(ge=1)
    created_at: AwareDatetime


class BookingListItem(BookingView):
    listing_property_type: str | None = None
    listing_city_name: str | None = None


class BookingMessageView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    sender_role: BookingRole
    body: str
    created_at: AwareDatetime


class BookingMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: UUID
    body: str = Field(strict=True, max_length=4000)

    @field_validator("body")
    @classmethod
    def validate_body(cls, value):
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("Message text is invalid.")
        return value


class MarketplaceRentalBookingService:
    def __init__(self, session, *, repository=None, identity=None, today=None):
        self.session = session
        self.repository = repository if repository is not None else MarketplaceRentalBookingRepository(session)
        self.identity = identity if identity is not None else build_api_platform_principal_service(session=session)
        self.today = today if today is not None else lambda: datetime.now(timezone.utc).date()

    @staticmethod
    def _actor(principal):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise BookingAccessError("Active Platform account required.")
        return principal.user_id

    async def create_request(self, *, principal, request, report_insert=False):
        guest_id = self._actor(principal)
        try:
            await self.identity.require_principal(user_id=guest_id)
            existing = await self.repository.read_booking(actor_id=guest_id, booking_id=request.booking_id)
            if existing is not None:
                result = self._replay_request(existing, request)
                return (result, False) if report_insert else result
            if request.check_in < self.today() or request.check_out <= request.check_in:
                raise BookingInputError("Choose a valid future booking period.")

            owner_id = await self.repository.lock_available_listing(request.listing_id)
            if owner_id is None:
                raise BookingNotFoundError("Listing is unavailable.")
            if owner_id == guest_id:
                raise BookingInputError("You cannot book your own listing.")

            match = {
                "guest_id": guest_id, "listing_id": request.listing_id,
                "check_in": request.check_in, "check_out": request.check_out,
            }
            existing = await self.repository.active_request(**match)
            if existing is not None:
                result = BookingView.model_validate(existing)
                await self.session.commit()
                return (result, False) if report_insert else result
            await self._ensure_dates_open(request)
            inserted = await self.repository.create_pending(
                **match, booking_id=request.booking_id, owner_id=owner_id,
            )
            if inserted is None:
                existing = await self.repository.read_booking(actor_id=guest_id, booking_id=request.booking_id)
                if existing is None:
                    raise BookingStateConflict("Booking identifier is unavailable.")
                result = self._replay_request(existing, request)
            else:
                result = await self.read_booking(principal=principal, booking_id=inserted)
            await self.session.commit()
            return (result, inserted is not None) if report_insert else result
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise BookingAccessError("Active Platform account required.") from None
            raise

    @staticmethod
    def _replay_request(row, request):
        result = BookingView.model_validate(row)
        if (
            result.viewer_role != "guest" or result.listing_id != request.listing_id
            or result.check_in != request.check_in or result.check_out != request.check_out
        ):
            raise BookingStateConflict("Booking request changed.")
        return result

    async def _ensure_dates_open(self, item):
        if await self.repository.has_confirmed_overlap(
            listing_id=item.listing_id, check_in=item.check_in, check_out=item.check_out,
        ):
            raise BookingDateConflict("These dates are already booked.")

    @staticmethod
    def _decision_replayed(item, decision):
        return item.status == decision.decision and item.row_version == decision.expected_row_version + 1

    async def decide_request(self, *, principal, booking_id, decision, report_change=False):
        actor_id = self._actor(principal)
        try:
            await self.identity.require_principal(user_id=actor_id)
            current = await self.read_booking(principal=principal, booking_id=booking_id)
            if current.viewer_role != "owner":
                raise BookingNotFoundError("Booking is unavailable.")
            if self._decision_replayed(current, decision):
                return (current, False) if report_change else current
            if current.status != "pending" or current.row_version != decision.expected_row_version:
                raise BookingStateConflict("Booking changed.")

            if decision.decision == "confirmed":
                owner_id = await self.repository.lock_available_listing(current.listing_id)
                if owner_id != actor_id:
                    raise BookingNotFoundError("Listing is unavailable.")
                current = await self.read_booking(principal=principal, booking_id=booking_id)
                if self._decision_replayed(current, decision):
                    await self.session.commit()
                    return (current, False) if report_change else current
                if current.status != "pending" or current.row_version != decision.expected_row_version:
                    raise BookingStateConflict("Booking changed.")
                if current.check_in < self.today():
                    raise BookingInputError("Booking check-in date has passed.")
                await self._ensure_dates_open(current)

            changed = await self.repository.decide_pending(
                booking_id=booking_id, owner_id=actor_id,
                expected_row_version=decision.expected_row_version, decision=decision.decision,
            )
            result = await self.read_booking(principal=principal, booking_id=booking_id)
            if not changed and not self._decision_replayed(result, decision):
                raise BookingStateConflict("Booking changed.")
            await self.session.commit()
            return (result, changed) if report_change else result
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise BookingAccessError("Active Platform account required.") from None
            if _is_confirmed_overlap(error):
                raise BookingDateConflict("These dates are already booked.") from None
            raise

    async def list_bookings(self, *, principal, role, page, limit, language: RentalListingLanguage | None = None):
        actor = self._actor(principal)
        if (
            role not in ("guest", "owner") or type(page) is not int or type(limit) is not int
            or not 1 <= limit <= 50 or not 0 <= page <= (2**63 - 1) // limit
        ):
            raise BookingInputError("Invalid booking page.")
        if language is not None and language not in get_args(RentalListingLanguage):
            raise BookingInputError("Invalid booking language.")
        rows = await self.repository.list_bookings(
            actor_id=actor, role=role, offset=page * limit, limit=limit + 1, language=language,
        )
        return tuple(BookingListItem.model_validate(row) for row in rows[:limit]), len(rows) > limit

    async def read_booking(self, *, principal, booking_id):
        row = await self.repository.read_booking(actor_id=self._actor(principal), booking_id=booking_id)
        if row is None:
            raise BookingNotFoundError("Booking is unavailable.")
        return BookingView.model_validate(row)

    async def list_messages(self, *, principal, booking_id, before_id, limit):
        actor = self._actor(principal)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise BookingInputError("Invalid message page.")
        await self.read_booking(principal=principal, booking_id=booking_id)
        if before_id is not None:
            cursor = await self.repository.read_message(actor_id=actor, booking_id=booking_id, message_id=before_id)
            if cursor is None:
                raise BookingInputError("Invalid message cursor.")
        rows = await self.repository.list_messages(
            actor_id=actor, booking_id=booking_id, before_id=before_id, limit=limit + 1,
        )
        page = rows[:limit]
        next_before_id = page[-1]["id"] if len(rows) > limit else None
        return tuple(BookingMessageView.model_validate(row) for row in reversed(page)), next_before_id

    async def chat_notification_context(self, *, principal, thread_id):
        return await self.repository.chat_notification_context(
            actor_id=self._actor(principal), booking_id=thread_id,
        )

    async def send_message(self, *, principal, booking_id, message, report_insert=False):
        actor = self._actor(principal)
        try:
            await self.identity.require_principal(user_id=actor)
            await self.read_booking(principal=principal, booking_id=booking_id)
            selection = {"actor_id": actor, "booking_id": booking_id, "message_id": message.message_id}
            row = await self.repository.insert_message(**selection, body=message.body)
            created = row is not None
            if row is None:
                row = await self.repository.read_message(**selection, own_only=True)
                if row is None:
                    await self.read_booking(principal=principal, booking_id=booking_id)
                if row is None or row["body"] != message.body:
                    raise BookingMessageConflict("Message identifier was already used.")
            result = BookingMessageView.model_validate(row)
            await self.session.commit()
            return (result, created) if report_insert else result
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise BookingAccessError("Active Platform account required.") from None
            raise
