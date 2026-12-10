"""CON-039E catalog search scoped to a project."""
import base64
from hashlib import sha256
from struct import Struct
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StrictStr

from api.auth import get_current_actor, require_module, require_suite
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_scoped_session, require_construction_permission,
)
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_projects import ConstructionProjectNotFoundError
from services.construction.construction_work_type_search import (
    WorkTypeContextNotFound, WorkTypeSearchCursor, WorkTypeSearchMatch, WorkTypeSearchPage, WorkTypeSearchValidationError,
    build_construction_work_type_search_service,
)


CURSOR_PREFIX = b"WS\x02"
CURSOR_SIZE = 82
CURSOR_ORDER = Struct(">Bq")
SOURCES = {b"M": "MASTER", b"O": "ORGANIZATION"}
SOURCE_BYTES = {source: marker for marker, source in SOURCES.items()}


class Pagination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: StrictStr | None


class SearchMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pagination: Pagination


class WorkTypeSearchEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[WorkTypeSearchMatch]
    meta: SearchMeta
    request_id: StrictStr


class WorkTypeSuggestionsEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[WorkTypeSearchMatch]
    meta: dict
    request_id: StrictStr


def cursor_context(actor, project_id, query):
    return sha256(
        actor.tenant_id.bytes + actor.user_id.bytes + project_id.bytes
        + actor.language_code.encode("utf-8") + bytes(1) + query.strip().encode("utf-8"),
    ).digest()


def encode_position(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(token, *, actor, project_id, query):
    if token is None:
        return None
    try:
        raw = base64.b64decode(token + "==", altchars=b"-_", validate=True)
        if (
            len(raw) != 52 + CURSOR_ORDER.size or not raw.startswith(CURSOR_PREFIX)
            or encode_position(raw) != token
            or raw[-32:] != cursor_context(actor, project_id, query)
        ):
            raise ValueError()
        return WorkTypeSearchCursor(
            actor.tenant_id, actor.user_id, project_id, query.strip(), actor.language_code,
            SOURCES[raw[3:4]], UUID(bytes=raw[4:20]), *CURSOR_ORDER.unpack(raw[20:-32]),
        )
    except (ValueError, KeyError):
        raise WorkTypeSearchValidationError("Work-type search cursor is invalid.") from None


def encode_cursor(cursor, *, actor, project_id, query, items, limit):
    if cursor is None:
        return None
    if (
        not isinstance(cursor, WorkTypeSearchCursor) or len(items) != limit
        or (cursor.tenant_id, cursor.user_id, cursor.project_id, cursor.query, cursor.language_code)
        != (actor.tenant_id, actor.user_id, project_id, query.strip(), actor.language_code)
    ):
        raise ValueError("Work-type search continuation differs.")
    last = items[-1]
    if (cursor.work_type_source, cursor.work_type_id) != (last.work_type_source, last.work_type_id):
        raise ValueError("Work-type search continuation position differs.")
    return encode_position(
        CURSOR_PREFIX + SOURCE_BYTES[cursor.work_type_source] + cursor.work_type_id.bytes
        + CURSOR_ORDER.pack(cursor.preferred_rank, cursor.display_order)
        + cursor_context(actor, project_id, query),
    )


def get_work_type_search_service(session=Depends(get_construction_scoped_session)):
    return build_construction_work_type_search_service(session)


router = ConstructionAPIRouter(
    prefix="/construction/projects",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_suite("construction", error_code="MODULE_DISABLED")),
        Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
    ],
)
search_permission = require_construction_permission("construction.measurements.edit")


@router.get(
    "/{project_id}/work-types/search", response_model=WorkTypeSearchEnvelope,
    dependencies=[Depends(search_permission)],
    description="Search the published work-type catalogs for the project survey.",
    responses={
        401: {"description": "authentication_required or invalid_token"},
        403: {"description": "MODULE_DISABLED, permission_required or forbidden"},
        404: {"description": "not_found"},
        422: {"description": "validation_error"},
        500: {"description": "internal_error"},
    },
)
async def search_project_work_types(
    project_id: UUID, request: Request, response: Response,
    q: str = Query(min_length=1, max_length=120),
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=CURSOR_SIZE, max_length=CURSOR_SIZE),
    actor=Depends(get_current_actor), service=Depends(get_work_type_search_service),
):
    try:
        if set(request.query_params) - {"q", "limit", "cursor"} or any(
            len(request.query_params.getlist(name)) != 1 for name in request.query_params
        ):
            raise WorkTypeSearchValidationError("Invalid work-type search selectors.")
        after = decode_cursor(cursor, actor=actor, project_id=project_id, query=q)
        page = await service.search(actor=actor, project_id=project_id, query=q, limit=limit, after=after)
        if not isinstance(page, WorkTypeSearchPage) or len(page.items) > limit:
            raise ValueError("Work-type search page differs.")
        next_cursor = encode_cursor(
            page.next_cursor, actor=actor, project_id=project_id, query=q, items=page.items, limit=limit,
        )
    except (ConstructionPermissionDeniedError, ConstructionScopeDeniedError):
        raise ApiHttpError(status_code=403, code="forbidden", message="Work-type search is unavailable.") from None
    except ConstructionProjectNotFoundError:
        raise ApiHttpError(status_code=404, code="not_found", message="Project is unavailable.") from None
    except WorkTypeSearchValidationError:
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid work-type search query.") from None
    except Exception:
        raise ApiHttpError(status_code=500, code="internal_error", message="Work-type search failed.") from None

    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(
        data=list(page.items), meta={"pagination": {"next_cursor": next_cursor}},
        request_id=request.state.request_id,
    )


@router.get(
    "/{project_id}/work-types/suggestions", response_model=WorkTypeSuggestionsEnvelope,
    dependencies=[Depends(search_permission)],
    description="List work types for an exact published section and a project area or element.",
)
async def suggest_project_work_types(
    project_id: UUID, request: Request, response: Response, area_id: UUID,
    template_version_id: UUID, section_id: UUID, element_id: UUID | None = None,
    limit: int = Query(default=10, ge=1, le=20),
    actor=Depends(get_current_actor), service=Depends(get_work_type_search_service),
):
    try:
        selectors = {"area_id", "element_id", "template_version_id", "section_id", "limit"}
        if set(request.query_params) - selectors or any(
            len(request.query_params.getlist(name)) != 1 for name in request.query_params
        ):
            raise WorkTypeSearchValidationError("Invalid work-type suggestion selectors.")
        items = await service.suggestions(
            actor=actor, project_id=project_id, area_id=area_id, element_id=element_id,
            template_version_id=template_version_id, section_id=section_id, limit=limit,
        )
    except (ConstructionPermissionDeniedError, ConstructionScopeDeniedError):
        raise ApiHttpError(status_code=403, code="forbidden", message="Work-type suggestions are unavailable.") from None
    except (ConstructionProjectNotFoundError, WorkTypeContextNotFound):
        raise ApiHttpError(status_code=404, code="not_found", message="Survey context is unavailable.") from None
    except WorkTypeSearchValidationError:
        raise ApiHttpError(status_code=422, code="validation_error", message="Invalid survey context.") from None
    except Exception:
        raise ApiHttpError(status_code=500, code="internal_error", message="Work-type suggestions failed.") from None

    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return success_envelope(data=list(items), request_id=request.state.request_id)

# CON_039_T57_PROJECT_SUGGESTIONS_HTTP_V1
