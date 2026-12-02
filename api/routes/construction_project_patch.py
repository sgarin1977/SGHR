"""Sparse project editing and explicit versioned price book selection."""
from services.construction.construction_api_services import (
    build_project_patch_service,
)
# api_service_boundary_v1
from uuid import UUID

from fastapi import Depends, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from api.auth import get_current_actor, require_module, require_suite
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.construction import (
    ConstructionAPIRouter, get_construction_access_context,
    get_construction_scoped_session, require_construction_permission,
)
from api.routes.construction_project_read import ProjectReadResponse, public_project
from services.construction.construction_foundation import ConstructionProjectTerminalError, ConstructionRowVersionConflictError
from services.construction.construction_price_books import PriceBookNotFoundError, PriceBookValidationError
from services.construction.construction_project_price_book import build_project_price_book_service
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)
from services.construction.construction_projects import (
    ConstructionProjectService, ConstructionProjectNotFoundError,
    ConstructionProjectValidationError,
)


class ProjectPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: StrictInt = Field(ge=1, le=2**31-1)
    name: StrictStr = Field(default_factory=str)
    address_raw: StrictStr = Field(default_factory=str)
    comment: StrictStr | None = None

    @field_validator("name", "address_raw")
    @classmethod
    def nonblank_text(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Project name and address must be non-empty.")
        return value

    def patch_fields(self):
        return self.model_dump(
            include=self.model_fields_set - {"expected_row_version"},
        )


class ProjectPriceBookPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: StrictInt = Field(ge=1, le=2**31-1)
    price_book_id: UUID


class ProjectPriceBookPatchData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    price_book_id: UUID
    row_version: StrictInt = Field(ge=1, le=2**31-1)
    updated_at: AwareDatetime


class ProjectPriceBookPatchEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: ProjectPriceBookPatchData
    meta: dict
    request_id: str


class ProjectPatchEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: ProjectReadResponse
    meta: dict
    request_id: str



def get_project_patch_service(session=Depends(get_construction_scoped_session)):
    return build_project_patch_service(session)


router = ConstructionAPIRouter(
    prefix="/construction/projects",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_suite("construction", error_code="MODULE_DISABLED")),
        Depends(require_module("construction.core", error_code="MODULE_DISABLED")),
    ],
)


@router.patch(
    "/{id}", response_model=ProjectPatchEnvelope | ProjectPriceBookPatchEnvelope,
    dependencies=[
        Depends(require_construction_permission("construction.projects.edit")),
    ],
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Module, permission or exact project scope denied"},
        404: {"description": "Live project unavailable"},
        409: {"description": "ROW_VERSION_CONFLICT or terminal project"},
        422: {"description": "Invalid fields or expected version"},
        500: {"description": "Project update failed"},
    },
)
async def patch_project(
    id: UUID, request: Request, body: ProjectPatchRequest | ProjectPriceBookPatchRequest,
    actor=Depends(get_current_actor),
    access_context=Depends(get_construction_access_context),
    service=Depends(get_project_patch_service),
):
    try:
        if isinstance(body, ProjectPriceBookPatchRequest):
            require_construction_access(
                actor=actor, access_context=access_context,
                permission_code="construction.projects.edit", project_id=id,
            )
            selection = build_project_price_book_service(session=service.session)
            result = await selection.select_price_book(
                actor=actor, project_id=id, price_book_id=body.price_book_id,
                expected_row_version=body.expected_row_version, trace_id=request.state.request_id,
                manage_transaction=False,
            )
            project = result.project
            if (
                (project.id, project.tenant_id, project.price_book_id) != (id, actor.tenant_id, body.price_book_id)
                or type(result.changed) is not bool
                or project.row_version != body.expected_row_version + int(result.changed)
            ):
                raise ValueError("Project price book patch receipt differs.")
            receipt = ProjectPriceBookPatchData(
                id=project.id, price_book_id=project.price_book_id,
                row_version=project.row_version, updated_at=project.updated_at,
            )
            data = receipt.model_dump(mode="json")
            await service.session.commit()
            return success_envelope(data=data, request_id=request.state.request_id)

        fields = body.patch_fields()
        result = await service.patch_project(
            actor=actor, access_context=access_context, project_id=id,
            expected_row_version=body.expected_row_version,
            fields=fields, trace_id=request.state.request_id,
        )
        data = public_project(result, tenant_id=actor.tenant_id, project_id=id)
        if (
            data["row_version"] not in (
                body.expected_row_version, body.expected_row_version + 1,
            )
            or any(data[name] != value for name, value in fields.items())
        ):
            raise ValueError("Project patch receipt differs.")
    except (ConstructionPermissionDeniedError, ConstructionScopeDeniedError):
        raise ApiHttpError(
            status_code=403, code="forbidden",
            message="Project editing is unavailable.",
        ) from None
    except (ConstructionProjectNotFoundError, PriceBookNotFoundError):
        raise ApiHttpError(
            status_code=404, code="not_found",
            message="Project or price book is unavailable." if isinstance(body, ProjectPriceBookPatchRequest) else "Project is unavailable.",
        ) from None
    except ConstructionRowVersionConflictError:
        raise ApiHttpError(
            status_code=409, code="ROW_VERSION_CONFLICT",
            message="Project version has changed. Reload the project.",
        ) from None
    except ConstructionProjectTerminalError:
        raise ApiHttpError(
            status_code=409, code="conflict", message="A terminal project cannot be changed.",
        ) from None
    except (ConstructionProjectValidationError, PriceBookValidationError):
        raise ApiHttpError(
            status_code=422, code="validation_error",
            message="Project update fields are invalid.",
        ) from None
    except Exception:
        raise ApiHttpError(
            status_code=500, code="internal_error",
            message="Project update failed.",
        ) from None
    return success_envelope(data=data, request_id=request.state.request_id)
