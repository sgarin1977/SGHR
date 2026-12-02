"""Atomic replay protection for CON-022 organization work item writes."""
import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from services.api_idempotency import (
    ApiIdempotencyKeyReusedError, build_api_idempotency_service, hash_request_payload,
)
from services.construction.construction_organization_work_items import (
    EDIT, FIELDS, MAX_VERSION, ConstructionOrganizationWorkItemService,
    ConstructionWorkItemOperationError, ConstructionWorkItemValidationError,
    WorkItemChange, WorkItemState, _definition, build_construction_organization_work_item_service,
)
from services.construction.construction_settings_keyed_workflow import ConstructionSettingsKeyedWorkflow

CREATE = "construction.organization_work_item.create"
UPDATE = "construction.organization_work_item.update"


class WorkItemIdempotencyKeyReusedError(ApiIdempotencyKeyReusedError, ConstructionWorkItemOperationError):
    pass


class WorkItemWriteInProgressError(ConstructionWorkItemOperationError):
    pass


class WorkItemWriteAuthority:
    def __init__(self, service):
        self.service = service
        self.session = service.session

    def _now(self):
        return self.service._now()

    def _same_transaction(self, transaction):
        self.service._same_transaction(transaction)

    async def _authorize(self, actor):
        await self.service._authorize(actor, EDIT, self.session.get_transaction())

    def _operation(self, actor, *, write):
        return self.service._operation(actor, EDIT)


class WorkItemKeyedWorkflow(ConstructionSettingsKeyedWorkflow):
    authorizer_type = WorkItemWriteAuthority
    operation_namespace = "organization_work_item"
    resource_name = "organization work item"
    key_reused_error = WorkItemIdempotencyKeyReusedError
    in_progress_error = WorkItemWriteInProgressError


class WorkItemReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1]
    user_id: UUID
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    item: WorkItemState
    changed: bool


def encode_result(result):
    if not isinstance(result, WorkItemReceipt):
        raise ConstructionWorkItemOperationError("Work item receipt is invalid.")
    return result.model_dump(mode="json")


def decode_result(payload, *, actor, request):
    try:
        receipt = WorkItemReceipt.model_validate_json(json.dumps(payload, allow_nan=False))
        fields = request["fields"]
        if (
            receipt.model_dump(mode="json") != payload or receipt.user_id != actor.user_id
            or receipt.item.tenant_id != actor.tenant_id
            or receipt.request_hash != hash_request_payload(request)
            or receipt.item.updated_at < receipt.item.created_at
            or hash_request_payload(receipt.item.model_dump(include=set(fields))) != hash_request_payload(fields)
        ):
            raise ValueError()
        if request["item_id"] is None:
            if not receipt.changed or receipt.item.row_version != 1 or receipt.item.created_by != actor.user_id:
                raise ValueError()
        elif (
            str(receipt.item.id) != request["item_id"]
            or receipt.item.row_version != request["expected_row_version"] + int(receipt.changed)
        ):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise ConstructionWorkItemOperationError("Work item receipt is invalid.") from None
    return WorkItemChange(receipt.item, receipt.changed)


class ConstructionOrganizationWorkItemWorkflow:
    def __init__(self, *, session, service, idempotency_service=None):
        if not isinstance(service, ConstructionOrganizationWorkItemService) or service.session is not session:
            raise ValueError("Work item writes require their own shared-session service.")
        self.service = service
        self.runners = {}
        if idempotency_service is not None:
            authorizer = WorkItemWriteAuthority(service)
            self.runners = {
                operation: WorkItemKeyedWorkflow(
                    session=session, authorizer=authorizer, idempotency_service=idempotency_service,
                    operation=operation, response_status=status,
                    encode_result=encode_result, decode_result=decode_result,
                )
                for operation, status in ((CREATE, 201), (UPDATE, 200))
            }

    async def _write(self, *, actor, idempotency_key, operation, request, perform):
        if idempotency_key is None:
            return await perform(manage_transaction=True)
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 255:
            raise ConstructionWorkItemValidationError("Work item idempotency key is invalid.")
        runner = self.runners.get(operation)
        if runner is None:
            raise ConstructionWorkItemOperationError("Work item replay is unavailable.")
        try:
            request_hash = hash_request_payload(request)
        except (TypeError, ValueError):
            raise ConstructionWorkItemValidationError("Work item fields are invalid.") from None

        async def perform_keyed():
            result = await perform(manage_transaction=False)
            if not isinstance(result, WorkItemChange):
                raise ConstructionWorkItemOperationError("Work item write result is invalid.")
            return WorkItemReceipt(
                schema_version=1, user_id=actor.user_id, request_hash=request_hash,
                item=result.item, changed=result.changed,
            )

        return await runner.execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform_keyed,
        )

    async def create_item(self, *, actor, fields, idempotency_key=None, trace_id=None):
        values = _definition(fields)

        async def perform(*, manage_transaction):
            return await self.service.create_item(
                actor=actor, fields=values, trace_id=trace_id, manage_transaction=manage_transaction,
            )

        return await self._write(
            actor=actor, idempotency_key=idempotency_key, operation=CREATE, perform=perform,
            request={"item_id": None, "expected_row_version": None, "fields": values},
        )

    async def update_item(self, *, actor, item_id, expected_row_version, fields, idempotency_key=None, trace_id=None):
        if (not isinstance(item_id, UUID) or type(expected_row_version) is not int
                or not 1 <= expected_row_version <= MAX_VERSION or type(fields) is not dict
                or not set(fields).issubset(FIELDS)
                or any(type(value) not in (str, bool) for value in fields.values())):
            raise ConstructionWorkItemValidationError("Work item update is invalid.")
        values = dict(fields)

        async def perform(*, manage_transaction):
            return await self.service.update_item(
                actor=actor, item_id=item_id, expected_row_version=expected_row_version,
                fields=values, trace_id=trace_id, manage_transaction=manage_transaction,
            )

        return await self._write(
            actor=actor, idempotency_key=idempotency_key, operation=UPDATE, perform=perform,
            request={"item_id": str(item_id), "expected_row_version": expected_row_version, "fields": values},
        )


def build_construction_organization_work_item_workflow(
    *, session, idempotency_encryption_key=None, now_provider=None,
):
    return ConstructionOrganizationWorkItemWorkflow(
        session=session,
        service=build_construction_organization_work_item_service(session=session, now_provider=now_provider),
        idempotency_service=(
            build_api_idempotency_service(session, encryption_key=idempotency_encryption_key)
            if idempotency_encryption_key is not None else None
        ),
    )
