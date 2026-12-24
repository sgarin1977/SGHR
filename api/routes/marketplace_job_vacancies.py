"""HTTP and trusted Telegram transport for marketplace vacancies."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.auth import invalid_token_error
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.pagination import decode_page_cursor, encode_page_cursor
from api.routes.marketplace_rental_listings import (
    get_rental_location_service,
    require_marketplace_principal, require_rental_bot_principal as require_marketplace_bot_principal,
)
from api.responses import success_envelope
from services.specialist import build_specialist_text_search_service
from services.api_platform_principal import ApiPlatformPrincipal, ApiPlatformPrincipalOperationError
from services.marketplace_rental_geography import MarketplaceRentalLocationService, VacancyPhrasePlace
from services.marketplace_job_vacancies import (
    VACANCY_EDIT_PRESERVE_FIELDS,
    OwnedVacancyConflict, OwnedVacancyItem, OwnedVacancyNotFound,
    MarketplaceJobVacancyService, VacancyAccessError, VacancyFilters, VacancyItem,
    VacancyPublication, VacancyPublicationError, VacancyPublicationResult, VacancySalaryError,
)


class VacancySearchQuery(VacancyFilters):
    model_config = ConfigDict(extra="forbid", strict=False)

    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class VacancyPublicationRequest(VacancyPublication):
    country_id: UUID | None = Field(default=None, strict=False)
    city_id: UUID | None = Field(default=None, strict=False)
    profession_id: UUID | None = Field(default=None, strict=False)
    remote_country_id: UUID | None = Field(default=None, strict=False)


class VacancySearchMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(strict=True, ge=1, le=50)
    next_cursor: str | None = Field(min_length=1, max_length=128)


class VacancySearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: tuple[VacancyItem, ...]
    meta: VacancySearchMeta
    request_id: str


class VacancyPublicationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    data: VacancyPublicationResult
    meta: dict
    request_id: str


def get_vacancy_service(session=Depends(get_api_session)):
    return MarketplaceJobVacancyService(session)


Service = Annotated[MarketplaceJobVacancyService, Depends(get_vacancy_service)]
Principal = Annotated[ApiPlatformPrincipal, Depends(require_marketplace_principal)]
BotPrincipal = Annotated[ApiPlatformPrincipal, Depends(require_marketplace_bot_principal)]
SearchQuery = Annotated[VacancySearchQuery, Query()]

router = APIRouter(prefix="/marketplace/job-vacancies")
bot_router = APIRouter(prefix="/platform/bot/marketplace/job-vacancies", include_in_schema=False)


async def read_vacancies(request, response, principal, query, service):
    page = decode_page_cursor(query.cursor)
    try:
        result = await service.search(
            principal=principal, filters=query.model_dump(exclude={"limit", "cursor"}),
            page=page, limit=query.limit,
        )
    except VacancyAccessError:
        raise invalid_token_error() from None
    except ValueError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Vacancy search filters are invalid.",
        ) from None
    except SQLAlchemyError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Vacancy search is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(
        data=result.items, request_id=request.state.request_id,
        meta={"limit": query.limit, "next_cursor": (
            None if result.next_page is None else encode_page_cursor(result.next_page)
        )},
    )


async def create_vacancy(request, response, principal, body, service):
    if request.query_params:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Vacancy publication does not use query parameters.",
        )
    try:
        result = await service.publish(principal=principal, fields=body.model_dump())
    except VacancyAccessError:
        raise invalid_token_error() from None
    except VacancySalaryError as error:
        raise ApiHttpError(status_code=422, code="validation_error", message=str(error)) from None
    except VacancyPublicationError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Vacancy location or profession is unavailable.",
        ) from None
    except (ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Vacancy publication is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=result, request_id=request.state.request_id)


@router.get("", response_model=VacancySearchResponse)
async def search_vacancies(
    request: Request, response: Response, principal: Principal, query: SearchQuery, service: Service,
):
    return await read_vacancies(request, response, principal, query, service)


@router.post("", response_model=VacancyPublicationResponse, status_code=201)
async def publish_vacancy(
    request: Request, response: Response, principal: Principal, body: VacancyPublicationRequest, service: Service,
):
    return await create_vacancy(request, response, principal, body, service)


class ProfessionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=100)
    language: Literal["uk", "ru", "en", "pt", "pl", "de", "nl"]


class ProfessionOption(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: UUID
    name: str


class ProfessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: tuple[ProfessionOption, ...]
    meta: dict
    request_id: str


@bot_router.get("/professions", response_model=ProfessionResponse)
async def search_bot_professions(
    request: Request, response: Response, principal: BotPrincipal,
    query: Annotated[ProfessionQuery, Query()],
    session=Depends(get_api_session),
):
    try:
        items = await build_specialist_text_search_service(session).search_profession_options(
            query.query, language=query.language, limit=8,
        )
    except SQLAlchemyError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Profession search is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(
        data=tuple(ProfessionOption(id=item.id, name=item.name) for item in items),
        request_id=request.state.request_id,
    )


class VacancyPhraseQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=3, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")
    language: Literal["de", "en", "nl", "pl", "pt", "ru", "uk"]


class VacancyPhraseResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: VacancyPhrasePlace | None
    meta: dict
    request_id: str


@bot_router.get("/search-place", response_model=VacancyPhraseResponse)
async def resolve_bot_vacancy_phrase(
    request: Request, response: Response, principal: BotPrincipal,
    query: Annotated[VacancyPhraseQuery, Query()],
    geography: Annotated[MarketplaceRentalLocationService, Depends(get_rental_location_service)],
):
    try:
        data = await geography.resolve_vacancy_phrase(principal=principal, **query.model_dump())
    except PermissionError:
        raise invalid_token_error() from None
    except SQLAlchemyError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="City search is unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=data, request_id=request.state.request_id)


@bot_router.get("/search", response_model=VacancySearchResponse)
async def search_bot_vacancies(
    request: Request, response: Response, principal: BotPrincipal, query: SearchQuery, service: Service,
):
    return await read_vacancies(request, response, principal, query, service)


@bot_router.post("/publish", response_model=VacancyPublicationResponse, status_code=201)
async def publish_bot_vacancy(
    request: Request, response: Response, principal: BotPrincipal, body: VacancyPublicationRequest, service: Service,
):
    return await create_vacancy(request, response, principal, body, service)


class OwnedVacancyQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: Literal["uk", "ru", "en", "pt", "pl", "de", "nl"]
    limit: int = Field(default=5, ge=1, le=20)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class OwnedVacancyResponse(VacancySearchResponse):
    data: tuple[OwnedVacancyItem, ...]


class VacancyEditRequest(VacancyPublicationRequest):
    expected_row_version: int = Field(strict=True, ge=1, le=2**63 - 1)


class VacancyWithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_row_version: int = Field(strict=True, ge=1, le=2**63 - 1)


@bot_router.get("/mine", response_model=OwnedVacancyResponse)
async def list_bot_owned_vacancies(
    request: Request, response: Response, principal: BotPrincipal,
    query: Annotated[OwnedVacancyQuery, Query()], service: Service,
):
    try:
        result = await service.list_owned(
            principal=principal, language=query.language, page=decode_page_cursor(query.cursor), limit=query.limit,
        )
    except VacancyAccessError:
        raise invalid_token_error() from None
    except ValueError:
        raise ApiHttpError(
            status_code=422, code="validation_error", message="Invalid vacancy page.",
        ) from None
    except SQLAlchemyError:
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Vacancies are unavailable.",
        ) from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(
        data=result.items, request_id=request.state.request_id,
        meta={
            "limit": query.limit,
            "next_cursor": None if result.next_page is None else encode_page_cursor(result.next_page),
        },
    )


async def change_bot_owned_vacancy(request, response, principal, service, vacancy_id, version, fields):
    if request.query_params:
        raise ApiHttpError(status_code=422, code="validation_error", message="Unexpected vacancy selector.")
    try:
        result = await service.change_owned(
            principal=principal, vacancy_id=vacancy_id, expected_row_version=version, fields=fields,
        )
    except VacancyAccessError:
        raise invalid_token_error() from None
    except OwnedVacancyNotFound:
        raise ApiHttpError(status_code=404, code="not_found", message="Vacancy not found.") from None
    except OwnedVacancyConflict:
        raise ApiHttpError(status_code=409, code="version_conflict", message="Vacancy changed.") from None
    except VacancySalaryError as error:
        raise ApiHttpError(status_code=422, code="validation_error", message=str(error)) from None
    except VacancyPublicationError:
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid vacancy fields.") from None
    except (ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(status_code=503, code="service_unavailable", message="Vacancy is unavailable.") from None
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=result, request_id=request.state.request_id)


@bot_router.patch("/mine/{vacancy_id}", response_model=VacancyPublicationResponse)
async def edit_bot_owned_vacancy(
    vacancy_id: UUID, request: Request, response: Response,
    principal: BotPrincipal, body: VacancyEditRequest, service: Service,
):
    omitted = {"expected_row_version"} | (VACANCY_EDIT_PRESERVE_FIELDS - body.model_fields_set)
    return await change_bot_owned_vacancy(
        request, response, principal, service, vacancy_id, body.expected_row_version,
        body.model_dump(exclude=omitted),
    )


@bot_router.post("/mine/{vacancy_id}/withdraw", response_model=VacancyPublicationResponse)
async def withdraw_bot_owned_vacancy(
    vacancy_id: UUID, request: Request, response: Response,
    principal: BotPrincipal, body: VacancyWithdrawRequest, service: Service,
):
    return await change_bot_owned_vacancy(
        request, response, principal, service, vacancy_id, body.expected_row_version, None,
    )

# MARKETPLACE_JOB_CITY_PHRASE_V1

# MARKETPLACE_JOB_ARRANGEMENT_BACKEND_V1

# MARKETPLACE_JOB_SALARY_AND_DATE_V1

# MARKETPLACE_JOB_COMPANY_V1
