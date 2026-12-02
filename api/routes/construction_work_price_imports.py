"""Submission and status polling for CON-030 work price imports."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.auth import get_current_actor, require_module, require_suite
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from api.routes.construction_price_books import check_query, require_price_book_key, respond
from services.construction.construction_jobs import ConstructionJobStatus
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_price_books import EDIT, READ, PriceBookNotFoundError, PriceBookValidationError
from services.construction.construction_work_price_import_queue import (
    WorkPriceImportJobStatus, WorkPriceImportKeyConflictError, WorkPriceImportQueued,
    WorkPriceImportNotReadyError, build_construction_work_price_import_queue,
)


class WorkPriceImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price_book_id: UUID
    source_file_id: UUID
    sheet_name: str = Field(strict=True, min_length=1, max_length=31)


class WorkPriceImportConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    import_id: UUID
    confirm: Literal[True]

    @field_validator("confirm", mode="before")
    @classmethod
    def require_explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation is required.")
        return value


class WorkPriceImportData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: UUID
    import_id: UUID


class WorkPriceImportJobData(WorkPriceImportData):
    status: ConstructionJobStatus
    progress: int = Field(ge=0, le=100)
    error_code: str | None
    result_url: str | None = None
    applied_at: datetime | None = None


class WorkPriceImportEnvelope(BaseModel):
    data: WorkPriceImportData
    meta: dict
    request_id: str


class WorkPriceImportJobEnvelope(WorkPriceImportEnvelope):
    data: WorkPriceImportJobData


def get_work_price_import_queue(
    session=Depends(get_construction_scoped_session), platform_session=Depends(get_api_session),
):
    return build_construction_work_price_import_queue(session=session, platform_session=platform_session)


def import_error(error):
    if isinstance(error, (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Work price import access is unavailable.")
    if isinstance(error, PriceBookNotFoundError):
        return ApiHttpError(status_code=404, code="not_found", message="Work price import resource is unavailable.")
    if isinstance(error, PriceBookValidationError):
        return ApiHttpError(status_code=422, code="validation_error", message="Work price import request is invalid.")
    if isinstance(error, WorkPriceImportKeyConflictError):
        return ApiHttpError(status_code=409, code="IDEMPOTENCY_KEY_REUSED", message="Idempotency key was reused.")
    if isinstance(error, WorkPriceImportNotReadyError):
        return ApiHttpError(status_code=409, code="WORK_PRICE_IMPORT_NOT_READY", message="Work price import preview is not ready.")
    return ApiHttpError(status_code=500, code="internal_error", message="Work price import operation failed.")


router = ConstructionAPIRouter(prefix="/construction", dependencies=[
    Depends(get_current_actor),
    Depends(require_suite("construction", error_code="MODULE_DISABLED")),
    Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
], responses={
    401: {"description": "Authentication required"},
    403: {"description": "Module disabled or permission required"},
    404: {"description": "not_found"},
    422: {"description": "validation_error"},
    500: {"description": "internal_error"},
})
read_permission = require_construction_permission(READ)
edit_permission = require_construction_permission(EDIT)


@router.post(
    "/imports", status_code=202, response_model=WorkPriceImportEnvelope,
    dependencies=[Depends(edit_permission)],
    responses={409: {"description": "IDEMPOTENCY_KEY_REUSED or WORK_PRICE_IMPORT_NOT_READY"}},
)
async def submit_work_price_import(
    body: WorkPriceImportRequest | WorkPriceImportConfirmationRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_price_book_key),
    queue=Depends(get_work_price_import_queue),
):
    try:
        if isinstance(body, WorkPriceImportConfirmationRequest):
            queued = await queue.submit_confirmation(actor=actor, import_id=body.import_id, idempotency_key=key)
        else:
            queued = await queue.submit(
                actor=actor, book_id=body.price_book_id, source_file_id=body.source_file_id,
                sheet_name=body.sheet_name, idempotency_key=key,
            )
        if not isinstance(queued, WorkPriceImportQueued):
            raise ValueError("Invalid import queue response.")
        data = WorkPriceImportData(job_id=queued.job_id, import_id=queued.import_id)
    except Exception as error:
        raise import_error(error) from None
    return respond(request, response, data)


@router.get(
    "/jobs/{job_id}", response_model=WorkPriceImportJobEnvelope,
    response_model_exclude_unset=True, dependencies=[Depends(read_permission)],
)
async def get_work_price_import_job(
    job_id: UUID, request: Request, response: Response,
    actor=Depends(get_current_actor), queue=Depends(get_work_price_import_queue),
):
    try:
        check_query(request)
        job = await queue.get_status(actor=actor, job_id=job_id)
        if not isinstance(job, WorkPriceImportJobStatus) or job.job_id != job_id:
            raise ValueError("Invalid import job response.")
        result = {}
        if job.preview_file_id is not None:
            result["result_url"] = request.url_for(
                "create_file_download_url", file_id=str(job.preview_file_id),
            ).path
        if job.applied_at is not None:
            result["applied_at"] = job.applied_at
        data = WorkPriceImportJobData(
            job_id=job.job_id, import_id=job.import_id, status=job.status,
            progress=job.progress, error_code=job.error_code, **result,
        )
    except Exception as error:
        raise import_error(error) from None
    return respond(request, response, data)
