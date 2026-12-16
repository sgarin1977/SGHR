"""Publish a rental listing for an active Platform user."""
import logging
from asyncio import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from database.repositories.marketplace_rental_listings import MarketplaceRentalListingRepository
from services.api_identity import ApiIdentityAccessError
from services.api_platform_principal import ApiPlatformPrincipal, build_api_platform_principal_service
from services.marketplace_rental_search import (
    RENTAL_CHARACTERISTICS, RENTAL_PRICE_FIELDS, PropertyTypeCode, RentalListingFields, RentalTerm,
)

from services.portfolio_storage import (
    PHOTO_MAX_SIZE, PortfolioStorageError, SupabaseFileStorage, validate_portfolio_file,
)

RENTAL_PRICE_TEXT_LIMIT = 120


class RentalPublicationAccessError(PermissionError):
    pass


class RentalPublicationValidationError(ValueError):
    pass


class RentalPublicationForm(RentalListingFields):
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

    @model_validator(mode="after")
    def validate_price_update(self):
        supplied = RENTAL_PRICE_FIELDS.intersection(self.model_fields_set)
        if supplied and supplied != RENTAL_PRICE_FIELDS:
            raise ValueError("Update or clear the complete structured price.")
        return self

    def edit_values(self, *, mode="python", exclude=()):
        omitted = set(exclude) | {"public_contact"}
        if not RENTAL_PRICE_FIELDS.intersection(self.model_fields_set):
            omitted.update(RENTAL_PRICE_FIELDS)
        if "price_text" not in self.model_fields_set:
            omitted.add("price_text")
        omitted.update(set(RENTAL_CHARACTERISTICS) - self.model_fields_set)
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

RENTAL_PHOTO_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
RENTAL_PHOTO_URL_TTL = 300


@dataclass(frozen=True)
class RentalPhotoLink:
    download_url: str
    expires_in: int


class MarketplaceRentalPhotoService:
    def __init__(self, session, *, repository=None, identity=None, storage=None):
        self.session = session
        self.repository = MarketplaceRentalListingRepository(session) if repository is None else repository
        self.identity = build_api_platform_principal_service(session=session) if identity is None else identity
        self.storage = storage

    async def _visible_photo_path(self, *, principal, listing_id):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalPublicationAccessError("Marketplace user is unavailable.")
        listing = await self.repository.read_listing(listing_id=listing_id, include_photo_path=True)
        if listing is None or not listing["photo_storage_path"]:
            raise OwnedRentalListingNotFound("Listing photo is unavailable.")
        return listing["photo_storage_path"]

    async def read(self, *, principal, listing_id):
        path = await self._visible_photo_path(principal=principal, listing_id=listing_id)
        storage = self.storage if self.storage is not None else SupabaseFileStorage()
        url = await storage.create_signed_download_url(storage_path=path, expires_in=RENTAL_PHOTO_URL_TTL)
        return RentalPhotoLink(url, RENTAL_PHOTO_URL_TTL)

    async def read_content(self, *, principal, listing_id):
        path = await self._visible_photo_path(principal=principal, listing_id=listing_id)
        extension = Path(path).suffix
        mime = next((key for key, suffix in RENTAL_PHOTO_TYPES.items() if suffix == extension), None)
        if mime is None:
            raise PortfolioStorageError("Rental photo type is unavailable.")
        storage = self.storage if self.storage is not None else SupabaseFileStorage()
        content = await storage.download_private(storage_path=path, max_bytes=PHOTO_MAX_SIZE)
        validate_portfolio_file(filename=f"photo{extension}", mime_type=mime, content=content)
        return content, mime

    async def _cleanup(self, storage, path):
        try:
            await storage.delete(storage_path=path)
        except PortfolioStorageError:
            logging.getLogger(__name__).warning("rental_photo_cleanup_failed")

    async def replace(self, *, principal, listing_id, expected_row_version, mime_type, content):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise RentalPublicationAccessError("Marketplace user is unavailable.")
        if type(expected_row_version) is not int or not 1 <= expected_row_version < 2**63 - 1:
            raise RentalPublicationValidationError("Listing version is invalid.")
        extension = RENTAL_PHOTO_TYPES.get(mime_type)
        if extension is None:
            raise RentalPublicationValidationError("Choose a JPG, PNG or WEBP image.")
        validate_portfolio_file(filename=f"photo{extension}", mime_type=mime_type, content=content)

        storage = None
        new_path = None
        committing = False
        try:
            current = await self.identity.require_principal(user_id=principal.user_id)
            scope = {"listing_id": listing_id, "owner_user_id": current.user_id}
            previous = await self.repository.owned_photo_state(**scope)
            if previous is None:
                raise OwnedRentalListingNotFound("Listing is unavailable.")
            if previous.row_version != expected_row_version:
                raise OwnedRentalListingConflict("Listing version changed.")
            storage = self.storage if self.storage is not None else SupabaseFileStorage()
            new_path = f"marketplace/rental-listings/{listing_id}/{uuid4().hex}{extension}"
            await storage.upload(storage_path=new_path, content=content, mime_type=mime_type)
            changed = await self.repository.replace_photo(
                **scope, expected_row_version=expected_row_version, storage_path=new_path,
            )
            if changed is None:
                raise OwnedRentalListingConflict("Listing version changed.")
            committing = True
            await self.session.commit()
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if new_path is not None and not committing:
                await self._cleanup(storage, new_path)
            if isinstance(error, ApiIdentityAccessError):
                raise RentalPublicationAccessError("Marketplace user is unavailable.") from None
            raise
        if previous.photo_storage_path:
            await self._cleanup(storage, previous.photo_storage_path)
        return PublishedRentalListing(id=changed.id, row_version=changed.row_version)


# MARKETPLACE_RENTAL_BUDGET_BACKEND_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

# MARKETPLACE_RENTAL_PHOTO_API_V1

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_DISPLAY_V1
