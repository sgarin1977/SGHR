"""Exact rental search filters for authenticated marketplace callers."""
from dataclasses import dataclass
from datetime import timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from database.repositories.marketplace_rental_listings import MarketplaceRentalListingRepository
from services.api_platform_principal import ApiPlatformPrincipal

PropertyTypeCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
RentalTerm = Literal["under_one_month", "one_to_under_three_months", "three_months_to_one_year"]


class RentalSearchValidationError(ValueError):
    pass


class RentalSearchAccessError(PermissionError):
    pass


class RentalSearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    country_id: UUID
    city_id: UUID
    property_type: PropertyTypeCode | None = None
    rental_term: RentalTerm | None = None


class RentalSearchItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: UUID
    country_id: UUID
    city_id: UUID
    property_type: PropertyTypeCode
    rental_term: RentalTerm
    description: str | None
    price_text: str | None = None
    created_at: AwareDatetime

    @field_validator("created_at")
    @classmethod
    def utc_time(cls, value):
        return value.astimezone(timezone.utc)


RentalListingLanguage = Literal["de", "en", "nl", "pl", "pt", "ru", "uk"]


class OwnedRentalListingItem(BaseModel):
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
    status: Literal["published", "withdrawn"]
    row_version: int


class RentalListingDetail(RentalSearchItem):
    """Listing details for an authenticated marketplace reader."""


@dataclass(frozen=True)
class RentalSearchPage:
    items: tuple[RentalSearchItem, ...]
    next_page: int | None


@dataclass(frozen=True)
class OwnedRentalListingPage:
    items: tuple[OwnedRentalListingItem, ...]
    next_page: int | None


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

    async def read_listing(self, *, principal, listing_id):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalSearchAccessError("Marketplace user is unavailable.")
        row = await self.repository.read_listing(listing_id=listing_id)
        return None if row is None else RentalListingDetail.model_validate(row)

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
        items = tuple(RentalSearchItem.model_validate(row) for row in rows[:limit])
        return RentalSearchPage(items=items, next_page=page + 1 if len(rows) > limit else None)
