"""Private job applications over the trusted Telegram transport."""
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.auth import invalid_token_error
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.marketplace_chat_notifications import notify_chat_message
from api.pagination import decode_page_cursor, encode_page_cursor
from api.responses import success_envelope
from api.routes.marketplace_rental_listings import require_rental_bot_principal
from services.api_platform_principal import ApiPlatformPrincipal, ApiPlatformPrincipalOperationError
from services.marketplace_job_applications import (
    ApplicationAccessError, ApplicationConflict, ApplicationDecisionInput,
    ApplicationInputError, ApplicationMessageInput, ApplicationMessageView,
    ApplicationNotFound, ApplicationRole, ApplicationView, MarketplaceJobApplicationService,
)


router = APIRouter(prefix="/platform/bot/marketplace/job-applications", include_in_schema=False)


def get_job_application_service(session=Depends(get_api_session)):
    return MarketplaceJobApplicationService(session)


Principal = Annotated[ApiPlatformPrincipal, Depends(require_rental_bot_principal)]
Service = Annotated[MarketplaceJobApplicationService, Depends(get_job_application_service)]


class ApplicationApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vacancy_id: UUID
    introduction: str | None = Field(default=None, strict=True, max_length=4000)


class ApplicationListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: ApplicationRole = "applicant"
    limit: int = Field(default=5, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=128)


class ApplicationMessageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    before_id: UUID | None = None
    limit: int = Field(default=6, ge=1, le=50)


class EmptyMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApplicationListMeta(EmptyMeta):
    next_cursor: str | None = Field(min_length=1, max_length=128)


class ApplicationMessageListMeta(EmptyMeta):
    next_before_id: UUID | None


class ApplicationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: ApplicationView
    meta: EmptyMeta
    request_id: str


class ApplicationListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: tuple[ApplicationView, ...]
    meta: ApplicationListMeta
    request_id: str


class ApplicationMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: ApplicationMessageView
    meta: EmptyMeta
    request_id: str


class ApplicationMessageListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: tuple[ApplicationMessageView, ...]
    meta: ApplicationMessageListMeta
    request_id: str


@contextmanager
def translate_application_errors():
    try:
        yield
    except ApplicationAccessError:
        raise invalid_token_error() from None
    except ApplicationNotFound:
        raise ApiHttpError(status_code=404, code="not_found", message="Application or vacancy unavailable.") from None
    except ApplicationInputError:
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid application request.") from None
    except ApplicationConflict:
        raise ApiHttpError(status_code=409, code="job_application_conflict", message="Application or message changed.") from None
    except (ApiPlatformPrincipalOperationError, SQLAlchemyError):
        raise ApiHttpError(status_code=503, code="service_unavailable", message="Applications are unavailable.") from None


def require_no_query(request: Request):
    if request.query_params:
        raise ApiHttpError(status_code=422, code="validation_error", message="Unexpected application selector.")


def application_envelope(request, response, *, data, meta=None):
    response.headers["Cache-Control"] = "private, no-store"
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


@router.get("", response_model=ApplicationListResponse)
async def list_applications(
    request: Request, response: Response, principal: Principal, service: Service,
    query: Annotated[ApplicationListQuery, Query()],
):
    page = decode_page_cursor(query.cursor)
    with translate_application_errors():
        data, has_more = await service.list_applications(
            principal=principal, role=query.role, page=page, limit=query.limit,
        )
    return application_envelope(
        request, response, data=data, meta={"next_cursor": encode_page_cursor(page + 1) if has_more else None},
    )


@router.post("", response_model=ApplicationResponse, dependencies=[Depends(require_no_query)])
async def apply_to_vacancy(
    request: Request, response: Response, principal: Principal, service: Service, body: ApplicationApplyRequest,
):
    with translate_application_errors():
        data, created = await service.apply(
            principal=principal, vacancy_id=body.vacancy_id, introduction=body.introduction, report_insert=True,
        )
    await notify_chat_message(
        request, service=service, principal=principal, kind="j", thread_id=data.id, created=created,
    )
    return application_envelope(request, response, data=data)


@router.get("/{application_id}", response_model=ApplicationResponse, dependencies=[Depends(require_no_query)])
async def read_application(
    application_id: UUID, request: Request, response: Response, principal: Principal, service: Service,
):
    with translate_application_errors():
        data = await service.read_application(principal=principal, application_id=application_id)
    return application_envelope(request, response, data=data)


@router.post("/{application_id}/decision", response_model=ApplicationResponse, dependencies=[Depends(require_no_query)])
async def decide_application(
    application_id: UUID, request: Request, response: Response,
    principal: Principal, service: Service, body: ApplicationDecisionInput,
):
    with translate_application_errors():
        data, changed = await service.decide(
            principal=principal, application_id=application_id, request=body, report_change=True,
        )
    await notify_chat_message(
        request, service=service, principal=principal, kind="j", thread_id=application_id,
        created=changed and data.status == "accepted", notice_key="marketplace_job_application_accepted_notice",
    )
    return application_envelope(request, response, data=data)


@router.get("/{application_id}/messages", response_model=ApplicationMessageListResponse)
async def list_application_messages(
    application_id: UUID, request: Request, response: Response,
    principal: Principal, service: Service, query: Annotated[ApplicationMessageQuery, Query()],
):
    with translate_application_errors():
        data, cursor = await service.list_messages(
            principal=principal, application_id=application_id, before_id=query.before_id, limit=query.limit,
        )
    return application_envelope(request, response, data=data, meta={"next_before_id": cursor})


@router.post("/{application_id}/messages", response_model=ApplicationMessageResponse, dependencies=[Depends(require_no_query)])
async def send_application_message(
    application_id: UUID, request: Request, response: Response,
    principal: Principal, service: Service, body: ApplicationMessageInput,
):
    with translate_application_errors():
        data, created = await service.send_message(
            principal=principal, application_id=application_id, message=body, report_insert=True,
        )
    await notify_chat_message(
        request, service=service, principal=principal, kind="j", thread_id=application_id, created=created,
    )
    return application_envelope(request, response, data=data)
