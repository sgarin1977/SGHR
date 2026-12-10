"""CON-021 master work-type catalog over the shared Construction settings API."""
import base64
import re
from typing import Literal
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_serializer

from api.auth import get_current_actor, require_module, require_suite
from api.construction_settings_contract import SettingsVersion
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_master_work_type_labels import ukrainian_master_work_type_labels
from services.construction.construction_master_work_types import (
    ConstructionMasterWorkTypeNotFoundError,
    ConstructionMasterWorkTypeValidationError,
    MasterWorkTypeContract,
    MasterWorkTypeCursor,
    MasterWorkTypePage,
    MasterWorkTypeParameterState,
    MasterWorkTypePreference,
    MasterWorkTypePreferenceUpdate,
    MasterWorkTypeVersionState,
    build_construction_master_work_type_service,
)
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
)

CURSOR_MAGIC = b"MW\x01"
CURSOR_LENGTH = 68


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MasterWorkTypeSummary(Closed):
    work_type_id: UUID
    version_id: UUID
    code: str
    name: str
    category_code: str
    survey_phase_code: str
    source_language: str
    version: int
    settings: MasterWorkTypePreference


class CatalogPagination(Closed):
    next_cursor: str | None = Field(
        min_length=CURSOR_LENGTH, max_length=CURSOR_LENGTH, pattern=r"^[A-Za-z0-9_-]+$",
    )


class CatalogMeta(Closed):
    pagination: CatalogPagination
    ukrainian_names: dict[UUID, StrictStr] | None = None
    localized_names: dict[UUID, StrictStr] | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.ukrainian_names is None:
            data.pop("ukrainian_names", None)
        if self.localized_names is None:
            data.pop("localized_names", None)
        return data


class MasterWorkTypeListEnvelope(Closed):
    data: list[MasterWorkTypeSummary]
    meta: CatalogMeta
    request_id: str


class MasterWorkTypeSettingsPatch(Closed):
    expected_row_version: SettingsVersion | None
    enabled: StrictBool = True
    display_order: StrictInt | None = Field(default=None, ge=-(2**31), le=2**31 - 1)
    preferred: StrictBool | None = None
    label_override: StrictStr | None = None


class MasterWorkTypeSettingsWriteData(Closed):
    work_type_id: UUID
    settings: MasterWorkTypePreference
    changed: bool


class MasterWorkTypeSettingsWriteEnvelope(Closed):
    data: MasterWorkTypeSettingsWriteData
    meta: dict
    request_id: str


class MasterWorkTypeVersionData(Closed):
    version: MasterWorkTypeVersionState
    parameters: list[MasterWorkTypeParameterState]


class MasterWorkTypeUkrainianFields(Closed):
    name: StrictStr
    parameters: dict[str, StrictStr]


class MasterWorkTypeVersionEnvelope(Closed):
    data: MasterWorkTypeVersionData
    meta: dict
    request_id: str


def encode_cursor(cursor, *, actor):
    if cursor is None:
        return None
    if (
        not isinstance(cursor, MasterWorkTypeCursor)
        or (cursor.tenant_id, cursor.user_id) != (actor.tenant_id, actor.user_id)
        or not all(isinstance(value, UUID) for value in (
            cursor.tenant_id, cursor.user_id, cursor.after_work_type_id,
        ))
    ):
        raise ValueError("Master catalog continuation differs.")
    return base64.urlsafe_b64encode(
        CURSOR_MAGIC + cursor.tenant_id.bytes + cursor.user_id.bytes + cursor.after_work_type_id.bytes,
    ).decode("ascii")


def decode_cursor(value, *, actor):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{68}", value) is None:
            raise ValueError()
        raw = base64.b64decode(value, altchars=b"-_", validate=True)
        if not raw.startswith(CURSOR_MAGIC) or base64.urlsafe_b64encode(raw).decode("ascii") != value:
            raise ValueError()
        cursor = MasterWorkTypeCursor(
            UUID(bytes=raw[3:19]), UUID(bytes=raw[19:35]), UUID(bytes=raw[35:51]),
        )
        if (cursor.tenant_id, cursor.user_id) != (actor.tenant_id, actor.user_id):
            raise ValueError()
        return cursor
    except ValueError:
        raise ConstructionMasterWorkTypeValidationError("Invalid master catalog cursor.") from None


def operation_error(error, *, writing=False):
    if isinstance(error, ConstructionRowVersionConflictError):
        return ApiHttpError(status_code=409, code=error.code, message=str(error))
    if isinstance(error, (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        return ApiHttpError(status_code=403, code="forbidden", message="Work-type catalog access is unavailable.")
    if isinstance(error, ConstructionMasterWorkTypeNotFoundError):
        return ApiHttpError(status_code=404, code="not_found", message="Published work-type version is unavailable.")
    if isinstance(error, ConstructionMasterWorkTypeValidationError):
        return ApiHttpError(status_code=422, code="validation_error", message="Work-type catalog request is invalid.")
    failure = "Work-type settings update failed." if writing else "Work-type catalog read failed."
    return ApiHttpError(status_code=500, code="internal_error", message=failure)


def no_store(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def get_master_work_type_service(session=Depends(get_construction_scoped_session)):
    return build_construction_master_work_type_service(session=session)


router = ConstructionAPIRouter(
    prefix="/construction/settings/master-work-types",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_suite("construction", error_code="MODULE_DISABLED")),
        Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
    ],
    responses={
        401: {"description": "authentication_required or invalid_token"},
        403: {"description": "MODULE_DISABLED, permission_required or forbidden"},
        404: {"description": "not_found: published version unavailable"},
        422: {"description": "validation_error: invalid selector or cursor"},
        500: {"description": "internal_error: sanitized read failure"},
    },
)
manage_settings = require_construction_permission("construction.settings.manage")


@router.get(
    "", response_model=MasterWorkTypeListEnvelope, dependencies=[Depends(manage_settings)],
    description="Latest published master work types with settings for the current organization.",
)
async def list_master_work_types(
    request: Request, response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=CURSOR_LENGTH),
    include_translations: Literal["true", "false"] = Query(default="false"),
    actor=Depends(get_current_actor), service=Depends(get_master_work_type_service),
):
    try:
        if set(request.query_params) - {"limit", "cursor", "include_translations"} or any(
            len(request.query_params.getlist(name)) != 1 for name in request.query_params
        ):
            raise ConstructionMasterWorkTypeValidationError("Invalid master catalog query.")
        after = decode_cursor(cursor, actor=actor)
        result = await service.list_latest(
            actor=actor, limit=limit, after=after, include_translations=include_translations == "true",
        )
        if not isinstance(result, MasterWorkTypePage) or len(result.items) > limit:
            raise ValueError("Invalid master catalog page.")
        if set(result.preferences) != {item.work_type_id for item in result.items}:
            raise ValueError("Catalog settings differ from the requested page.")
        data = [
            MasterWorkTypeSummary(
                work_type_id=item.work_type_id, version_id=item.version_id, code=item.code,
                name=item.name, category_code=item.category_code, survey_phase_code=item.survey_phase_code,
                source_language=item.source_language, version=item.version,
                settings=result.preferences[item.work_type_id],
            )
            for item in result.items
        ]
        continuation = encode_cursor(result.next_cursor, actor=actor)
        if continuation is not None and (
            len(data) != limit or result.next_cursor.after_work_type_id != data[-1].work_type_id
        ):
            raise ValueError("Invalid master catalog continuation.")
        meta = {"pagination": {"next_cursor": continuation}}
        if include_translations == "true" and actor.language_code == "uk":
            names = {}
            for item in data:
                labels = ukrainian_master_work_type_labels(item)
                if labels is not None:
                    names[str(item.version_id)] = labels["name"]
            names.update({str(version_id): name for version_id, name in result.localized_names.items()})
            meta["ukrainian_names"] = names
        elif result.localized_names:
            meta["localized_names"] = result.localized_names
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(
        data=data, meta=meta,
        request_id=request.state.request_id,
    )


@router.get(
    "/{work_type_id}/versions/{version_id}",
    response_model=MasterWorkTypeVersionEnvelope, dependencies=[Depends(manage_settings)],
    description="Exact published work-type version and its factual parameter contract.",
)
async def read_master_work_type_version(
    work_type_id: UUID, version_id: UUID, request: Request, response: Response,
    include_translations: Literal["true", "false"] = Query(default="false"),
    actor=Depends(get_current_actor), service=Depends(get_master_work_type_service),
):
    try:
        if set(request.query_params) - {"include_translations"} or len(
            request.query_params.getlist("include_translations")
        ) > 1:
            raise ConstructionMasterWorkTypeValidationError("Version translation selector is invalid.")
        result = await service.get_version(
            actor=actor, work_type_id=work_type_id, version_id=version_id,
            include_translations=include_translations == "true",
        )
        if (
            not isinstance(result, MasterWorkTypeContract)
            or (result.version.work_type_id, result.version.version_id) != (work_type_id, version_id)
        ):
            raise ValueError("Requested master work-type version differs.")
        data = MasterWorkTypeVersionData(version=result.version, parameters=list(result.parameters))
        meta = {}
        if include_translations == "true" and actor.language_code == "uk":
            labels = ukrainian_master_work_type_labels(data.version, data.parameters)
            if labels is not None:
                meta["ukrainian"] = MasterWorkTypeUkrainianFields(**labels).model_dump()
            if result.localized_name is not None or result.localized_parameters:
                fallback = meta.get("ukrainian", {"name": data.version.name, "parameters": {}})
                meta["ukrainian"] = {
                    "name": result.localized_name or fallback["name"],
                    "parameters": fallback["parameters"] | result.localized_parameters,
                }
        elif result.localized_name is not None or result.localized_parameters:
            meta["localized"] = {
                "language": actor.language_code,
                "name": result.localized_name,
                "parameters": result.localized_parameters,
            }
    except Exception as error:
        raise operation_error(error) from None
    no_store(response)
    return success_envelope(data=data, meta=meta, request_id=request.state.request_id)


@router.patch(
    "/{work_type_id}/settings",
    response_model=MasterWorkTypeSettingsWriteEnvelope,
    dependencies=[Depends(manage_settings)],
    responses={409: {"description": "ROW_VERSION_CONFLICT"}},
    description=(
        "Update settings for this master work type in the current organization. "
        "Send expected_row_version as null for the first change."
    ),
)
async def update_master_work_type_settings(
    work_type_id: UUID, body: MasterWorkTypeSettingsPatch, request: Request, response: Response,
    actor=Depends(get_current_actor), service=Depends(get_master_work_type_service),
):
    try:
        if request.query_params:
            raise ConstructionMasterWorkTypeValidationError("Work-type setting updates accept no query selectors.")
        result = await service.update_preference(
            actor=actor, work_type_id=work_type_id, expected_row_version=body.expected_row_version,
            fields=body.model_dump(exclude_unset=True, exclude={"expected_row_version"}),
            trace_id=request.state.request_id,
        )
        if not isinstance(result, MasterWorkTypePreferenceUpdate):
            raise ValueError("Invalid work-type settings update result.")
        data = MasterWorkTypeSettingsWriteData(
            work_type_id=work_type_id, settings=result.preference, changed=result.changed,
        )
    except Exception as error:
        raise operation_error(error, writing=True) from None
    no_store(response)
    return success_envelope(data=data, request_id=request.state.request_id)
