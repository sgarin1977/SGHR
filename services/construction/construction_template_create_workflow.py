"""Idempotent creation of an organization's initial measurement template draft."""
import json
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr

from services.api_idempotency import build_api_idempotency_service
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError as Operation,
    ConstructionOnboardingValidationError as Validation,
)
from services.construction.construction_template_draft_content import (
    ConstructionTemplateDraftContentService, ConstructionTemplateDraftState,
    build_construction_template_draft_content_service,
)
from services.construction.construction_template_keyed_workflow import ConstructionTemplateKeyedWorkflow

OPERATION = "construction.measurement_template.create_template"


class InitialTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    code: StrictStr = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$", max_length=64)
    source_language: StrictStr = Field(pattern=r"^[a-z]{2,3}([-_][A-Za-z0-9]{2,6})?$", max_length=10)
    title: StrictStr = Field(min_length=1, max_length=120)
    description: StrictStr | None = Field(default=None, min_length=1, max_length=120)


class InitialTemplateCreated(InitialTemplateRequest):
    tenant_id: UUID
    template_id: UUID
    version_id: UUID
    status: Literal["DRAFT"]
    version: StrictInt = Field(ge=1, le=1)
    version_row_version: StrictInt = Field(ge=1, le=1)
    template_row_version: StrictInt = Field(ge=1, le=1)
    created_by: UUID
    created_at: AwareDatetime


def encode_result(state):
    if (
        not isinstance(state, ConstructionTemplateDraftState) or state.sections
        or state.source_starter_version_id is not None or state.active is not True
    ):
        raise Operation("Initial template receipt is invalid.")
    result = InitialTemplateCreated.model_validate(state, from_attributes=True)
    return {"schema_version": 1, "operation": OPERATION, "result": result.model_dump(mode="json")}


def decode_result(payload, *, actor, request):
    try:
        if (
            not isinstance(payload, dict) or set(payload) != {"schema_version", "operation", "result"}
            or type(payload["schema_version"]) is not int or payload["schema_version"] != 1
            or payload["operation"] != OPERATION or not isinstance(payload["result"], dict)
        ):
            raise ValueError()
        result = InitialTemplateCreated.model_validate_json(json.dumps(payload["result"], allow_nan=False))
        if (
            result.tenant_id != actor.tenant_id or result.created_by != actor.user_id
            or len({result.template_id, result.version_id, actor.tenant_id, actor.user_id}) != 4
            or result.model_dump(mode="json") != payload["result"]
            or result.model_dump(include=set(InitialTemplateRequest.model_fields)) != request
        ):
            raise ValueError()
        return result
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Operation("Initial template receipt is invalid.") from None


class ConstructionTemplateCreateWorkflow:
    def __init__(self, *, session, content_service, idempotency_service):
        if not isinstance(content_service, ConstructionTemplateDraftContentService) or content_service.session is not session:
            raise ValueError("Initial template workflow requires a shared-session content service.")
        self.content = content_service
        self.runner = ConstructionTemplateKeyedWorkflow(
            session=session, authorizer=content_service.authorizer, idempotency_service=idempotency_service,
            operation=OPERATION, response_status=201, encode_result=encode_result, decode_result=decode_result,
        )

    async def create_template(self, *, actor, body, idempotency_key, trace_id=None):
        if type(body) is not InitialTemplateRequest:
            raise Validation("Initial template request is invalid.")
        request = body.model_dump()

        async def perform():
            return await self.content.create_template(
                actor=actor, **request, trace_id=trace_id, manage_transaction=False,
            )

        return await self.runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


def build_construction_template_create_workflow(*, session, idempotency_encryption_key):
    return ConstructionTemplateCreateWorkflow(
        session=session,
        content_service=build_construction_template_draft_content_service(session=session),
        idempotency_service=build_api_idempotency_service(session, encryption_key=idempotency_encryption_key),
    )
