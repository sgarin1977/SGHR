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
    MarketplaceRentalLocationService, RentalCityCandidate, RentalLocationItem,
)
from services.marketplace_rental_publication import (
    MarketplaceRentalPublicationService, PublishedRentalListing, RentalPublicationAccessError,
    OwnedRentalListingConflict, OwnedRentalListingNotFound, RentalListingEditFields,
    RentalPublicationForm, RentalPublicationValidationError,
)
from services.marketplace_rental_search import (
    MarketplaceRentalSearchService, RentalListingDetail, RentalSearchAccessError, RentalSearchFilters,
    OwnedRentalListingItem, RentalListingLanguage, RentalSearchItem, RentalSearchValidationError,
)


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


async def read_rental_listing(request, response, principal, listing_id, service):
    if request.query_params:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Rental listing does not use query parameters.",
        )
    try:
        item = await service.read_listing(principal=principal, listing_id=listing_id)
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
):
    return await read_rental_listing(request, response, principal, listing_id, service)


@bot_router.get("/details/{listing_id}", response_model=RentalListingDetailResponse)
async def get_bot_rental_listing(
    listing_id: UUID,
    request: Request,
    response: Response,
    principal: Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)],
    service: Annotated[MarketplaceRentalSearchService, Depends(get_rental_search_service)],
):
    return await read_rental_listing(request, response, principal, listing_id, service)
