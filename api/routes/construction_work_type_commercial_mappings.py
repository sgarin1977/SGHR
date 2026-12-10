"""CON-039H settings endpoints for base work-type commercial mappings."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from api.settings import ApiConfigurationError, ApiIdempotencySettings
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import ConstructionOnboardingValidationError
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_settings_keyed_workflow import (
    ConstructionSettingsIdempotencyKeyReusedError, ConstructionSettingsOperationInProgressError,
)
from services.construction.construction_work_type_commercial_mapping_workflow import (
    CommercialMappingPatchFields, build_commercial_mapping_workflow,
)
from services.construction.construction_work_type_commercial_mappings import (
    CommercialMappingBaseDefinition, CommercialMappingConflictError, CommercialMappingReferenceUnavailable,
    CommercialMappingValidationError, build_construction_work_type_commercial_mapping_service,
)


def parse_timestamp(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected an ISO timestamp with a timezone.")
    return datetime.fromisoformat(value)


class CommercialMappingCreateRequest(CommercialMappingBaseDefinition):
    work_type_version_id: Annotated[UUID, Field(strict=False)]
    organization_work_item_id: Annotated[UUID, Field(strict=False)]
    _parse_dates = field_validator("valid_from", "valid_until", mode="before")(parse_timestamp)


class CommercialMappingPatchRequest(CommercialMappingPatchFields):
    expected_row_version: SettingsVersion
    organization_work_item_id: Annotated[UUID, Field(strict=False)] | None = None
    _parse_dates = field_validator("valid_from", "valid_until", mode="before")(parse_timestamp)


class CommercialMappingReadData(CommercialMappingBaseDefinition):
    id: UUID
    row_version: SettingsVersion


class CommercialMappingUpdatedData(CommercialMappingReadData):
    changed: bool


class CommercialMappingCreatedData(CommercialMappingBaseDefinition):
    id: UUID
    row_version: Literal[1]


class CommercialMappingCreatedEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: CommercialMappingCreatedData
    meta: dict
    request_id: str



class CommercialMappingUpdatedEnvelope(CommercialMappingCreatedEnvelope):
    data: CommercialMappingUpdatedData


class CommercialMappingReadEnvelope(CommercialMappingCreatedEnvelope):
    data: CommercialMappingReadData


class CommercialMappingListEnvelope(CommercialMappingCreatedEnvelope):
    data: list[CommercialMappingReadData]


def get_mapping_read_service(session=Depends(get_construction_scoped_session)):
    return build_construction_work_type_commercial_mapping_service(session)


def require_mapping_key(
    request: Request, value: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
):
    if request.query_params or len(request.headers.getlist("Idempotency-Key")) != 1 or not value.strip():
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid mapping request.")
    return value


def get_mapping_workflow(_key=Depends(require_mapping_key), session=Depends(get_construction_scoped_session)):
    try:
        settings = ApiIdempotencySettings.from_env()
        return build_commercial_mapping_workflow(session=session, encryption_key=settings.encryption_key)
    except (ApiConfigurationError, TypeError, ValueError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Commercial mapping write runtime is unavailable.",
        ) from None


router = ConstructionAPIRouter(
    prefix="/construction/settings/work-type-commercial-mappings",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_suite("construction", error_code="MODULE_DISABLED")),
        Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
    ],
)
edit_permission = require_construction_permission("construction.pricing.edit")


@router.post(
    "", status_code=201, response_model=CommercialMappingCreatedEnvelope, dependencies=[Depends(edit_permission)],
    responses={
        403: {"description": "MODULE_DISABLED, permission_required or forbidden"},
        404: {"description": "Unavailable published version or commercial work"},
        409: {"description": "Mapping period conflict or idempotency conflict"},
        503: {"description": "Commercial mapping write runtime unavailable"},
    },
)
async def create_base_commercial_mapping(
    body: CommercialMappingCreateRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_mapping_key), workflow=Depends(get_mapping_workflow),
):
    try:
        result = await workflow.create_base(
            actor=actor, definition=body.model_dump(), idempotency_key=key, trace_id=request.state.request_id,
        )
        data = CommercialMappingCreatedData.model_validate(
            result.model_dump(include=set(CommercialMappingCreatedData.model_fields)),
        )
    except Exception as error:
        raise mapping_write_error(error, action="creation") from None

    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(data=data, request_id=request.state.request_id)


def mapping_write_error(error, *, action):
    if isinstance(error, (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Commercial mapping access is unavailable.")
    if isinstance(error, CommercialMappingReferenceUnavailable):
        message = "Mapping source or target is unavailable." if action == "creation" else "Mapping or target is unavailable."
        return ApiHttpError(status_code=404, code="not_found", message=message)
    if isinstance(error, (CommercialMappingValidationError, ConstructionOnboardingValidationError)):
        return ApiHttpError(status_code=422, code="validation_error", message="Invalid mapping request.")
    if isinstance(error, ConstructionRowVersionConflictError):
        return ApiHttpError(status_code=409, code=error.code, message=str(error))
    if isinstance(error, CommercialMappingConflictError):
        return ApiHttpError(status_code=409, code="WORK_MAPPING_CONFLICT", message="Active mapping periods overlap.")
    if isinstance(error, ConstructionSettingsIdempotencyKeyReusedError):
        return ApiHttpError(status_code=409, code="IDEMPOTENCY_KEY_REUSED", message="Idempotency key was reused.")
    if isinstance(error, ConstructionSettingsOperationInProgressError):
        return ApiHttpError(status_code=409, code="idempotency_in_progress", message=f"Mapping {action} is processing.")
    return ApiHttpError(status_code=500, code="internal_error", message=f"Commercial mapping {action} failed.")


@router.patch(
    "/{mapping_id}", response_model=CommercialMappingUpdatedEnvelope, dependencies=[Depends(edit_permission)],
    responses={
        403: {"description": "MODULE_DISABLED, permission_required or forbidden"},
        404: {"description": "Mapping or target is unavailable"},
        409: {"description": "Row version, mapping period or idempotency conflict"},
        503: {"description": "Commercial mapping write runtime unavailable"},
    },
)
async def update_base_commercial_mapping(
    mapping_id: UUID, body: CommercialMappingPatchRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_mapping_key), workflow=Depends(get_mapping_workflow),
):
    try:
        result = await workflow.update_base(
            actor=actor, mapping_id=mapping_id, expected_row_version=body.expected_row_version,
            fields=body.model_dump(exclude_unset=True, exclude={"expected_row_version"}),
            idempotency_key=key, trace_id=request.state.request_id,
        )
        projection = result.mapping.model_dump(include=set(CommercialMappingUpdatedData.model_fields))
        data = CommercialMappingUpdatedData.model_validate(projection | {"changed": result.changed})
    except Exception as error:
        raise mapping_write_error(error, action="update") from None

    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(data=data, request_id=request.state.request_id)

# CON_039H_BASE_MAPPING_PATCH_HTTP_V1


def mapping_read_projection(item):
    return CommercialMappingReadData.model_validate(
        item.model_dump(include=set(CommercialMappingReadData.model_fields)),
    )


@router.get("", response_model=CommercialMappingListEnvelope, dependencies=[Depends(edit_permission)])
async def list_base_commercial_mappings(
    request: Request, response: Response,
    work_type_source: Literal["MASTER", "ORGANIZATION"] | None = None,
    work_type_version_id: UUID | None = None,
    after_id: UUID | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    actor=Depends(get_current_actor), service=Depends(get_mapping_read_service),
):
    try:
        selectors = request.query_params
        if set(selectors) - {"work_type_source", "work_type_version_id", "after_id", "limit"} or any(
            len(selectors.getlist(key)) != 1 for key in selectors
        ):
            raise CommercialMappingValidationError("Invalid commercial mapping list selectors.")
        page = await service.list_base(
            actor=actor, work_type_source=work_type_source, work_type_version_id=work_type_version_id,
            after_id=after_id, limit=limit,
        )
        data = [mapping_read_projection(item) for item in page.items]
    except Exception as error:
        raise mapping_write_error(error, action="read") from None
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(
        data=data, request_id=request.state.request_id,
        meta={"pagination": {"next_after_id": None if page.next_after_id is None else str(page.next_after_id)}},
    )


@router.get("/{mapping_id}", response_model=CommercialMappingReadEnvelope, dependencies=[Depends(edit_permission)])
async def read_base_commercial_mapping(
    mapping_id: UUID, request: Request, response: Response,
    actor=Depends(get_current_actor), service=Depends(get_mapping_read_service),
):
    try:
        if request.query_params:
            raise CommercialMappingValidationError("Commercial mapping detail accepts only an ID.")
        data = mapping_read_projection(await service.get_base(actor=actor, mapping_id=mapping_id))
    except Exception as error:
        raise mapping_write_error(error, action="read") from None
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(data=data, request_id=request.state.request_id)

# CON_039H_BASE_MAPPING_ADMIN_READ_V1
