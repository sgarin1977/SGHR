"""Replayable creation of an organization work type and its initial draft."""
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
import json
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from services.api_idempotency import build_api_idempotency_service, hash_request_payload
from services.construction.construction_master_work_types import WorkTypeVersionDefinition
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError, ConstructionOnboardingValidationError,
)
from services.construction.construction_organization_work_types import (
    ConstructionOrganizationWorkTypeService, OrganizationWorkTypeDraftCreated,
    OrganizationWorkTypeDraftDefinitionUpdate, OrganizationWorkTypeDraftInput,
    OrganizationWorkTypeDraftParameterState, OrganizationWorkTypeDraftParameterUpdate,
    OrganizationWorkTypeDraftVersionState, OrganizationWorkTypeParameterInput,
    OrganizationWorkTypeRevisionCreated, OrganizationWorkTypeVersionPublished,
    build_construction_organization_work_type_service,
)
from services.construction.construction_settings_keyed_workflow import ConstructionSettingsKeyedWorkflow

OPERATION = "construction.organization_work_type.create_draft"
EDIT_OPERATION = "construction.organization_work_type.edit_draft_definition"
ADD_PARAMETER_OPERATION = "construction.organization_work_type.add_draft_parameter"
EDIT_PARAMETER_OPERATION = "construction.organization_work_type.edit_draft_parameter"
PUBLISH_OPERATION = "construction.organization_work_type.publish_draft"
REVISION_OPERATION = "construction.organization_work_type.create_revision"


class ReceiptContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: int = Field(ge=1, le=1)
    tenant_id: UUID
    user_id: UUID
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class DraftCreationReceipt(ReceiptContext):
    work_type_id: UUID
    version_id: UUID
    version: int = Field(ge=1, le=1)
    work_type_row_version: int = Field(ge=1, le=1)
    version_row_version: int = Field(ge=1, le=1)


def encode_result(result):
    if not isinstance(result, DraftCreationReceipt):
        raise ConstructionOnboardingOperationError("Organization work-type receipt is invalid.")
    return result.model_dump(mode="json")


def decode_context(model, payload, *, actor, request):
    try:
        receipt = model.model_validate_json(json.dumps(payload, allow_nan=False))
        if (
            receipt.model_dump(mode="json") != payload or receipt.tenant_id != actor.tenant_id
            or receipt.user_id != actor.user_id or receipt.request_hash != hash_request_payload(request)
        ):
            raise ValueError()
        return receipt
    except (TypeError, ValueError):
        raise ConstructionOnboardingOperationError("Organization work-type receipt is invalid.") from None


def decode_result(payload, *, actor, request):
    receipt = decode_context(DraftCreationReceipt, payload, actor=actor, request=request)
    if receipt.work_type_id == receipt.version_id:
        raise ConstructionOnboardingOperationError("Organization work-type receipt is invalid.")

    return OrganizationWorkTypeDraftCreated(
        work_type_id=receipt.work_type_id, version_id=receipt.version_id,
        version=receipt.version, work_type_row_version=receipt.work_type_row_version,
        version_row_version=receipt.version_row_version,
    )


class DraftDefinitionReceipt(ReceiptContext):
    work_type_id: UUID
    version: OrganizationWorkTypeDraftVersionState
    changed: bool


def encode_definition(result):
    if not isinstance(result, DraftDefinitionReceipt):
        raise ConstructionOnboardingOperationError("Organization work-type edit receipt is invalid.")
    return result.model_dump(mode="json")


def decode_definition(payload, *, actor, request):
    receipt = decode_context(DraftDefinitionReceipt, payload, actor=actor, request=request)
    expected = request["expected_row_version"]
    fields = request["fields"]
    if (
        str(receipt.work_type_id) != request["work_type_id"]
        or str(receipt.version.id) != request["version_id"]
        or receipt.version.row_version != expected + int(receipt.changed)
        or hash_request_payload(receipt.version.model_dump(include=set(fields))) != hash_request_payload(fields)
    ):
        raise ConstructionOnboardingOperationError("Organization work-type edit receipt is invalid.")

    return OrganizationWorkTypeDraftDefinitionUpdate(
        work_type_id=receipt.work_type_id, version=receipt.version, changed=receipt.changed,
    )


class DraftParameterReceipt(ReceiptContext):
    work_type_id: UUID
    version_id: UUID
    row_version: int = Field(ge=1, le=2**63 - 1)
    parameter: OrganizationWorkTypeDraftParameterState
    created: bool
    changed: bool


def encode_parameter(result):
    if not isinstance(result, DraftParameterReceipt):
        raise ConstructionOnboardingOperationError("Organization work-type parameter receipt is invalid.")
    return result.model_dump(mode="json")


def decode_parameter(payload, *, actor, request):
    receipt = decode_context(DraftParameterReceipt, payload, actor=actor, request=request)
    parameter_id = request["parameter_id"]
    if (
        str(receipt.work_type_id) != request["work_type_id"]
        or str(receipt.version_id) != request["version_id"]
        or receipt.created != (parameter_id is None)
        or (receipt.created and not receipt.changed)
        or (parameter_id is not None and str(receipt.parameter.id) != parameter_id)
        or receipt.row_version != request["expected_row_version"] + int(receipt.changed)
        or hash_request_payload(receipt.parameter.model_dump(exclude={"id"}))
        != hash_request_payload(request["definition"])
    ):
        raise ConstructionOnboardingOperationError("Organization work-type parameter receipt is invalid.")

    return OrganizationWorkTypeDraftParameterUpdate(
        work_type_id=receipt.work_type_id, version_id=receipt.version_id, row_version=receipt.row_version,
        parameter=receipt.parameter, created=receipt.created, changed=receipt.changed,
    )


class DraftPublicationReceipt(ReceiptContext):
    work_type_id: UUID
    version_id: UUID
    version: int = Field(ge=1, le=2**31 - 1)
    row_version: int = Field(ge=1, le=2**63 - 1)
    published_at: AwareDatetime


def encode_publication(result):
    if not isinstance(result, DraftPublicationReceipt):
        raise ConstructionOnboardingOperationError("Organization work-type publication receipt is invalid.")
    return result.model_dump(mode="json")


def decode_publication(payload, *, actor, request):
    receipt = decode_context(DraftPublicationReceipt, payload, actor=actor, request=request)
    if (
        str(receipt.work_type_id) != request["work_type_id"]
        or str(receipt.version_id) != request["version_id"]
        or receipt.row_version != request["expected_row_version"] + 1
        or receipt.published_at.utcoffset() != timedelta(0)
    ):
        raise ConstructionOnboardingOperationError("Organization work-type publication receipt is invalid.")

    return OrganizationWorkTypeVersionPublished(
        work_type_id=receipt.work_type_id, version_id=receipt.version_id,
        version=receipt.version, row_version=receipt.row_version, published_at=receipt.published_at,
    )


class DraftRevisionReceipt(ReceiptContext):
    work_type_id: UUID
    base_version_id: UUID
    version_id: UUID
    version: int = Field(ge=2, le=2**31 - 1)
    work_type_row_version: int = Field(ge=1, le=2**63 - 1)
    version_row_version: int = Field(ge=1, le=1)


def encode_revision(result):
    if not isinstance(result, DraftRevisionReceipt):
        raise ConstructionOnboardingOperationError("Organization work-type revision receipt is invalid.")
    return result.model_dump(mode="json")


def decode_revision(payload, *, actor, request):
    receipt = decode_context(DraftRevisionReceipt, payload, actor=actor, request=request)
    if (
        str(receipt.work_type_id) != request["work_type_id"]
        or str(receipt.base_version_id) != request["base_version_id"]
        or receipt.version_id == receipt.base_version_id
        or receipt.work_type_row_version != request["expected_work_type_row_version"]
    ):
        raise ConstructionOnboardingOperationError("Organization work-type revision receipt is invalid.")
    return OrganizationWorkTypeRevisionCreated(
        work_type_id=receipt.work_type_id, base_version_id=receipt.base_version_id, version_id=receipt.version_id,
        version=receipt.version, work_type_row_version=receipt.work_type_row_version,
        version_row_version=receipt.version_row_version,
    )


class ConstructionOrganizationWorkTypeWorkflow:
    def __init__(self, *, session, draft_service, idempotency_service):
        if not isinstance(draft_service, ConstructionOrganizationWorkTypeService):
            raise ValueError("Organization work-type workflow requires its draft service.")
        self.service = draft_service
        self.runner = ConstructionSettingsKeyedWorkflow(
            session=session, authorizer=draft_service.authorizer, idempotency_service=idempotency_service,
            operation=OPERATION, response_status=201, encode_result=encode_result, decode_result=decode_result,
        )
        self.definition_runner = ConstructionSettingsKeyedWorkflow(
            session=session, authorizer=draft_service.authorizer, idempotency_service=idempotency_service,
            operation=EDIT_OPERATION, response_status=200,
            encode_result=encode_definition, decode_result=decode_definition,
        )
        self.add_parameter_runner = ConstructionSettingsKeyedWorkflow(
            session=session, authorizer=draft_service.authorizer, idempotency_service=idempotency_service,
            operation=ADD_PARAMETER_OPERATION, response_status=201,
            encode_result=encode_parameter, decode_result=decode_parameter,
        )
        self.edit_parameter_runner = ConstructionSettingsKeyedWorkflow(
            session=session, authorizer=draft_service.authorizer, idempotency_service=idempotency_service,
            operation=EDIT_PARAMETER_OPERATION, response_status=200,
            encode_result=encode_parameter, decode_result=decode_parameter,
        )
        self.publication_runner = ConstructionSettingsKeyedWorkflow(
            session=session, authorizer=draft_service.authorizer, idempotency_service=idempotency_service,
            operation=PUBLISH_OPERATION, response_status=200,
            encode_result=encode_publication, decode_result=decode_publication,
        )
        self.revision_runner = ConstructionSettingsKeyedWorkflow(
            session=session, authorizer=draft_service.authorizer, idempotency_service=idempotency_service,
            operation=REVISION_OPERATION, response_status=201, encode_result=encode_revision, decode_result=decode_revision,
        )

    async def create_draft(self, *, actor, payload, idempotency_key, trace_id=None):
        try:
            if type(payload) is not dict:
                raise ValueError()
            definition = OrganizationWorkTypeDraftInput.model_validate(payload)
            request = definition.model_dump(mode="json")
            request_hash = hash_request_payload(request)
        except (TypeError, ValueError):
            raise ConstructionOnboardingValidationError("Organization work-type draft input is invalid.") from None

        async def perform():
            result = await self.service.create_draft(
                actor=actor, payload=definition.model_dump(), trace_id=trace_id, manage_transaction=False,
            )
            return DraftCreationReceipt(
                schema_version=1, tenant_id=actor.tenant_id, user_id=actor.user_id,
                request_hash=request_hash, **asdict(result),
            )

        return await self.runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


    async def edit_definition(
        self, *, actor, work_type_id, version_id, expected_row_version,
        fields, idempotency_key, trace_id=None,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID)
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
            or type(fields) is not dict or not fields.keys() <= WorkTypeVersionDefinition.model_fields.keys()
        ):
            raise ConstructionOnboardingValidationError("Organization work-type draft update is invalid.")
        requested = deepcopy(fields)
        request = {
            "work_type_id": str(work_type_id), "version_id": str(version_id),
            "expected_row_version": expected_row_version, "fields": requested,
        }
        try:
            request_hash = hash_request_payload(request)
        except (TypeError, ValueError):
            raise ConstructionOnboardingValidationError("Organization work-type draft fields are invalid.") from None

        async def perform():
            result = await self.service.update_draft_definition(
                actor=actor, work_type_id=work_type_id, version_id=version_id,
                expected_row_version=expected_row_version, fields=requested, trace_id=trace_id,
                manage_transaction=False,
            )
            return DraftDefinitionReceipt(
                schema_version=1, tenant_id=actor.tenant_id, user_id=actor.user_id, request_hash=request_hash,
                work_type_id=result.work_type_id, version=result.version, changed=result.changed,
            )

        return await self.definition_runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


    async def save_parameter(
        self, *, actor, work_type_id, version_id, expected_row_version, definition,
        idempotency_key, parameter_id=None, trace_id=None,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID)
            or (parameter_id is not None and not isinstance(parameter_id, UUID))
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
            or type(definition) is not dict
        ):
            raise ConstructionOnboardingValidationError("Organization work-type parameter request is invalid.")
        try:
            data = OrganizationWorkTypeParameterInput.model_validate(definition).model_dump()
            request = {
                "work_type_id": str(work_type_id), "version_id": str(version_id),
                "parameter_id": None if parameter_id is None else str(parameter_id),
                "expected_row_version": expected_row_version, "definition": data,
            }
            request_hash = hash_request_payload(request)
        except (TypeError, ValueError):
            raise ConstructionOnboardingValidationError("Organization work-type parameter fields are invalid.") from None

        async def perform():
            result = await self.service.save_draft_parameter(
                actor=actor, work_type_id=work_type_id, version_id=version_id, parameter_id=parameter_id,
                expected_row_version=expected_row_version, definition=data,
                trace_id=trace_id, manage_transaction=False,
            )
            return DraftParameterReceipt(
                schema_version=1, tenant_id=actor.tenant_id, user_id=actor.user_id, request_hash=request_hash,
                work_type_id=result.work_type_id, version_id=result.version_id, row_version=result.row_version,
                parameter=result.parameter, created=result.created, changed=result.changed,
            )

        runner = self.add_parameter_runner if parameter_id is None else self.edit_parameter_runner
        return await runner.execute(actor=actor, idempotency_key=idempotency_key, request=request, perform=perform)


    async def publish_draft(
        self, *, actor, work_type_id, version_id, expected_row_version, idempotency_key, trace_id=None,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID)
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
        ):
            raise ConstructionOnboardingValidationError("Organization work-type publication request is invalid.")
        request = {
            "work_type_id": str(work_type_id), "version_id": str(version_id),
            "expected_row_version": expected_row_version,
        }
        request_hash = hash_request_payload(request)

        async def perform():
            result = await self.service.publish_draft(
                actor=actor, work_type_id=work_type_id, version_id=version_id,
                expected_row_version=expected_row_version, trace_id=trace_id, manage_transaction=False,
            )
            return DraftPublicationReceipt(
                schema_version=1, tenant_id=actor.tenant_id, user_id=actor.user_id,
                request_hash=request_hash, **asdict(result),
            )

        return await self.publication_runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


    async def create_revision(
        self, *, actor, work_type_id, base_version_id, expected_work_type_row_version,
        idempotency_key, trace_id=None,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(base_version_id, UUID)
            or type(expected_work_type_row_version) is not int
            or not 1 <= expected_work_type_row_version <= 2**63 - 1
        ):
            raise ConstructionOnboardingValidationError("Organization work-type revision request is invalid.")
        request = {
            "work_type_id": str(work_type_id), "base_version_id": str(base_version_id),
            "expected_work_type_row_version": expected_work_type_row_version,
        }
        request_hash = hash_request_payload(request)

        async def perform():
            result = await self.service.create_revision(
                actor=actor, work_type_id=work_type_id, base_version_id=base_version_id,
                expected_work_type_row_version=expected_work_type_row_version,
                trace_id=trace_id, manage_transaction=False,
            )
            return DraftRevisionReceipt(
                schema_version=1, tenant_id=actor.tenant_id, user_id=actor.user_id,
                request_hash=request_hash, **asdict(result),
            )

        return await self.revision_runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


def build_construction_organization_work_type_workflow(*, session, idempotency_encryption_key, now_provider=None):
    return ConstructionOrganizationWorkTypeWorkflow(
        session=session,
        draft_service=build_construction_organization_work_type_service(session=session, now_provider=now_provider),
        idempotency_service=build_api_idempotency_service(session, encryption_key=idempotency_encryption_key),
    )
