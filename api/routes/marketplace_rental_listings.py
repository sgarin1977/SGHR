"""Search the shared rental catalogue and publish listings."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.auth import invalid_token_error
from api.dependencies import get_api_request_rate_limit_service, get_api_session
from api.errors import ApiHttpError
from api.pagination import decode_page_cursor, encode_page_cursor
from api.platform_principal import get_authenticated_platform_principal
from api.platform_bot_context import require_platform_bot_context
from api.routes.platform_bot_entry import (
    failure as platform_bot_failure, get_platform_bot_rates,
    get_platform_bot_users, require_canonical_bot_user,
)
from api.responses import success_envelope
from services.api_platform_principal import ApiPlatformPrincipal, ApiPlatformPrincipalOperationError
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.geo_provider import GeoProviderError
from services.marketplace_rental_geography import (
    MarketplaceRentalLocationService, RentalCityAlternative, RentalCityCandidate, RentalLocationItem,
)
from services.marketplace_rental_publication import (
    MarketplaceRentalPhotoService, RENTAL_PHOTO_TYPES, RentalPhotoLink,
    MarketplaceRentalPublicationService, PublishedRentalListing, RentalPublicationAccessError,
    OwnedRentalListingConflict, OwnedRentalListingNotFound, RentalListingEditFields,
    RentalPublicationForm, RentalPublicationValidationError,
)
from services.marketplace_rental_search import (
    MarketplaceRentalSearchService, RentalListingDetail, RentalSearchAccessError, RentalSearchFilters,
    OwnedRentalListingItem, RentalListingLanguage, RentalSearchItem, RentalSearchValidationError,
)


from services.portfolio_storage import PHOTO_MAX_SIZE, PortfolioFileValidationError, PortfolioStorageError


class RentalSearchQuery(RentalSearchFilters):
    model_config = ConfigDict(extra="forbid", strict=False)
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class RentalSearchMeta(BaseModel):
    limit: int
    next_cursor: str | None


class RentalSearchResponse(BaseModel):
    data: tuple[RentalSearchItem, ...]
    meta: RentalSearchMeta
    request_id: str


class PublishRentalRequest(RentalPublicationForm):
    country_id: UUID = Field(strict=False)
    city_id: UUID = Field(strict=False)


class RentalPublicationResponse(BaseModel):
    data: PublishedRentalListing
    meta: dict
    request_id: str


async def require_marketplace_principal(
    principal: Annotated[ApiPlatformPrincipal, Depends(get_authenticated_platform_principal)],
    rate=Depends(get_api_request_rate_limit_service),
) -> ApiPlatformPrincipal:
    if not isinstance(principal, ApiPlatformPrincipal):
        raise invalid_token_error()
    try:
        await rate.ensure_platform_user_allowed(user_id=principal.user_id)
    except ApiRequestRateLimitExceededError:
        raise ApiHttpError(
            status_code=429, code="RATE_LIMIT_EXCEEDED", message="Rate limit exceeded.",
        ) from None
    return principal


def get_rental_search_service(session=Depends(get_api_session)):
    return MarketplaceRentalSearchService(session)


def get_rental_publication_service(session=Depends(get_api_session)):
    return MarketplaceRentalPublicationService(session)


router = APIRouter(prefix="/marketplace/rental-listings")


@router.get("", response_model=RentalSearchResponse)
async def search_rental_listings(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)],
    query: Annotated[RentalSearchQuery, Query()],
    service: Annotated[MarketplaceRentalSearchService, Depends(get_rental_search_service)],
):
    try:
        result = await service.search(
            principal=principal,
            filters=query.model_dump(exclude={"limit", "cursor"}),
            page=decode_page_cursor(query.cursor),
            limit=query.limit,
        )
    except RentalSearchAccessError:
        raise invalid_token_error() from None
    except RentalSearchValidationError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Rental search filters are invalid.",
        ) from None

    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(
        data=result.items, request_id=request.state.request_id,
        meta={
            "limit": query.limit,
            "next_cursor": None if result.next_page is None else encode_page_cursor(result.next_page),
        },
    )


@router.post("", response_model=RentalPublicationResponse, status_code=201)
async def publish_rental_listing(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)],
    body: PublishRentalRequest,
    service: Annotated[MarketplaceRentalPublicationService, Depends(get_rental_publication_service)],
):
    if request.query_params:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Rental publication does not use query parameters.",
        )
    try:
        result = await service.publish(principal=principal, fields=body.model_dump())
    except RentalPublicationAccessError:
        raise invalid_token_error() from None
    except RentalPublicationValidationError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Rental listing fields are invalid.",
        ) from None
    except (ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Rental publication is unavailable.",
        ) from None

    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=result, request_id=request.state.request_id)


class RentalLocationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    q: str | None = Field(default=None, max_length=100)
    language: Literal["de", "en", "nl", "pl", "pt", "ru", "uk"] | None = None
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class RentalLocationResponse(BaseModel):
    data: tuple[RentalLocationItem, ...]
    meta: RentalSearchMeta
    request_id: str


def get_rental_location_service(session=Depends(get_api_session)):
    return MarketplaceRentalLocationService(session)


async def read_rental_locations(request, response, principal, query, service, *, country_id):
    try:
        result = await service.read(
            principal=principal, country_id=country_id, query=query.q, language=query.language,
            page=decode_page_cursor(query.cursor), limit=query.limit,
        )
    except PermissionError:
        raise invalid_token_error() from None
    except ValueError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Rental place selection is invalid.",
        ) from None

    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(
        data=result.items, request_id=request.state.request_id,
        meta={
            "limit": query.limit,
            "next_cursor": None if result.next_page is None else encode_page_cursor(result.next_page),
        },
    )


@router.get("/countries", response_model=RentalLocationResponse)
async def list_rental_countries(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)],
    query: Annotated[RentalLocationQuery, Query()],
    service: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    return await read_rental_locations(request, response, principal, query, service, country_id=None)


@router.get("/countries/{country_id}/cities", response_model=RentalLocationResponse)
async def list_rental_cities(
    country_id: UUID,
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)],
    query: Annotated[RentalLocationQuery, Query()],
    service: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    return await read_rental_locations(request, response, principal, query, service, country_id=country_id)


class BotRentalLocationQuery(RentalLocationQuery):
    country_id: UUID | None = None


bot_router = APIRouter(
    prefix="/platform/bot/marketplace/rental-listings",
    include_in_schema=False,
)


async def require_rental_bot_principal(
    context=Depends(require_platform_bot_context),
    users=Depends(get_platform_bot_users),
    rates=Depends(get_platform_bot_rates),
):
    try:
        user = await require_canonical_bot_user(context, users, rates)
        return ApiPlatformPrincipal(user.id)
    except Exception as error:
        raise platform_bot_failure(error) from None


@bot_router.post("/publish", response_model=RentalPublicationResponse, status_code=201)
async def publish_bot_rental_listing(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    body: PublishRentalRequest,
    service: Annotated[MarketplaceRentalPublicationService, Depends(get_rental_publication_service)],
):
    return await publish_rental_listing(request, response, principal, body, service)


@bot_router.get("/search", response_model=RentalSearchResponse)
async def search_bot_rental_listings(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    query: Annotated[RentalSearchQuery, Query()],
    service: Annotated[MarketplaceRentalSearchService, Depends(get_rental_search_service)],
):
    return await search_rental_listings(request, response, principal, query, service)


class WithdrawRentalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: int = Field(strict=True, ge=1, lt=2**63 - 1)


class EditRentalRequest(RentalListingEditFields):
    country_id: UUID = Field(strict=False)
    city_id: UUID = Field(strict=False)
    expected_row_version: int = Field(strict=True, ge=1, lt=2**63 - 1)


async def change_bot_owned_listing(request, response, principal, service, listing_id, version, fields):
    try:
        result = await service.change_owned(
            principal=principal, listing_id=listing_id, expected_row_version=version, fields=fields,
        )
    except RentalPublicationAccessError:
        raise invalid_token_error() from None
    except OwnedRentalListingNotFound:
        raise ApiHttpError(status_code=404, code="not_found", message="Rental listing not found.") from None
    except OwnedRentalListingConflict:
        raise ApiHttpError(status_code=409, code="version_conflict", message="Rental listing changed.") from None
    except RentalPublicationValidationError:
        raise ApiHttpError(status_code=422, code="validation_error", message="Rental listing fields are invalid.") from None
    except (ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(status_code=503, code="service_unavailable", message="Rental listing is unavailable.") from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=result, request_id=request.state.request_id)


@bot_router.patch("/mine/{listing_id}", response_model=RentalPublicationResponse)
async def edit_bot_owned_listing(
    listing_id: UUID,
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    body: EditRentalRequest,
    service: Annotated[MarketplaceRentalPublicationService, Depends(get_rental_publication_service)],
):
    return await change_bot_owned_listing(
        request, response, principal, service, listing_id, body.expected_row_version,
        body.edit_values(exclude={"expected_row_version"}),
    )


@bot_router.post("/mine/{listing_id}/withdraw", response_model=RentalPublicationResponse)
async def withdraw_bot_owned_listing(
    listing_id: UUID,
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    body: WithdrawRentalRequest,
    service: Annotated[MarketplaceRentalPublicationService, Depends(get_rental_publication_service)],
):
    return await change_bot_owned_listing(
        request, response, principal, service, listing_id, body.expected_row_version, None,
    )


class OwnedRentalListingQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: RentalListingLanguage
    limit: int = Field(default=5, ge=1, le=20)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class OwnedRentalListingResponse(BaseModel):
    data: tuple[OwnedRentalListingItem, ...]
    meta: RentalSearchMeta
    request_id: str


@bot_router.get("/mine", response_model=OwnedRentalListingResponse)
async def list_bot_owned_rental_listings(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    query: Annotated[OwnedRentalListingQuery, Query()],
    service: Annotated[MarketplaceRentalSearchService, Depends(get_rental_search_service)],
):
    try:
        result = await service.list_owned(
            principal=principal, language=query.language,
            page=decode_page_cursor(query.cursor), limit=query.limit,
        )
    except RentalSearchAccessError:
        raise invalid_token_error() from None
    except ValueError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Invalid rental listing page.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(
        data=result.items, request_id=request.state.request_id,
        meta={
            "limit": query.limit,
            "next_cursor": None if result.next_page is None else encode_page_cursor(result.next_page),
        },
    )


@bot_router.get("/locations", response_model=RentalLocationResponse)
async def list_bot_rental_locations(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    query: Annotated[BotRentalLocationQuery, Query()],
    service: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    return await read_rental_locations(
        request, response, principal, query, service, country_id=query.country_id,
    )


class RentalCityDiscoveryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    country_id: UUID
    query: str = Field(min_length=2, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    language: Literal["de", "en", "nl", "pl", "pt", "ru", "uk"]


class RentalCityAlternativesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: tuple[RentalCityAlternative, ...]
    meta: dict
    request_id: str


@bot_router.get("/city-alternatives", response_model=RentalCityAlternativesResponse)
async def find_bot_rental_city_alternatives(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    query: Annotated[RentalCityDiscoveryQuery, Query()],
    service: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    try:
        data = await service.city_alternatives(principal=principal, **query.model_dump())
    except PermissionError:
        raise invalid_token_error() from None
    except SQLAlchemyError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="City search is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=data, request_id=request.state.request_id)


class RentalCitySelection(RentalCityDiscoveryQuery):
    key: str = Field(pattern=r"^(node|way|relation):[0-9]{1,20}$")


class RentalCityDiscoveryResponse(BaseModel):
    data: tuple[RentalCityCandidate, ...]
    meta: dict
    request_id: str


class RentalCitySelectionResponse(BaseModel):
    data: RentalLocationItem
    meta: dict
    request_id: str


@bot_router.get("/city-candidates", response_model=RentalCityDiscoveryResponse)
async def discover_bot_rental_cities(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    query: Annotated[RentalCityDiscoveryQuery, Query()],
    service: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    try:
        data = await service.discover_cities(principal=principal, **query.model_dump())
    except (GeoProviderError, SQLAlchemyError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="City search is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=data, request_id=request.state.request_id)


@bot_router.post("/city-selection", response_model=RentalCitySelectionResponse)
async def confirm_bot_rental_city(
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    selection: RentalCitySelection,
    service: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    try:
        data = await service.confirm_city(principal=principal, **selection.model_dump())
    except ValueError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="The city result is unavailable.",
        ) from None
    except (GeoProviderError, SQLAlchemyError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="City selection is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=data, request_id=request.state.request_id)


class RentalListingDetailResponse(BaseModel):
    data: RentalListingDetail
    meta: dict
    request_id: str


async def read_rental_listing(request, response, principal, listing_id, service, language):
    if set(request.query_params) - {"language"} or len(request.query_params.multi_items()) > 1:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Rental listing query is invalid.",
        )
    try:
        item = await service.read_listing(principal=principal, listing_id=listing_id, language=language)
    except RentalSearchAccessError:
        raise invalid_token_error() from None
    if item is None:
        raise ApiHttpError(status_code=404, code="not_found", message="Rental listing not found.")
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=item, request_id=request.state.request_id)


@router.get("/{listing_id}", response_model=RentalListingDetailResponse)
async def get_rental_listing(
    listing_id: UUID,
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)],
    service: Annotated[MarketplaceRentalSearchService, Depends(get_rental_search_service)],
    language: RentalListingLanguage | None = None,
):
    return await read_rental_listing(request, response, principal, listing_id, service, language)


@bot_router.get("/details/{listing_id}", response_model=RentalListingDetailResponse)
async def get_bot_rental_listing(
    listing_id: UUID,
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    service: Annotated[MarketplaceRentalSearchService, Depends(get_rental_search_service)],
    language: RentalListingLanguage | None = None,
):
    return await read_rental_listing(request, response, principal, listing_id, service, language)

class RentalPhotoResponse(BaseModel):
    data: RentalPhotoLink
    meta: dict
    request_id: str


def get_rental_photo_service(session=Depends(get_api_session)):
    return MarketplaceRentalPhotoService(session)


PhotoService = Annotated[MarketplaceRentalPhotoService, Depends(get_rental_photo_service)]
PhotoVersion = Annotated[int, Query(ge=1, lt=2**63 - 1)]
PhotoPrincipal = Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)]
BotPhotoPrincipal = Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)]


async def rental_photo_action(request, response, operation):
    try:
        value = await operation
    except RentalPublicationAccessError:
        raise invalid_token_error() from None
    except OwnedRentalListingNotFound:
        raise ApiHttpError(status_code=404, code="not_found", message="Rental photo or listing not found.") from None
    except OwnedRentalListingConflict:
        raise ApiHttpError(status_code=409, code="version_conflict", message="Rental listing changed.") from None
    except (PortfolioFileValidationError, RentalPublicationValidationError):
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid rental photo.") from None
    except (PortfolioStorageError, ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(status_code=503, code="service_unavailable", message="Rental photo is unavailable.") from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=value, request_id=request.state.request_id)


async def upload_rental_photo(request, response, principal, listing_id, expected_row_version, service):
    if set(request.query_params) != {"expected_row_version"} or len(request.query_params.multi_items()) != 1:
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid photo query.")
    mime_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime_type not in RENTAL_PHOTO_TYPES:
        raise ApiHttpError(status_code=415, code="unsupported_photo_type", message="Choose JPG, PNG or WEBP.")
    content = bytearray()
    async for chunk in request.stream():
        if len(chunk) > PHOTO_MAX_SIZE - len(content):
            raise ApiHttpError(status_code=413, code="photo_too_large", message="Rental photo exceeds 10 MiB.")
        content.extend(chunk)
    return await rental_photo_action(request, response, service.replace(
        principal=principal, listing_id=listing_id, expected_row_version=expected_row_version,
        mime_type=mime_type, content=bytes(content),
    ))


@router.get("/{listing_id}/photo", response_model=RentalPhotoResponse)
async def get_rental_photo(
    listing_id: UUID, request: Request, response: Response, principal: PhotoPrincipal, service: PhotoService,
):
    return await rental_photo_action(request, response, service.read(principal=principal, listing_id=listing_id))


@bot_router.get("/details/{listing_id}/photo", response_model=RentalPhotoResponse)
async def get_bot_rental_photo(
    listing_id: UUID, request: Request, response: Response, principal: BotPhotoPrincipal, service: PhotoService,
):
    return await rental_photo_action(request, response, service.read(principal=principal, listing_id=listing_id))


@bot_router.get("/details/{listing_id}/photo-content")
async def get_bot_rental_photo_content(listing_id: UUID, principal: BotPhotoPrincipal, service: PhotoService):
    try:
        content, mime = await service.read_content(principal=principal, listing_id=listing_id)
    except RentalPublicationAccessError:
        raise invalid_token_error() from None
    except OwnedRentalListingNotFound:
        raise ApiHttpError(status_code=404, code="not_found", message="Rental photo not found.") from None
    except (PortfolioStorageError, SQLAlchemyError):
        raise ApiHttpError(status_code=503, code="service_unavailable", message="Rental photo is unavailable.") from None
    return Response(content, media_type=mime, headers={"Cache-Control": "private, no-store"})


@router.put("/{listing_id}/photo", response_model=RentalPublicationResponse, openapi_extra={
    "requestBody": {"required": True, "content": {
        mime: {"schema": {"type": "string", "format": "binary"}} for mime in RENTAL_PHOTO_TYPES
    }},
})
async def put_rental_photo(
    listing_id: UUID, expected_row_version: PhotoVersion, request: Request, response: Response,
    principal: PhotoPrincipal, service: PhotoService,
):
    return await upload_rental_photo(request, response, principal, listing_id, expected_row_version, service)


@bot_router.put("/mine/{listing_id}/photo", response_model=RentalPublicationResponse)
async def put_bot_rental_photo(
    listing_id: UUID, expected_row_version: PhotoVersion, request: Request, response: Response,
    principal: BotPhotoPrincipal, service: PhotoService,
):
    return await upload_rental_photo(request, response, principal, listing_id, expected_row_version, service)


# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1

# MARKETPLACE_RENTAL_PHOTO_API_V1

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_DISPLAY_V1

# MARKETPLACE_RENTAL_CARD_LANGUAGE_V1
