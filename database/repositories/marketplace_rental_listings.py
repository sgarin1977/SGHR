"""Marketplace rental listing searches over the existing place dictionaries."""
from datetime import date
from uuid import uuid4

from sqlalchemy import case, func, insert, literal, select, update

from database.models import City, Country, MarketplaceRentalBooking, MarketplaceRentalListing


RENTAL_EXCLUDED_COUNTRY_CODES = ("RU",)


def rental_country_allowed(country):
    return func.upper(func.trim(country.code)).not_in(RENTAL_EXCLUDED_COUNTRY_CODES)


def rental_city_name(city, language):
    return func.coalesce(
        func.nullif(func.trim(city[f"name_{language}"]), ""),
        func.nullif(func.trim(city.metadata["localized_names"][language].as_string()), ""),
        city.name,
    )


def rental_listing_place_columns(city, country, language):
    if language is None:
        return country.name.label("country_name"), city.name.label("city_name")
    return (
        country.name.label("country_name"), rental_city_name(city, language).label("city_name"),
        country.code.label("country_code"), country[f"name_{language}"].label("country_translation"),
    )


class MarketplaceRentalListingRepository:
    def __init__(self, session):
        self.session = session
        self.listings = MarketplaceRentalListing.__table__
        self.bookings = MarketplaceRentalBooking.__table__
        self.cities = City.__table__
        self.countries = Country.__table__

    async def search(
        self, *, country_id, city_id, property_type, rental_term, offset, limit, max_monthly_eur=None, language=None,
    ):
        listing, city, country = self.listings.c, self.cities.c, self.countries.c
        location = self.listings.join(self.cities, listing.city_id == city.id).join(
            self.countries, city.country_id == country.id,
        )
        statement = select(
            listing.id, country.id.label("country_id"), listing.city_id, listing.property_type,
            listing.rental_term, listing.description, listing.created_at, listing.price_text,
            listing.district, listing.room_count, listing.area_m2,
            listing.photo_storage_path.is_not(None).label("has_photo"),
            listing.price_amount, listing.price_currency, listing.price_period,
            *rental_listing_place_columns(city, country, language),
        ).select_from(location).where(
            listing.status == "published",
            country.is_active.is_(True), city.is_active.is_(True),
            rental_country_allowed(country),
        )
        if country_id is not None:
            statement = statement.where(country.id == country_id)
        if city_id is not None:
            statement = statement.where(city.id == city_id)
        if property_type is not None:
            statement = statement.where(listing.property_type == property_type)
        if rental_term is not None:
            statement = statement.where(listing.rental_term == rental_term)
        if max_monthly_eur is not None:
            statement = statement.where(
                listing.price_currency == "EUR",
                listing.price_period == "month",
                listing.price_amount <= max_monthly_eur,
            )

        statement = statement.order_by(listing.created_at.desc(), listing.id.desc()).offset(offset).limit(limit)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings())

    async def list_owned(self, *, owner_user_id, language, offset, limit):
        listing, city, country = self.listings.c, self.cities.c, self.countries.c
        location = self.listings.join(self.cities, listing.city_id == city.id).join(
            self.countries, city.country_id == country.id,
        )
        city_name = rental_city_name(city, language)
        country_name = func.coalesce(
            func.nullif(func.trim(country[f"name_{language}"]), ""), country.name,
        )
        statement = (
            select(
                listing.id, country.id.label("country_id"), listing.city_id,
                country_name.label("country_name"), city_name.label("city_name"),
                listing.property_type, listing.rental_term, listing.description,
                listing.price_amount, listing.price_currency, listing.price_period,
                listing.district, listing.room_count, listing.area_m2,
                listing.photo_storage_path.is_not(None).label("has_photo"),
                listing.price_text, listing.status, listing.row_version,
            )
            .select_from(location)
            .where(
                listing.owner_user_id == owner_user_id, listing.status == "published",
                rental_country_allowed(country),
            )
            .order_by(listing.created_at.desc(), listing.id.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings())

    def _owned_listing_conditions(self, listing_id, owner_user_id):
        listing, city, country = self.listings.c, self.cities.c, self.countries.c
        location = self.cities.join(self.countries, city.country_id == country.id)
        allowed_cities = select(city.id).select_from(location).where(rental_country_allowed(country))
        return (
            listing.id == listing_id, listing.owner_user_id == owner_user_id,
            listing.status == "published", listing.city_id.in_(allowed_cities),
        )

    async def change_owned(self, *, listing_id, owner_user_id, expected_row_version, fields):
        listing, city, country = self.listings.c, self.cities.c, self.countries.c
        statement = update(self.listings).where(
            *self._owned_listing_conditions(listing_id, owner_user_id),
            listing.row_version == expected_row_version,
        )
        values = {"row_version": listing.row_version + 1, "updated_at": func.now()}
        if fields is None:
            values["status"] = "withdrawn"
        else:
            location = self.cities.join(self.countries, city.country_id == country.id)
            active_city = select(city.id).select_from(location).where(
                city.id == fields["city_id"], country.id == fields["country_id"],
                city.is_active.is_(True), country.is_active.is_(True), rental_country_allowed(country),
            )
            statement = statement.where(active_city.exists())
            values.update({key: value for key, value in fields.items() if key != "country_id"})
            if "price_text" in fields and "price_amount" not in fields:
                text_changed = listing.price_text.is_distinct_from(fields["price_text"])
                for name in ("price_amount", "price_currency", "price_period"):
                    values[name] = case((text_changed, None), else_=listing[name])
        result = await self.session.execute(
            statement.values(**values).returning(listing.id, listing.row_version)
        )
        return result.one_or_none()

    async def owned_row_version(self, *, listing_id, owner_user_id):
        statement = select(self.listings.c.row_version).where(
            *self._owned_listing_conditions(listing_id, owner_user_id),
        )
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.scalar_one_or_none()

    async def owned_photo_state(self, *, listing_id, owner_user_id):
        listing = self.listings.c
        statement = select(listing.row_version, listing.photo_storage_path).where(
            *self._owned_listing_conditions(listing_id, owner_user_id),
        )
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.one_or_none()

    async def replace_photo(self, *, listing_id, owner_user_id, expected_row_version, storage_path):
        listing = self.listings.c
        statement = update(self.listings).where(
            *self._owned_listing_conditions(listing_id, owner_user_id),
            listing.row_version == expected_row_version,
        ).values(
            photo_storage_path=storage_path, row_version=listing.row_version + 1, updated_at=func.now(),
        ).returning(listing.id, listing.row_version)
        result = await self.session.execute(statement)
        return result.one_or_none()

    async def read_listing(
        self, *, listing_id, include_photo_path=False, language=None, availability_date: date | None = None,
    ):
        listing, city, country = self.listings.c, self.cities.c, self.countries.c
        location = self.listings.join(self.cities, listing.city_id == city.id).join(
            self.countries, city.country_id == country.id,
        )
        statement = select(
            listing.id, country.id.label("country_id"), listing.city_id, listing.property_type,
            listing.rental_term, listing.description, listing.created_at, listing.price_text,
            listing.district, listing.room_count, listing.area_m2,
            listing.photo_storage_path.is_not(None).label("has_photo"),
            listing.price_amount, listing.price_currency, listing.price_period,
            *rental_listing_place_columns(city, country, language),
        ).select_from(location).where(
            listing.id == listing_id, listing.status == "published",
            city.is_active.is_(True), country.is_active.is_(True),
            rental_country_allowed(country),
        )
        if include_photo_path:
            statement = statement.add_columns(listing.photo_storage_path)
        if availability_date is not None:
            booking = self.bookings.c
            has_booking = select(booking.listing_id).where(
                booking.listing_id == listing.id,
                booking.status == "confirmed",
                booking.check_in <= availability_date,
                availability_date < booking.check_out,
            ).exists()
            statement = statement.add_columns(has_booking.label("has_confirmed_booking_today"))
        result = await self.session.execute(statement.execution_options(autoflush=False))
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def publish(
        self, *, owner_user_id, country_id, city_id, property_type,
        rental_term, description, price_text=None, price_amount=None, price_currency=None, price_period=None,
        district=None, room_count=None, area_m2=None,
    ):
        listing, city, country = self.listings.c, self.cities.c, self.countries.c
        selection = select(
            literal(uuid4(), type_=listing.id.type),
            literal(owner_user_id, type_=listing.owner_user_id.type),
            city.id,
            literal(property_type, type_=listing.property_type.type),
            literal(rental_term, type_=listing.rental_term.type),
            literal(description, type_=listing.description.type),
            literal(district, type_=listing.district.type),
            literal(room_count, type_=listing.room_count.type),
            literal(area_m2, type_=listing.area_m2.type),
            literal(price_text, type_=listing.price_text.type),
            literal(price_amount, type_=listing.price_amount.type),
            literal(price_currency, type_=listing.price_currency.type),
            literal(price_period, type_=listing.price_period.type),
            literal("published", type_=listing.status.type),
        ).select_from(self.cities.join(self.countries, city.country_id == country.id)).where(
            city.id == city_id, country.id == country_id,
            city.is_active.is_(True), country.is_active.is_(True),
            rental_country_allowed(country),
        )
        statement = insert(self.listings).from_select(
            ("id", "owner_user_id", "city_id", "property_type", "rental_term",
             "description", "district", "room_count", "area_m2", "price_text",
             "price_amount", "price_currency", "price_period", "status"),
            selection,
        ).returning(listing.id, listing.row_version)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.one_or_none()

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_RENTAL_BUDGET_BACKEND_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

# MARKETPLACE_RENTAL_PHOTO_API_V1

# MARKETPLACE_RENTAL_CARD_LANGUAGE_V1
