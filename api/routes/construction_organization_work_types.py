"""HTTP creation and exact draft reads for organization work types."""
import base64
from dataclasses import asdict
import re
from typing import Annotated, Generic, Literal, TypeVar
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, StrictStr

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from api.settings import ApiConfigurationError, ApiIdempotencySettings
from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import ConstructionOnboardingValidationError
from services.construction.construction_organization_work_type_workflow import (
    build_construction_organization_work_type_workflow,
)
from services.construction.construction_organization_work_types import (
    OrganizationWorkTypeCatalogItem, OrganizationWorkTypeCatalogPage,
    OrganizationWorkTypeClassification,
    OrganizationWorkTypeCodeConflict, OrganizationWorkTypeDraftInput, OrganizationWorkTypeDraftNotFound,
    OrganizationWorkTypeDraftParameterState, OrganizationWorkTypeDraftVersionState,
    OrganizationWorkTypeIdentityState, OrganizationWorkTypeParameterCodeConflict,
    OrganizationWorkTypeParameterInput, OrganizationWorkTypePublishedVersionNotFound,
    OrganizationWorkTypePublishedVersionState, OrganizationWorkTypeSourceUnavailable,
    build_construction_organization_work_type_service,
)
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
)
from services.construction.construction_settings_keyed_workflow import ConstructionSettingsOperationInProgressError


class OrganizationWorkTypeCreateRequest(OrganizationWorkTypeDraftInput):
    source_master_work_type_id: Annotated[UUID, Field(strict=False)] | None = None


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrganizationWorkTypeCreatedData(Closed):
    work_type_id: UUID
    version_id: UUID
    version: Literal[1]
    work_type_row_version: Literal[1]
    version_row_version: Literal[1]
    status: Literal["DRAFT"] = "DRAFT"


class OrganizationWorkTypeDraftData(Closed):
    work_type: OrganizationWorkTypeIdentityState
    version: OrganizationWorkTypeDraftVersionState
    parameters: tuple[OrganizationWorkTypeDraftParameterState, ...]


class OrganizationWorkTypeDefinitionPatchRequest(Closed):
    expected_row_version: SettingsVersion
    category_code: StrictStr = Field(default_factory=str)
    survey_phase_code: StrictStr = Field(default_factory=str)
    name: StrictStr = Field(default_factory=str)
    source_language: StrictStr = Field(
        default_factory=str, max_length=10, pattern=r"^[a-z]{2,3}([-_][A-Za-z0-9]{2,6})?$",
    )
    applicable_area_types: list[StrictStr] = Field(default_factory=list)
    applicable_element_types: list[StrictStr] = Field(default_factory=list)
    appearance_rule: JsonValue = None
    structural_risk: Literal["NONE", "POTENTIAL", "STRUCTURAL"] = Field(default_factory=lambda: "NONE")
    requires_engineer_rule: JsonValue = None
    requires_design_rule: JsonValue = None
    photo_policy: Literal["NONE", "OPTIONAL", "REQUIRED"] = Field(default_factory=lambda: "NONE")


class OrganizationWorkTypeDefinitionEditData(Closed):
    work_type_id: UUID
    version: OrganizationWorkTypeDraftVersionState
    changed: bool


class OrganizationWorkTypeParameterWriteRequest(Closed):
    expected_row_version: SettingsVersion
    definition: OrganizationWorkTypeParameterInput


class OrganizationWorkTypeParameterWriteData(Closed):
    work_type_id: UUID
    version_id: UUID
    row_version: SettingsVersion
    parameter: OrganizationWorkTypeDraftParameterState
    created: bool
    changed: bool


class OrganizationWorkTypePublicationRequest(Closed):
    expected_row_version: SettingsVersion


class OrganizationWorkTypePublicationData(Closed):
    work_type_id: UUID
    version_id: UUID
    version: int = Field(strict=True, ge=1, le=2**31 - 1)
    row_version: SettingsVersion
    published_at: AwareDatetime
    status: Literal["PUBLISHED"] = "PUBLISHED"


class OrganizationWorkTypePublishedData(Closed):
    work_type: OrganizationWorkTypeIdentityState
    version: OrganizationWorkTypePublishedVersionState
    parameters: tuple[OrganizationWorkTypeDraftParameterState, ...]


class OrganizationWorkTypeRevisionRequest(Closed):
    base_version_id: UUID
    expected_work_type_row_version: SettingsVersion


class OrganizationWorkTypeRevisionData(Closed):
    work_type_id: UUID
    base_version_id: UUID
    version_id: UUID
    version: int = Field(strict=True, ge=2, le=2**31 - 1)
    work_type_row_version: SettingsVersion
    version_row_version: Literal[1]
    status: Literal["DRAFT"] = "DRAFT"


CATALOG_CURSOR_PREFIX = b"OW\x01"
CATALOG_CURSOR_LENGTH = 68


class OrganizationWorkTypeCatalogPagination(Closed):
    next_cursor: str | None = Field(
        min_length=CATALOG_CURSOR_LENGTH, max_length=CATALOG_CURSOR_LENGTH, pattern=r"^[A-Za-z0-9_-]+$",
    )


class OrganizationWorkTypeCatalogMeta(Closed):
    pagination: OrganizationWorkTypeCatalogPagination
    classifications: dict[UUID, OrganizationWorkTypeClassification] | None = None
    localized_names: dict[UUID, StrictStr] | None = None


class OrganizationWorkTypeCatalogEnvelope(Closed):
    data: list[OrganizationWorkTypeCatalogItem]
    meta: OrganizationWorkTypeCatalogMeta
    request_id: str


def encode_catalog_cursor(position, *, actor):
    if position is None:
        return None
    raw = CATALOG_CURSOR_PREFIX + actor.tenant_id.bytes + actor.user_id.bytes + position.bytes
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_catalog_cursor(token, *, actor):
    if token is None:
        return None
    try:
        if re.fullmatch(r"[A-Za-z0-9_-]{68}", token) is None:
            raise ValueError()
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        position = UUID(bytes=raw[-16:])
        if encode_catalog_cursor(position, actor=actor) != token:
            raise ValueError()
        return position
    except (TypeError, ValueError):
        raise ConstructionOnboardingValidationError("Organization work-type catalog cursor is invalid.") from None


Data = TypeVar("Data")


class OrganizationWorkTypeEnvelope(Closed, Generic[Data]):
    data: Data
    meta: dict
    request_id: str


def operation_error(error):
    if isinstance(error, ApiIdempotencyKeyReusedError):
        return ApiHttpError(
            status_code=409, code="IDEMPOTENCY_KEY_REUSED",
            message="Idempotency key was reused with a different request.",
        )
    if isinstance(error, ConstructionSettingsOperationInProgressError):
        return ApiHttpError(
            status_code=409, code="idempotency_in_progress", message="Work-type creation is still processing.",
        )
    if isinstance(error, ConstructionRowVersionConflictError):
        return ApiHttpError(status_code=409, code=error.code, message=str(error))
    if isinstance(error, OrganizationWorkTypeParameterCodeConflict):
        return ApiHttpError(
            status_code=409, code="WORK_TYPE_PARAMETER_CODE_CONFLICT",
            message="A parameter with this code already exists in the draft.",
        )
    if isinstance(error, OrganizationWorkTypeCodeConflict):
        return ApiHttpError(
            status_code=409, code="WORK_TYPE_CODE_CONFLICT", message="A work type with this code already exists.",
        )
    if isinstance(error, (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Organization work-type access is unavailable.")
    if isinstance(error, (
        OrganizationWorkTypeDraftNotFound, OrganizationWorkTypeSourceUnavailable,
        OrganizationWorkTypePublishedVersionNotFound,
    )):
        return ApiHttpError(status_code=404, code="not_found", message="Requested work type or draft is unavailable.")
    if isinstance(error, ConstructionOnboardingValidationError):
        return ApiHttpError(status_code=422, code="validation_error", message="Organization work-type request is invalid.")
    return ApiHttpError(status_code=500, code="internal_error", message="Organization work-type operation failed.")


def no_query(request):
    if request.query_params:
        raise ConstructionOnboardingValidationError("Organization work-type requests accept no query selectors.")


def no_store(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def require_draft_key(
    request: Request,
    value: Annotated[str, Header(
        alias="Idempotency-Key", min_length=1, max_length=255,
        description="Required. Replays the original successful write result.",
    )],
):
    if request.query_params or len(request.headers.getlist("Idempotency-Key")) != 1 or not value.strip():
        raise operation_error(ConstructionOnboardingValidationError())
    return value


def get_draft_workflow(
    _key=Depends(require_draft_key),
    session=Depends(get_construction_scoped_session),
):
    try:
        settings = ApiIdempotencySettings.from_env()
        return build_construction_organization_work_type_workflow(
            session=session, idempotency_encryption_key=settings.encryption_key,
        )
    except (ApiConfigurationError, ValueError, TypeError):
        raise ApiHttpError(
            status_code=503, code="service_unavailable", message="Work-type write runtime is unavailable.",
        ) from None


def get_draft_service(session=Depends(get_construction_scoped_session)):
    return build_construction_organization_work_type_service(session=session)


router = ConstructionAPIRouter(
    prefix="/construction/settings/organization-work-types",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_suite("construction", error_code="MODULE_DISABLED")),
        Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
    ],
    responses={
        401: {"description": "authentication_required or invalid_token"},
        403: {"description": "MODULE_DISABLED, permission_required or forbidden"},
        404: {"description": "not_found: work type, draft or published source unavailable"},
        422: {"description": "validation_error"},
        500: {"description": "internal_error: sanitized operation failure"},
    },
)
permission = require_construction_permission("construction.settings.manage")


@router.post(
    "", status_code=201, response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypeCreatedData],
    dependencies=[Depends(permission)],
    responses={
        409: {"description": "WORK_TYPE_CODE_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"},
        503: {"description": "service_unavailable: creation runtime unavailable"},
    },
    description="Create an organization work type with its first draft and replay the original creation result.",
)
async def create_work_type(
    body: OrganizationWorkTypeCreateRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_draft_key), workflow=Depends(get_draft_workflow),
):
    try:
        result = await workflow.create_draft(
            actor=actor, payload=body.model_dump(), idempotency_key=key, trace_id=request.state.request_id,
        )
        data = OrganizationWorkTypeCreatedData.model_validate(asdict(result))
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)


@router.get(
    "/{work_type_id}/drafts/{version_id}",
    response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypeDraftData],
    dependencies=[Depends(permission)],
    description="Read the exact draft and its factual parameter contract in the current organization.",
)
async def read_work_type_draft(
    work_type_id: UUID, version_id: UUID, request: Request, response: Response,
    actor=Depends(get_current_actor), service=Depends(get_draft_service),
):
    try:
        no_query(request)
        result = await service.read_draft(actor=actor, work_type_id=work_type_id, version_id=version_id)
        if (result.work_type.id, result.version.id) != (work_type_id, version_id):
            raise ValueError("Requested work-type draft differs.")
        data = OrganizationWorkTypeDraftData(
            work_type=result.work_type, version=result.version, parameters=result.parameters,
        )
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)


@router.patch(
    "/{work_type_id}/drafts/{version_id}",
    response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypeDefinitionEditData],
    dependencies=[Depends(permission)],
    responses={
        409: {"description": "ROW_VERSION_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"},
        503: {"description": "service_unavailable: edit runtime unavailable"},
    },
    description=(
        "Patch the definition of this draft. Omitted fields keep their values. "
        "Null clears an optional rule. Idempotency-Key replays the original edit result."
    ),
)
async def edit_work_type_draft(
    work_type_id: UUID, version_id: UUID, body: OrganizationWorkTypeDefinitionPatchRequest,
    request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_draft_key), workflow=Depends(get_draft_workflow),
):
    try:
        result = await workflow.edit_definition(
            actor=actor, work_type_id=work_type_id, version_id=version_id,
            expected_row_version=body.expected_row_version,
            fields=body.model_dump(exclude_unset=True, exclude={"expected_row_version"}),
            idempotency_key=key, trace_id=request.state.request_id,
        )
        if (result.work_type_id, result.version.id) != (work_type_id, version_id):
            raise ValueError("Edited work-type draft differs.")
        data = OrganizationWorkTypeDefinitionEditData(
            work_type_id=result.work_type_id, version=result.version, changed=result.changed,
        )
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)


async def save_parameter(
    *, work_type_id, version_id, parameter_id, body, request, response, actor, key, workflow,
):
    try:
        result = await workflow.save_parameter(
            actor=actor, work_type_id=work_type_id, version_id=version_id, parameter_id=parameter_id,
            expected_row_version=body.expected_row_version, definition=body.definition.model_dump(),
            idempotency_key=key, trace_id=request.state.request_id,
        )
        if (
            (result.work_type_id, result.version_id) != (work_type_id, version_id)
            or result.created != (parameter_id is None)
            or (parameter_id is not None and result.parameter.id != parameter_id)
        ):
            raise ValueError("Saved work-type parameter differs.")
        data = OrganizationWorkTypeParameterWriteData(
            work_type_id=result.work_type_id, version_id=result.version_id, row_version=result.row_version,
            parameter=result.parameter, created=result.created, changed=result.changed,
        )
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)


PARAMETER_WRITE_RESPONSES = {
    409: {"description": (
        "ROW_VERSION_CONFLICT, WORK_TYPE_PARAMETER_CODE_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"
    )},
    503: {"description": "service_unavailable: parameter write runtime unavailable"},
}


@router.post(
    "/{work_type_id}/drafts/{version_id}/parameters",
    status_code=201, response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypeParameterWriteData],
    dependencies=[Depends(permission)], responses=PARAMETER_WRITE_RESPONSES,
    description="Add a parameter to the exact draft and replay the original creation result.",
)
async def add_work_type_draft_parameter(
    work_type_id: UUID, version_id: UUID, body: OrganizationWorkTypeParameterWriteRequest,
    request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_draft_key), workflow=Depends(get_draft_workflow),
):
    return await save_parameter(
        work_type_id=work_type_id, version_id=version_id, parameter_id=None, body=body,
        request=request, response=response, actor=actor, key=key, workflow=workflow,
    )


@router.put(
    "/{work_type_id}/drafts/{version_id}/parameters/{parameter_id}",
    response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypeParameterWriteData],
    dependencies=[Depends(permission)], responses=PARAMETER_WRITE_RESPONSES,
    description="Replace the complete definition of an exact draft parameter and replay the edit result.",
)
async def edit_work_type_draft_parameter(
    work_type_id: UUID, version_id: UUID, parameter_id: UUID, body: OrganizationWorkTypeParameterWriteRequest,
    request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_draft_key), workflow=Depends(get_draft_workflow),
):
    return await save_parameter(
        work_type_id=work_type_id, version_id=version_id, parameter_id=parameter_id, body=body,
        request=request, response=response, actor=actor, key=key, workflow=workflow,
    )


@router.post(
    "/{work_type_id}/drafts/{version_id}/publish",
    response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypePublicationData],
    dependencies=[Depends(permission)],
    responses={
        409: {"description": "ROW_VERSION_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"},
        503: {"description": "service_unavailable: publication runtime unavailable"},
    },
    description="Publish the expected version of this draft and replay the original publication result.",
)
async def publish_work_type_draft(
    work_type_id: UUID, version_id: UUID, body: OrganizationWorkTypePublicationRequest,
    request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_draft_key), workflow=Depends(get_draft_workflow),
):
    try:
        result = await workflow.publish_draft(
            actor=actor, work_type_id=work_type_id, version_id=version_id,
            expected_row_version=body.expected_row_version, idempotency_key=key,
            trace_id=request.state.request_id,
        )
        if (result.work_type_id, result.version_id) != (work_type_id, version_id):
            raise ValueError("Published work-type version differs.")
        data = OrganizationWorkTypePublicationData.model_validate(asdict(result))
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)



@router.get(
    "/{work_type_id}/versions/{version_id}",
    response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypePublishedData],
    dependencies=[Depends(permission)],
    description="Read an exact published organization work-type version and its factual parameters.",
)
async def read_published_work_type_version(
    work_type_id: UUID, version_id: UUID, request: Request, response: Response,
    include_translations: Literal["true", "false"] = Query(default="false"),
    actor=Depends(get_current_actor), service=Depends(get_draft_service),
):
    try:
        if set(request.query_params) - {"include_translations"} or len(
            request.query_params.getlist("include_translations")
        ) > 1:
            raise ConstructionOnboardingValidationError("Invalid work-type version translation selector.")
        result = await service.read_published_version(
            actor=actor, work_type_id=work_type_id, version_id=version_id,
            include_translations=include_translations == "true",
        )
        if (result.work_type.id, result.version.id) != (work_type_id, version_id):
            raise ValueError("Requested published work-type version differs.")
        data = OrganizationWorkTypePublishedData(
            work_type=result.work_type, version=result.version, parameters=result.parameters,
        )
        meta = {}
        if result.localized_name is not None or result.localized_parameters:
            meta["localized"] = {
                "language": actor.language_code,
                "name": result.localized_name,
                "parameters": result.localized_parameters,
            }
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


@router.post(
    "/{work_type_id}/drafts", status_code=201,
    response_model=OrganizationWorkTypeEnvelope[OrganizationWorkTypeRevisionData],
    dependencies=[Depends(permission)],
    responses={
        409: {"description": "ROW_VERSION_CONFLICT, IDEMPOTENCY_KEY_REUSED or idempotency_in_progress"},
        503: {"description": "service_unavailable: revision creation runtime unavailable"},
    },
    description="Create a new draft from the exact published base version and replay the original creation result.",
)
async def create_work_type_revision(
    work_type_id: UUID, body: OrganizationWorkTypeRevisionRequest, request: Request, response: Response,
    actor=Depends(get_current_actor), key=Depends(require_draft_key), workflow=Depends(get_draft_workflow),
):
    try:
        result = await workflow.create_revision(
            actor=actor, work_type_id=work_type_id, base_version_id=body.base_version_id,
            expected_work_type_row_version=body.expected_work_type_row_version, idempotency_key=key,
            trace_id=request.state.request_id,
        )
        if (result.work_type_id, result.base_version_id) != (work_type_id, body.base_version_id):
            raise ValueError("Created work-type revision differs.")
        data = OrganizationWorkTypeRevisionData.model_validate(asdict(result))
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)



@router.get(
    "", response_model=OrganizationWorkTypeCatalogEnvelope, dependencies=[Depends(permission)],
    response_model_exclude_unset=True,
    description="List the current organization's work types and the highest visible version of each.",
)
async def list_organization_work_types(
    request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=CATALOG_CURSOR_LENGTH),
    published_only: Literal["true", "false"] = Query(default="false"),
    include_translations: Literal["true", "false"] = Query(default="false"),
    include_classification: Literal["true", "false"] = Query(default="false"),
    actor=Depends(get_current_actor), service=Depends(get_draft_service),
):
    try:
        if set(request.query_params) - {
            "limit", "cursor", "published_only", "include_translations", "include_classification",
        } or any(
            len(request.query_params.getlist(name)) != 1 for name in request.query_params
        ):
            raise ConstructionOnboardingValidationError("Invalid organization work-type catalog query.")
        position = decode_catalog_cursor(cursor, actor=actor)
        result = await service.list_work_types(
            actor=actor, limit=limit, after_work_type_id=position,
            **({"published_only": True} if published_only == "true" else {}),
            include_translations=include_translations == "true",
            **({"include_classification": True} if include_classification == "true" else {}),
        )
        if not isinstance(result, OrganizationWorkTypeCatalogPage) or len(result.items) > limit:
            raise ValueError("Organization work-type catalog page differs.")
        if result.next_position is not None and (
            len(result.items) != limit or result.next_position != result.items[-1].work_type.id
        ):
            raise ValueError("Organization work-type catalog continuation differs.")
        version_ids = {
            item.latest_version.version_id for item in result.items if item.latest_version is not None
        }
        if include_classification == "true" and set(result.classifications) != version_ids:
            raise ValueError("Organization work-type classification differs.")
        next_cursor = encode_catalog_cursor(result.next_position, actor=actor)
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(
        data=list(result.items), request_id=request.state.request_id,
        meta={"pagination": {"next_cursor": next_cursor},
              **({"localized_names": result.localized_names} if result.localized_names else {}),
              **({"classifications": result.classifications} if include_classification == "true" else {})},
    )

# CON_039_TELEGRAM_QUESTION_BINDING_V1
