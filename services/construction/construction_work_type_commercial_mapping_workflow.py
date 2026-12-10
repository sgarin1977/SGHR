"""Replayable creation of a base commercial work-type mapping."""
import json
from datetime import timezone
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from services.api_idempotency import build_api_idempotency_service
from services.construction.construction_work_type_commercial_mappings import (
    BASE_EDIT_FIELDS, MAX_ROW_VERSION,
    CommercialMappingBaseDefinition, CommercialMappingMatch, CommercialMappingOperationError, CommercialMappingUpdate,
    CommercialMappingValidationError, build_construction_work_type_commercial_mapping_service,
)
from services.construction.construction_settings_keyed_workflow import ConstructionSettingsKeyedWorkflow


OPERATION = "construction.work_type_commercial_mapping.create"
UPDATE_OPERATION = "construction.work_type_commercial_mapping.update"


class CommercialMappingPatchFields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    organization_work_item_id: UUID | None = None
    valid_from: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None
    active: bool | None = None

    @field_validator("valid_from", "valid_until")
    @classmethod
    def utc(cls, value):
        try:
            return value.astimezone(timezone.utc) if value is not None else None
        except OverflowError:
            raise ValueError("Timestamp is outside the supported range.") from None

    @model_validator(mode="after")
    def check_patch(self):
        provided = self.model_fields_set & BASE_EDIT_FIELDS
        if not provided or any(
            getattr(self, field) is None for field in provided & {"organization_work_item_id", "active"}
        ):
            raise ValueError("Expected at least one editable field and non-null target and active values.")
        return self


class CommercialMappingWriteAuthority:
    def __init__(self, service):
        self.service = service
        self.session = service.session

    def _now(self):
        return self.service._now()

    def _same_transaction(self, transaction):
        self.service._same_transaction(transaction)

    async def _authorize(self, actor):
        await self.service._authorize(
            actor, None, self.session.get_transaction(), permission="construction.pricing.edit",
        )

    def _operation(self, actor, *, write):
        return self.service._write_operation(actor)


class CommercialMappingKeyedWorkflow(ConstructionSettingsKeyedWorkflow):
    authorizer_type = CommercialMappingWriteAuthority
    operation_namespace = "work_type_commercial_mapping"
    resource_name = "commercial work-type mapping"


def encode_result(result):
    if not isinstance(result, CommercialMappingMatch):
        raise CommercialMappingOperationError("Invalid commercial mapping receipt.")
    return result.model_dump(mode="json")


def decode_result(payload, *, actor, request):
    try:
        result = CommercialMappingMatch.model_validate_json(json.dumps(payload, allow_nan=False))
        if (
            result.model_dump(mode="json") != payload
            or result.tenant_id != actor.tenant_id or result.row_version != 1
            or result.technology_card_version_id is not None
            or result.model_dump(mode="json", include=set(request)) != request
        ):
            raise ValueError()
    except (ValueError, TypeError):
        raise CommercialMappingOperationError("Invalid commercial mapping receipt.") from None
    return result


def encode_update(result):
    if not isinstance(result, CommercialMappingUpdate) or type(result.changed) is not bool:
        raise CommercialMappingOperationError("Invalid commercial mapping update receipt.")
    return {"mapping": result.mapping.model_dump(mode="json"), "changed": result.changed}


def decode_update(payload, *, actor, request):
    try:
        if not isinstance(payload, dict) or set(payload) != {"mapping", "changed"} or type(payload["changed"]) is not bool:
            raise ValueError()
        mapping = CommercialMappingMatch.model_validate_json(json.dumps(payload["mapping"], allow_nan=False))
        result = CommercialMappingUpdate(mapping, payload["changed"])
        patched = CommercialMappingPatchFields.model_validate(
            mapping.model_dump(include=set(request["fields"])),
        )
        if (
            encode_update(result) != payload
            or str(mapping.id) != request["mapping_id"] or mapping.tenant_id != actor.tenant_id
            or mapping.row_version != request["expected_row_version"] + int(result.changed)
            or mapping.technology_card_version_id is not None
            or patched.model_dump(mode="json", exclude_unset=True) != request["fields"]
        ):
            raise ValueError()
    except (ValueError, TypeError):
        raise CommercialMappingOperationError("Invalid commercial mapping update receipt.") from None
    return result


class ConstructionCommercialMappingWorkflow:
    def __init__(self, *, service, idempotency_service):
        self.service = service
        self.update_runner = CommercialMappingKeyedWorkflow(
            session=service.session, authorizer=CommercialMappingWriteAuthority(service),
            idempotency_service=idempotency_service, operation=UPDATE_OPERATION, response_status=200,
            encode_result=encode_update, decode_result=decode_update,
        )
        self.runner = CommercialMappingKeyedWorkflow(
            session=service.session, authorizer=CommercialMappingWriteAuthority(service),
            idempotency_service=idempotency_service, operation=OPERATION, response_status=201,
            encode_result=encode_result, decode_result=decode_result,
        )

    async def create_base(self, *, actor, definition, idempotency_key, trace_id=None):
        try:
            fields = CommercialMappingBaseDefinition.model_validate(definition)
        except ValidationError:
            raise CommercialMappingValidationError("Invalid base commercial mapping.") from None

        async def perform():
            return await self.service._insert_base(
                actor=actor, definition=fields, trace_id=trace_id,
                transaction=self.service.session.get_transaction(),
            )

        return await self.runner.execute(
            actor=actor, idempotency_key=idempotency_key,
            request=fields.model_dump(mode="json"), perform=perform,
        )


    async def update_base(
        self, *, actor, mapping_id, expected_row_version, fields, idempotency_key, trace_id=None,
    ):
        if (
            not isinstance(mapping_id, UUID) or type(expected_row_version) is not int
            or not 1 <= expected_row_version <= MAX_ROW_VERSION
        ):
            raise CommercialMappingValidationError("Invalid base commercial mapping patch.")
        try:
            patch = CommercialMappingPatchFields.model_validate(fields)
        except ValidationError:
            raise CommercialMappingValidationError("Invalid base commercial mapping patch.") from None

        async def perform():
            return await self.service._update_base(
                actor=actor, mapping_id=mapping_id, expected_row_version=expected_row_version,
                fields=patch.model_dump(exclude_unset=True), trace_id=trace_id,
                transaction=self.service.session.get_transaction(),
            )

        return await self.update_runner.execute(
            actor=actor, idempotency_key=idempotency_key, perform=perform,
            request={
                "mapping_id": str(mapping_id), "expected_row_version": expected_row_version,
                "fields": patch.model_dump(mode="json", exclude_unset=True),
            },
        )


def build_commercial_mapping_workflow(*, session, encryption_key):
    return ConstructionCommercialMappingWorkflow(
        service=build_construction_work_type_commercial_mapping_service(session),
        idempotency_service=build_api_idempotency_service(session, encryption_key=encryption_key),
    )

# CON_039H_BASE_MAPPING_PATCH_HTTP_V1
