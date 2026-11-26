"""Read the current organization's work catalog through Construction settings."""
import base64
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from services.construction.construction_organization_work_items import (
    ConstructionWorkItemNotFoundError, ConstructionWorkItemValidationError,
    WorkItemDefinition, WorkItemPage, WorkItemState, build_construction_organization_work_item_service,
)
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError

CURSOR_PREFIX = b"WI\x01"
CURSOR_LENGTH = 68


class WorkItemReadData(WorkItemDefinition):
    id: UUID
    row_version: SettingsVersion


class WorkItemReadEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: WorkItemReadData
    meta: dict
    request_id: str


class WorkItemPagination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: str | None = Field(
        min_length=CURSOR_LENGTH, max_length=CURSOR_LENGTH, pattern=r"^[A-Za-z0-9_-]+$",
    )


class WorkItemListMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pagination: WorkItemPagination


class WorkItemListEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[WorkItemReadData]
    meta: WorkItemListMeta
    request_id: str


def encode_cursor(item_id, *, actor):
    record = CURSOR_PREFIX + actor.tenant_id.bytes + actor.user_id.bytes + item_id.bytes
    return base64.urlsafe_b64encode(record).decode("ascii")


def decode_cursor(value, *, actor):
    if value is None:
        return None
    try:
        if len(value) != CURSOR_LENGTH:
            raise ValueError()
        record = base64.b64decode(value, altchars=b"-_", validate=True)
        if (not record.startswith(CURSOR_PREFIX + actor.tenant_id.bytes + actor.user_id.bytes)
                or base64.urlsafe_b64encode(record).decode("ascii") != value):
            raise ValueError()
        return UUID(bytes=record[-16:])
    except ValueError:
        raise ConstructionWorkItemValidationError("Work item cursor is invalid.") from None


def public_item(item, *, actor, requested_id=None):
    if (not isinstance(item, WorkItemState) or item.tenant_id != actor.tenant_id
            or (requested_id is not None and item.id != requested_id)):
        raise ValueError("Work item response context differs.")
    return WorkItemReadData.model_validate(item.model_dump(include=set(WorkItemReadData.model_fields)))


def read_error(error):
    if isinstance(error, (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Work item access is unavailable.")
    if isinstance(error, ConstructionWorkItemNotFoundError):
        return ApiHttpError(status_code=404, code="not_found", message="Work item is unavailable.")
    if isinstance(error, ConstructionWorkItemValidationError):
        return ApiHttpError(status_code=422, code="validation_error", message="Work item request is invalid.")
    return ApiHttpError(status_code=500, code="internal_error", message="Work item read failed.")


def no_store(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def get_work_item_service(session=Depends(get_construction_scoped_session)):
    return build_construction_organization_work_item_service(session=session)


router = ConstructionAPIRouter(
    prefix="/construction/settings/work-items",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_suite("construction", error_code="MODULE_DISABLED")),
        Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
    ],
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Module disabled or permission required"},
        422: {"description": "Invalid work item selector or cursor"},
        500: {"description": "Work item read failed"},
    },
)
read_permission = require_construction_permission("construction.pricing.read")


@router.get("", response_model=WorkItemListEnvelope, dependencies=[Depends(read_permission)])
async def list_work_items(
    request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=CURSOR_LENGTH),
    actor=Depends(get_current_actor), service=Depends(get_work_item_service),
):
    try:
        if set(request.query_params) - {"limit", "cursor"} or any(
            len(request.query_params.getlist(name)) != 1 for name in request.query_params
        ):
            raise ConstructionWorkItemValidationError("Work item query is invalid.")
        after_id = decode_cursor(cursor, actor=actor)
        page = await service.list_items(actor=actor, limit=limit, after_id=after_id)
        if not isinstance(page, WorkItemPage) or len(page.items) > limit:
            raise ValueError("Invalid work item page.")
        data = [public_item(item, actor=actor) for item in page.items]
        continuation = None
        if page.next_after_id is not None:
            if not isinstance(page.next_after_id, UUID) or len(data) != limit or data[-1].id != page.next_after_id:
                raise ValueError("Invalid work item continuation.")
            continuation = encode_cursor(page.next_after_id, actor=actor)
    except Exception as error:
        raise read_error(error) from None
    no_store(response)
    return success_envelope(data=data, meta={"pagination": {"next_cursor": continuation}},
                            request_id=request.state.request_id)


@router.get(
    "/{item_id}", response_model=WorkItemReadEnvelope, dependencies=[Depends(read_permission)],
    responses={404: {"description": "Work item unavailable in the current organization"}},
)
async def read_work_item(
    item_id: UUID, request: Request, response: Response,
    actor=Depends(get_current_actor), service=Depends(get_work_item_service),
):
    try:
        if request.query_params:
            raise ConstructionWorkItemValidationError("Work item detail accepts no query selectors.")
        item = await service.get_item(actor=actor, item_id=item_id)
        data = public_item(item, actor=actor, requested_id=item_id)
    except Exception as error:
        raise read_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)
