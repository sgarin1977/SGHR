"""Atomic price-book mutations with encrypted replay receipts."""
import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import to_jsonable_python

from services.api_idempotency import (
    ApiIdempotencyKeyReusedError, build_api_idempotency_service, hash_request_payload,
)
from services.construction.construction_price_books import (
    EDIT, FIELDS, MAX_VERSION, ConstructionPriceBookService, PriceBookChange,
    PriceBookOperationError, PriceBookState, PriceBookValidationError, _definition,
)
from services.construction.construction_settings_keyed_workflow import ConstructionSettingsKeyedWorkflow

CREATE = "construction.price_book.create"
UPDATE = "construction.price_book.update"


class PriceBookWriteAuthority:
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


class PriceBookKeyReusedError(ApiIdempotencyKeyReusedError, PriceBookOperationError):
    pass


class PriceBookWriteInProgressError(PriceBookOperationError):
    pass


class PriceBookKeyedWorkflow(ConstructionSettingsKeyedWorkflow):
    authorizer_type = PriceBookWriteAuthority
    operation_namespace = "price_book"
    resource_name = "price book"
    key_reused_error = PriceBookKeyReusedError
    in_progress_error = PriceBookWriteInProgressError


class PriceBookReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1]
    user_id: UUID
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    book: PriceBookState
    changed: bool


def encode_receipt(receipt):
    return receipt.model_dump(mode="json")


def decode_receipt(payload, *, actor, request):
    try:
        receipt = PriceBookReceipt.model_validate_json(json.dumps(payload, allow_nan=False))
        book = receipt.book
        fields = request["fields"]
        if (
            receipt.model_dump(mode="json") != payload or receipt.user_id != actor.user_id
            or book.tenant_id != actor.tenant_id or book.updated_at < book.created_at
            or receipt.request_hash != hash_request_payload(request)
            or hash_request_payload(book.model_dump(mode="json", include=set(fields))) != hash_request_payload(fields)
        ):
            raise ValueError()
        if request["book_id"] is None:
            if not receipt.changed or book.created_by != actor.user_id or book.row_version != 1:
                raise ValueError()
        elif (
            str(book.id) != request["book_id"]
            or book.row_version != request["expected_row_version"] + int(receipt.changed)
        ):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise PriceBookOperationError("Price book receipt is invalid.") from None
    return PriceBookChange(book, receipt.changed)


class ConstructionPriceBookWorkflow:
    def __init__(self, *, session, service, idempotency_service):
        if not isinstance(service, ConstructionPriceBookService) or service.session is not session:
            raise ValueError("Price-book workflow requires a shared Construction transaction.")
        self.service = service
        authority = PriceBookWriteAuthority(service)
        self.runners = {
            operation: PriceBookKeyedWorkflow(
                session=session, authorizer=authority, idempotency_service=idempotency_service,
                operation=operation, response_status=status,
                encode_result=encode_receipt, decode_result=decode_receipt,
            )
            for operation, status in ((CREATE, 201), (UPDATE, 200))
        }

    async def create_book(self, *, actor, fields, idempotency_key, trace_id=None):
        values = _definition(fields).model_dump()
        return await self._write(
            actor=actor, operation=CREATE, fields=values, idempotency_key=idempotency_key, trace_id=trace_id,
        )

    async def update_book(self, *, actor, book_id, expected_row_version, fields, idempotency_key, trace_id=None):
        if (not isinstance(book_id, UUID) or type(expected_row_version) is not int
                or not 1 <= expected_row_version <= MAX_VERSION
                or not isinstance(fields, dict) or not set(fields).issubset(FIELDS)):
            raise PriceBookValidationError("Price book update is invalid.")
        return await self._write(
            actor=actor, operation=UPDATE, fields=dict(fields), idempotency_key=idempotency_key,
            trace_id=trace_id, book_id=book_id, expected_row_version=expected_row_version,
        )

    async def _write(self, *, actor, operation, fields, idempotency_key, trace_id,
                     book_id=None, expected_row_version=None):
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 255:
            raise PriceBookValidationError("Price book idempotency key is invalid.")
        try:
            request = {
                "book_id": str(book_id) if book_id is not None else None,
                "expected_row_version": expected_row_version,
                "fields": to_jsonable_python(fields),
            }
            request_hash = hash_request_payload(request)
        except (TypeError, ValueError):
            raise PriceBookValidationError("Price book fields are invalid.") from None

        async def perform():
            options = dict(actor=actor, fields=fields, trace_id=trace_id, manage_transaction=False)
            if book_id is None:
                result = await self.service.create_book(**options)
            else:
                result = await self.service.update_book(
                    book_id=book_id, expected_row_version=expected_row_version, **options,
                )
            if not isinstance(result, PriceBookChange) or type(result.changed) is not bool:
                raise PriceBookOperationError("Price book result is invalid.")
            return PriceBookReceipt(
                schema_version=1, user_id=actor.user_id, request_hash=request_hash,
                book=result.book, changed=result.changed,
            )

        return await self.runners[operation].execute(
            actor=actor, idempotency_key=idempotency_key, request=request, perform=perform,
        )


def build_construction_price_book_workflow(*, service, idempotency_encryption_key):
    session = service.session
    return ConstructionPriceBookWorkflow(
        session=session, service=service,
        idempotency_service=build_api_idempotency_service(session, encryption_key=idempotency_encryption_key),
    )
