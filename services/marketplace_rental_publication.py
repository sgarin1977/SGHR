"""Publish a rental listing for an active Platform user."""
from asyncio import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from database.repositories.marketplace_rental_listings import MarketplaceRentalListingRepository
from services.api_identity import ApiIdentityAccessError
from services.api_platform_principal import ApiPlatformPrincipal, build_api_platform_principal_service
from services.marketplace_rental_search import PropertyTypeCode, RentalTerm

RENTAL_PRICE_TEXT_LIMIT = 120


class RentalPublicationAccessError(PermissionError):
    pass


class RentalPublicationValidationError(ValueError):
    pass


class RentalPublicationForm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    country_id: UUID
    city_id: UUID
    property_type: PropertyTypeCode
    rental_term: RentalTerm
    description: str | None = None
    public_contact: str | None = None
    price_text: str | None = Field(default=None, max_length=RENTAL_PRICE_TEXT_LIMIT)

    @field_validator("description", "public_contact", "price_text")
    @classmethod
    def clean_optional_text(cls, value):
        if value is None:
            return None
        if not value.strip() or "\x00" in value:
            raise ValueError("Invalid listing text.")
        return value.strip()


class RentalListingEditFields(RentalPublicationForm):
    description: str | None = Field(default=None, max_length=1000)
    public_contact: str | None = Field(default=None, max_length=160)

    def edit_values(self, *, mode="python", exclude=()):
        omitted = set(exclude) | {"public_contact"}
        if "price_text" not in self.model_fields_set:
            omitted.add("price_text")
        return self.model_dump(mode=mode, exclude=omitted)


class OwnedRentalListingNotFound(ValueError):
    pass


class OwnedRentalListingConflict(ValueError):
    pass


@dataclass(frozen=True)
class PublishedRentalListing:
    id: UUID
    row_version: int


class MarketplaceRentalPublicationService:
    def __init__(self, session, *, repository=None, identity=None):
        self.session = session
        self.repository = MarketplaceRentalListingRepository(session) if repository is None else repository
        self.identity = build_api_platform_principal_service(session=session) if identity is None else identity

    async def change_owned(self, *, principal, listing_id, expected_row_version, fields=None):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalPublicationAccessError("Marketplace user is unavailable.")
        if type(expected_row_version) is not int or not 1 <= expected_row_version < 2**63 - 1:
            raise RentalPublicationValidationError("Listing version is invalid.")
        try:
            edited = None if fields is None else RentalListingEditFields.model_validate(fields).edit_values()
        except ValidationError:
            raise RentalPublicationValidationError("Rental listing fields are invalid.") from None

        try:
            current = await self.identity.require_principal(user_id=principal.user_id)
            scope = {"listing_id": listing_id, "owner_user_id": current.user_id}
            row = await self.repository.change_owned(
                **scope, expected_row_version=expected_row_version, fields=edited,
            )
            if row is None:
                current_version = await self.repository.owned_row_version(**scope)
                if current_version is None:
                    raise OwnedRentalListingNotFound("Listing is unavailable.")
                if current_version != expected_row_version:
                    raise OwnedRentalListingConflict("Listing version changed.")
                raise RentalPublicationValidationError("Choose an active city in the selected country.")
            result = PublishedRentalListing(id=row.id, row_version=row.row_version)
            await self.session.commit()
            return result
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise RentalPublicationAccessError("Marketplace user is unavailable.") from None
            raise

    async def publish(self, *, principal, fields):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalPublicationAccessError("Marketplace user is unavailable.")
        try:
            form = RentalPublicationForm.model_validate(fields)
        except ValidationError:
            raise RentalPublicationValidationError("Rental listing fields are invalid.") from None

        try:
            current = await self.identity.require_principal(user_id=principal.user_id)
            row = await self.repository.publish(
                owner_user_id=current.user_id, **form.model_dump(exclude={"public_contact"}),
            )
            if row is None:
                raise RentalPublicationValidationError("Choose an active city in the selected country.")
            result = PublishedRentalListing(id=row.id, row_version=row.row_version)
            await self.session.commit()
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise RentalPublicationAccessError("Marketplace user is unavailable.") from None
            raise
        return result
