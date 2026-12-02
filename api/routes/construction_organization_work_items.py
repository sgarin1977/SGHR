"""Read and edit the current organization's work catalog."""
import base64
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from api.settings import ApiConfigurationError, ApiIdempotencySettings
from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.construction.construction_content_translation import ContentTranslationUnavailable
from services.module_access import ModuleDisabledError, SuiteDisabledError
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_organization_work_item_workflow import (
    WorkItemWriteInProgressError, build_construction_organization_work_item_workflow,
)
from services.construction.construction_organization_work_items import (
    ConstructionWorkItemNotFoundError, ConstructionWorkItemValidationError,
    WorkItemChange, WorkItemDefinition, WorkItemNamePresentation, WorkItemPage, WorkItemState,
    WorkItemTranslationContextChanged, build_construction_organization_work_item_service,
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


class WorkItemTranslatedNameData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    display_text: StrictStr
    source_language: StrictStr
    source_version: SettingsVersion
    translation_status: Literal["VERIFIED", "AUTO_TRANSLATED"] | None


class WorkItemListTranslations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_language: StrictStr
    names: list[WorkItemTranslatedNameData]


class WorkItemLocalizedListMeta(WorkItemListMeta):
    translations: WorkItemListTranslations


class WorkItemListEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[WorkItemReadData]
    meta: WorkItemListMeta | WorkItemLocalizedListMeta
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
    if isinstance(error, (ModuleDisabledError, SuiteDisabledError)):
        return ApiHttpError(status_code=403, code="MODULE_DISABLED", message="Construction module is unavailable.")
    if isinstance(error, ContentTranslationUnavailable):
        return ApiHttpError(status_code=503, code="TRANSLATION_UNAVAILABLE", message="Work item translation is unavailable.")
    if isinstance(error, WorkItemTranslationContextChanged):
        return ApiHttpError(status_code=409, code="SOURCE_CONTEXT_CHANGED", message="Refresh the work item and retry.")
    if isinstance(error, (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Work item access is unavailable.")
    if isinstance(error, ConstructionRowVersionConflictError):
        return ApiHttpError(status_code=409, code=error.code, message=str(error))
    if isinstance(error, ConstructionWorkItemNotFoundError):
        return ApiHttpError(status_code=404, code="not_found", message="Work item is unavailable.")
    if isinstance(error, ConstructionWorkItemValidationError):
        return ApiHttpError(status_code=422, code="validation_error", message="Work item request is invalid.")
    return ApiHttpError(status_code=500, code="internal_error", message="Work item read failed.")


def no_store(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def get_work_item_service(
    session=Depends(get_construction_scoped_session), platform_session=Depends(get_api_session),
):
    return build_construction_organization_work_item_service(session=session, platform_session=platform_session)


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
        422: {"description": "Invalid work item request"},
        500: {"description": "Work item operation failed"},
    },
)
read_permission = require_construction_permission("construction.pricing.read")


@router.get(
    "", response_model=WorkItemListEnvelope, dependencies=[Depends(read_permission)],
    description="Original names remain in data. include_translations=true adds names for the current page.",
    responses={
        409: {"description": "Work item page or translation context changed"},
        503: {"description": "Work item translation is unavailable"},
    },
)
async def list_work_items(
    request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=CURSOR_LENGTH),
    include_translations: Literal["false", "true"] = Query(default="false"),
    actor=Depends(get_current_actor), service=Depends(get_work_item_service),
):
    try:
        localized = include_translations == "true"
        if set(request.query_params) - {"limit", "cursor", "include_translations"} or any(
            len(request.query_params.getlist(name)) != 1 for name in request.query_params
        ):
            raise ConstructionWorkItemValidationError("Work item query is invalid.")
        after_id = decode_cursor(cursor, actor=actor)
        options = {"include_translations": True} if localized else {}
        page = await service.list_items(actor=actor, limit=limit, after_id=after_id, **options)
        if not isinstance(page, WorkItemPage) or len(page.items) > limit:
            raise ValueError("Invalid work item page.")
        data = [public_item(item, actor=actor) for item in page.items]
        continuation = None
        if page.next_after_id is not None:
            if not isinstance(page.next_after_id, UUID) or len(data) != limit or data[-1].id != page.next_after_id:
                raise ValueError("Invalid work item continuation.")
            continuation = encode_cursor(page.next_after_id, actor=actor)
        meta = {"pagination": {"next_cursor": continuation}}
        if localized:
            names = page.translated_names
            if not isinstance(names, tuple) or len(names) != len(page.items) or any(
                not isinstance(entry, WorkItemNamePresentation)
                or entry.item != item or entry.target_language != actor.language_code
                for entry, item in zip(names, page.items)
            ):
                raise ValueError("Work item translation page differs.")
            meta["translations"] = WorkItemListTranslations(
                target_language=actor.language_code,
                names=[
                    WorkItemTranslatedNameData(
                        item_id=entry.item.id, display_text=entry.display_name,
                        source_language=entry.item.source_language, source_version=entry.item.row_version,
                        translation_status=entry.translation_status,
                    )
                    for entry in names
                ],
            )
    except Exception as error:
        raise read_error(error) from None
    no_store(response)
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


@router.get(
    "/{item_id}", response_model=WorkItemReadEnvelope, dependencies=[Depends(read_permission)],
    responses={
        404: {"description": "Work item unavailable in the current organization"},
        409: {"description": "Work item or translation context changed"},
        503: {"description": "Work item translation is unavailable"},
    },
)
async def read_work_item(
    item_id: UUID, request: Request, response: Response,
    include_translations: Literal["false", "true"] = Query(default="false"),
    actor=Depends(get_current_actor), service=Depends(get_work_item_service),
):
    try:
        if set(request.query_params) - {"include_translations"} or len(
            request.query_params.getlist("include_translations")
        ) > 1:
            raise ConstructionWorkItemValidationError("Work item detail selector is invalid.")
        meta = None
        if include_translations == "true":
            result = await service.get_localized_item(actor=actor, item_id=item_id)
            if not isinstance(result, WorkItemNamePresentation) or result.target_language != actor.language_code:
                raise ValueError("Work item translation response context differs.")
            item = result.item
            meta = {"translations": {"name": {
                "display_text": result.display_name,
                "target_language": result.target_language,
                "source_language": item.source_language,
                "source_version": item.row_version,
                "translation_status": result.translation_status,
            }}}
        else:
            item = await service.get_item(actor=actor, item_id=item_id)
        data = public_item(item, actor=actor, requested_id=item_id)
    except Exception as error:
        raise read_error(error) from None
    no_store(response)
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


class WorkItemPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: SettingsVersion
    name: StrictStr = Field(default_factory=str)
    unit_code: StrictStr = Field(default_factory=str)
    work_phase_code: StrictStr = Field(default_factory=str)
    source_language: StrictStr = Field(default_factory=str)
    active: StrictBool = Field(default_factory=bool)


class WorkItemWriteData(WorkItemReadData):
    changed: StrictBool


class WorkItemWriteEnvelope(WorkItemReadEnvelope):
    data: WorkItemWriteData


def require_work_item_key(
    request: Request,
    value: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
):
    if request.query_params or len(request.headers.getlist("Idempotency-Key")) != 1 or not value.strip():
        raise read_error(ConstructionWorkItemValidationError())
    return value


def get_work_item_write_workflow(
    _key=Depends(require_work_item_key),
    session=Depends(get_construction_scoped_session),
):
    try:
        settings = ApiIdempotencySettings.from_env()
        return build_construction_organization_work_item_workflow(
            session=session, idempotency_encryption_key=settings.encryption_key,
        )
    except (ApiConfigurationError, TypeError, ValueError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Work item write runtime is unavailable.",
        ) from None


def write_error(error):
    if isinstance(error, ApiIdempotencyKeyReusedError):
        return ApiHttpError(
            status_code=409, code="IDEMPOTENCY_KEY_REUSED",
            message="Idempotency key was reused with a different request.",
        )
    if isinstance(error, WorkItemWriteInProgressError):
        return ApiHttpError(status_code=409, code="idempotency_in_progress", message="Work item write is processing.")
    if isinstance(error, ConstructionRowVersionConflictError):
        return ApiHttpError(status_code=409, code=error.code, message=str(error))
    mapped = read_error(error)
    if mapped.status_code == 500:
        return ApiHttpError(status_code=500, code="internal_error", message="Work item write failed.")
    return mapped


async def write_response(*, actor, body, workflow, key, request, response, item_id=None):
    options = {"actor": actor, "idempotency_key": key, "trace_id": request.state.request_id}
    try:
        if item_id is None:
            fields = body.model_dump()
            result = await workflow.create_item(fields=fields, **options)
        else:
            fields = body.model_dump(exclude_unset=True, exclude={"expected_row_version"})
            result = await workflow.update_item(
                item_id=item_id, expected_row_version=body.expected_row_version, fields=fields, **options,
            )
        if not isinstance(result, WorkItemChange) or type(result.changed) is not bool:
            raise ValueError("Invalid work item write result.")
        state = result.item
        data = public_item(state, actor=actor, requested_id=item_id)
        if any(getattr(state, name) != value for name, value in fields.items()):
            raise ValueError("Work item write fields differ.")
        if item_id is None:
            if not result.changed or state.created_by != actor.user_id or state.row_version != 1:
                raise ValueError("Created work item context differs.")
        elif state.row_version != body.expected_row_version + int(result.changed):
            raise ValueError("Updated work item version differs.")
        payload = WorkItemWriteData.model_validate(data.model_dump() | {"changed": result.changed})
    except Exception as error:
        raise write_error(error) from None
    no_store(response)
    return success_envelope(data=payload, request_id=request.state.request_id)


edit_permission = require_construction_permission("construction.pricing.edit")
WRITE_ERRORS = {
    409: {"description": "ROW_VERSION_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"},
    503: {"description": "Work item write runtime is unavailable"},
}


@router.post("", status_code=201, response_model=WorkItemWriteEnvelope,
             dependencies=[Depends(edit_permission)], responses=WRITE_ERRORS)
async def create_work_item(
    body: WorkItemDefinition, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_work_item_key),
    workflow=Depends(get_work_item_write_workflow),
):
    return await write_response(actor=actor, body=body, workflow=workflow, key=key, request=request, response=response)


@router.patch("/{item_id}", response_model=WorkItemWriteEnvelope,
              dependencies=[Depends(edit_permission)], responses=WRITE_ERRORS)
async def update_work_item(
    item_id: UUID, body: WorkItemPatchRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_work_item_key),
    workflow=Depends(get_work_item_write_workflow),
):
    return await write_response(
        actor=actor, body=body, workflow=workflow, key=key, request=request, response=response, item_id=item_id,
    )
