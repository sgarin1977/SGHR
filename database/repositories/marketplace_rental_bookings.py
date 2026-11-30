"""Participant-scoped access to rental bookings and their messages."""
from sqlalchemy import case, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from database.models import (
    City, Country, MarketplaceRentalBooking, MarketplaceRentalBookingMessage, MarketplaceRentalListing, User,
)
from database.repositories.marketplace_rental_listings import rental_city_name, rental_country_allowed


class MarketplaceRentalBookingRepository:
    def __init__(self, session, *, insert_statement=insert):
        self.session = session
        self.bookings = MarketplaceRentalBooking.__table__
        self.messages = MarketplaceRentalBookingMessage.__table__
        self.insert_statement = insert_statement
        self.listings = MarketplaceRentalListing.__table__
        self.cities = City.__table__
        self.countries = Country.__table__
        self.users = User.__table__

    def _participant(self, actor_id):
        booking = self.bookings.c
        return or_(booking.guest_user_id == actor_id, booking.owner_user_id == actor_id)

    def _actor_role(self, actor_id):
        return case((self.bookings.c.owner_user_id == actor_id, "owner"), else_="guest")

    def _booking_view(self, actor_id):
        booking = self.bookings.c
        return select(
            booking.id, booking.listing_id, booking.check_in, booking.check_out, booking.status,
            booking.row_version, booking.created_at, self._actor_role(actor_id).label("viewer_role"),
        ).where(self._participant(actor_id))

    async def lock_available_listing(self, listing_id):
        listing, city, country, user = self.listings.c, self.cities.c, self.countries.c, self.users.c
        source = (
            self.listings.join(self.cities, listing.city_id == city.id)
            .join(self.countries, city.country_id == country.id)
            .join(self.users, listing.owner_user_id == user.id)
        )
        result = await self.session.execute(
            select(listing.owner_user_id).select_from(source).where(
                listing.id == listing_id, listing.status == "published",
                city.is_active.is_(True), country.is_active.is_(True),
                rental_country_allowed(country), user.status == "active",
            ).with_for_update(of=self.listings, key_share=True)
        )
        return result.scalar_one_or_none()

    async def active_request(self, *, guest_id, listing_id, check_in, check_out):
        booking = self.bookings.c
        result = await self.session.execute(
            self._booking_view(guest_id).where(
                booking.guest_user_id == guest_id, booking.listing_id == listing_id,
                booking.check_in == check_in, booking.check_out == check_out,
                booking.status.in_(("pending", "confirmed")),
            )
        )
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def has_confirmed_overlap(self, *, listing_id, check_in, check_out):
        booking = self.bookings.c
        result = await self.session.execute(
            select(booking.id).where(
                booking.listing_id == listing_id, booking.status == "confirmed",
                booking.check_in < check_out, check_in < booking.check_out,
            ).limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def create_pending(self, *, booking_id, listing_id, guest_id, owner_id, check_in, check_out):
        statement = (
            self.insert_statement(self.bookings).values(
                id=booking_id, listing_id=listing_id, guest_user_id=guest_id, owner_user_id=owner_id,
                check_in=check_in, check_out=check_out, status="pending",
            ).on_conflict_do_nothing().returning(self.bookings.c.id)
        )
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def decide_pending(self, *, booking_id, owner_id, expected_row_version, decision):
        booking = self.bookings.c
        statement = (
            update(self.bookings).where(
                booking.id == booking_id, booking.owner_user_id == owner_id,
                booking.status == "pending", booking.row_version == expected_row_version,
            ).values(
                status=decision, row_version=booking.row_version + 1, updated_at=func.now(),
            ).returning(booking.id)
        )
        result = await self.session.execute(statement)
        return result.scalar_one_or_none() is not None

    async def list_bookings(self, *, actor_id, role, offset, limit, language=None):
        booking, listing, city = self.bookings.c, self.listings.c, self.cities.c
        city_name = rental_city_name(city, language) if language is not None else city.name
        participant = booking.guest_user_id if role == "guest" else booking.owner_user_id
        source = self.bookings.outerjoin(self.listings, booking.listing_id == listing.id).outerjoin(
            self.cities, listing.city_id == city.id,
        )
        statement = (
            self._booking_view(actor_id).add_columns(
                listing.property_type.label("listing_property_type"),
                city_name.label("listing_city_name"),
            ).select_from(source).where(participant == actor_id)
            .order_by(booking.created_at.desc(), booking.id.desc()).offset(offset).limit(limit)
        )
        result = await self.session.execute(statement)
        return tuple(dict(row) for row in result.mappings())

    async def read_booking(self, *, actor_id, booking_id):
        result = await self.session.execute(self._booking_view(actor_id).where(self.bookings.c.id == booking_id))
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def chat_notification_context(self, *, actor_id, booking_id):
        booking, listing, city = self.bookings.c, self.listings.c, self.cities.c
        recipient = case((booking.owner_user_id == actor_id, booking.guest_user_id), else_=booking.owner_user_id)
        source = self.bookings.outerjoin(self.listings, booking.listing_id == listing.id).outerjoin(
            self.cities, listing.city_id == city.id,
        )
        row = (await self.session.execute(
            select(
                recipient.label("recipient_id"), listing.property_type, listing.description,
                city.name.label("city_name"), booking.check_in, booking.check_out,
            ).select_from(source).where(booking.id == booking_id, self._participant(actor_id)),
        )).mappings().one_or_none()
        return None if row is None else dict(row)

    def _message_view(self, actor_id, booking_id):
        message, booking = self.messages.c, self.bookings.c
        return select(
            message.id, message.sender_role, message.body, message.created_at,
        ).select_from(self.messages.join(self.bookings, message.booking_id == booking.id)).where(
            booking.id == booking_id, self._participant(actor_id),
        )

    async def read_message(self, *, actor_id, booking_id, message_id, own_only=False):
        statement = self._message_view(actor_id, booking_id).where(self.messages.c.id == message_id)
        if own_only:
            statement = statement.where(self.messages.c.sender_role == self._actor_role(actor_id))
        result = await self.session.execute(statement)
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def list_messages(self, *, actor_id, booking_id, before_id, limit):
        message = self.messages.c
        statement = self._message_view(actor_id, booking_id)
        if before_id is not None:
            cursor = self.messages.alias("message_cursor")
            statement = statement.join(
                cursor, (cursor.c.id == before_id) & (cursor.c.booking_id == message.booking_id),
            ).where(or_(
                message.created_at < cursor.c.created_at,
                (message.created_at == cursor.c.created_at) & (message.id < cursor.c.id),
            ))
        result = await self.session.execute(
            statement.order_by(message.created_at.desc(), message.id.desc()).limit(limit)
        )
        return tuple(dict(row) for row in result.mappings())

    async def insert_message(self, *, actor_id, booking_id, message_id, body):
        message, booking = self.messages.c, self.bookings.c
        values = select(
            literal(message_id, type_=message.id.type), booking.id, self._actor_role(actor_id),
            literal(body, type_=message.body.type),
        ).select_from(self.bookings).where(booking.id == booking_id, self._participant(actor_id))
        statement = (
            self.insert_statement(self.messages)
            .from_select(("id", "booking_id", "sender_role", "body"), values)
            .on_conflict_do_nothing(index_elements=[message.id])
            .returning(message.id, message.sender_role, message.body, message.created_at)
        )
        result = await self.session.execute(statement)
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)
