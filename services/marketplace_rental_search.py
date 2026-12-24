"""Exact rental search filters for authenticated marketplace callers."""
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import (
    AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, field_validator, model_validator,
)

from database.repositories.marketplace_rental_listings import MarketplaceRentalListingRepository
from services.api_platform_principal import ApiPlatformPrincipal
from services.marketplace_rental_geography import localized_country_options

PropertyTypeCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
RentalTerm = Literal["under_one_month", "one_to_under_three_months", "three_months_to_one_year"]


class RentalSearchValidationError(ValueError):
    pass


class RentalSearchAccessError(PermissionError):
    pass


def rental_amount(value):
    if isinstance(value, Decimal):
        return value
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, str) and len(value) <= 120 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return Decimal(value)
    raise ValueError("Use an exact decimal amount.")


RentalAmount = Annotated[
    Decimal,
    BeforeValidator(rental_amount),
    Field(ge=0, allow_inf_nan=False),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]
RENTAL_PRICE_FIELDS = frozenset(("price_amount", "price_currency", "price_period"))


class RentalPriceFields(BaseModel):
    price_amount: RentalAmount | None = None
    price_currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    price_period: Literal["day", "month"] | None = None

    @model_validator(mode="after")
    def validate_price(self):
        filled = sum(getattr(self, field) is not None for field in RENTAL_PRICE_FIELDS)
        if filled not in (0, 3):
            raise ValueError("Supply the amount, currency and billing period together.")
        return self


RENTAL_CHARACTERISTICS = ("district", "room_count", "area_m2")
RentalArea = Annotated[
    Decimal,
    BeforeValidator(rental_amount),
    Field(gt=0, allow_inf_nan=False),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]


class RentalListingFields(RentalPriceFields):
    district: str | None = Field(default=None, min_length=1, max_length=120)
    room_count: int | None = Field(default=None, strict=True, ge=0, le=2**31 - 1)
    area_m2: RentalArea | None = None

    @field_validator("district", mode="before")
    @classmethod
    def clean_district(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or any(
            ord(char) < 32 or 127 <= ord(char) <= 159 or char in "\u2028\u2029" for char in value
        ):
            raise ValueError("Enter a district name on one line.")
        return value.strip()


RentalListingLanguage = Literal["de", "en", "nl", "pl", "pt", "ru", "uk"]


class RentalSearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    country_id: UUID | None = None
    city_id: UUID | None = None
    property_type: PropertyTypeCode | None = None
    rental_term: RentalTerm | None = None
    max_monthly_eur: RentalAmount | None = None
    language: RentalListingLanguage | None = None

    @model_validator(mode="after")
    def check_location(self):
        if self.city_id is not None and self.country_id is None:
            raise ValueError("Select the city's country.")
        return self


class RentalSearchItem(RentalListingFields):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: UUID
    country_id: UUID
    city_id: UUID
    country_name: str | None = None
    city_name: str | None = None
    property_type: PropertyTypeCode
    rental_term: RentalTerm
    description: str | None
    price_text: str | None = None
    has_photo: bool = False
    created_at: AwareDatetime

    @field_validator("created_at")
    @classmethod
    def utc_time(cls, value):
        return value.astimezone(timezone.utc)


class OwnedRentalListingItem(RentalListingFields):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: UUID
    country_id: UUID
    city_id: UUID
    country_name: str
    city_name: str
    property_type: PropertyTypeCode
    rental_term: RentalTerm
    description: str | None
    price_text: str | None = None
    has_photo: bool = False
    status: Literal["published", "withdrawn"]
    row_version: int


class RentalListingDetail(RentalSearchItem):
    """Listing details for an authenticated marketplace reader."""

    has_confirmed_booking_today: bool | None = None


@dataclass(frozen=True)
class RentalSearchPage:
    items: tuple[RentalSearchItem, ...]
    next_page: int | None


@dataclass(frozen=True)
class OwnedRentalListingPage:
    items: tuple[OwnedRentalListingItem, ...]
    next_page: int | None


def localize_listing_country(row, language):
    if language is None:
        return row
    values = dict(row)
    country = {
        "id": values["country_id"], "name": values["country_name"],
        "code": values.pop("country_code"), "translated_name": values.pop("country_translation"),
    }
    label, = localized_country_options((country,), language=language, query=None, offset=0, limit=1)
    values["country_name"] = label["name"]
    return values


class MarketplaceRentalSearchService:
    def __init__(self, session, *, repository=None):
        self.repository = MarketplaceRentalListingRepository(session) if repository is None else repository

    async def list_owned(self, *, principal, language, page=0, limit=5):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalSearchAccessError("Marketplace user is unavailable.")
        if (
            type(page) is not int or type(limit) is not int or not 1 <= limit <= 20
            or not 0 <= page <= (2**63 - 1) // limit
            or language not in ("de", "en", "nl", "pl", "pt", "ru", "uk")
        ):
            raise RentalSearchValidationError("Owned rental listing parameters are invalid.")
        rows = await self.repository.list_owned(
            owner_user_id=principal.user_id, language=language, offset=page * limit, limit=limit + 1,
        )
        return OwnedRentalListingPage(
            items=tuple(OwnedRentalListingItem.model_validate(row) for row in rows[:limit]),
            next_page=page + 1 if len(rows) > limit else None,
        )

    async def read_listing(self, *, principal, listing_id, language=None):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalSearchAccessError("Marketplace user is unavailable.")
        if language is not None and language not in get_args(RentalListingLanguage):
            raise RentalSearchValidationError("Rental listing language is invalid.")
        row = await self.repository.read_listing(
            listing_id=listing_id, language=language, availability_date=datetime.now(timezone.utc).date(),
        )
        return None if row is None else RentalListingDetail.model_validate(localize_listing_country(row, language))

    async def search(self, *, principal, filters, page=0, limit=20):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalSearchAccessError("Marketplace user is unavailable.")
        if (
            type(page) is not int or type(limit) is not int or not 1 <= limit <= 50
            or not 0 <= page <= (2**63 - 1) // limit
            or type(filters) is not dict
        ):
            raise RentalSearchValidationError("Rental search parameters are invalid.")
        try:
            selection = RentalSearchFilters.model_validate(filters)
        except ValueError:
            raise RentalSearchValidationError("Rental search filters are invalid.") from None

        rows = await self.repository.search(
            **selection.model_dump(), offset=page * limit, limit=limit + 1,
        )
        items = tuple(RentalSearchItem.model_validate(localize_listing_country(row, selection.language))
                      for row in rows[:limit])
        return RentalSearchPage(items=items, next_page=page + 1 if len(rows) > limit else None)

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_RENTAL_BUDGET_BACKEND_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

# MARKETPLACE_RENTAL_PHOTO_API_V1

# MARKETPLACE_RENTAL_CARD_LANGUAGE_V1
