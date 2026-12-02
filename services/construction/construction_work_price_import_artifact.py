"""Server-owned preview artifact for a queued work-price import."""
from asyncio import to_thread
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from services.construction.construction_price_books import PriceBookOperationError
from services.construction.construction_work_price_import import WorkPriceImportPreview
from services.construction.construction_work_price_import_service import ConstructionWorkPriceImportService
from services.construction.construction_work_price_xlsx import read_work_price_xlsx


class WorkPricePreviewArtifactError(PriceBookOperationError):
    pass


class WorkPricePreviewBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    job_id: UUID
    import_id: UUID
    tenant_id: UUID
    user_id: UUID
    book_id: UUID
    source_file_id: UUID
    sheet_name: str = Field(min_length=1, max_length=31)

    @field_validator("sheet_name")
    @classmethod
    def worksheet_name(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("A valid worksheet name is required.")
        return value


class _PreviewDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1]
    binding: WorkPricePreviewBinding
    preview: WorkPriceImportPreview


@dataclass(frozen=True)
class EncodedWorkPricePreview:
    content: bytes
    sha256_hex: str


def _check_preview(binding, preview):
    if (
        not isinstance(binding, WorkPricePreviewBinding)
        or not isinstance(preview, WorkPriceImportPreview)
        or preview.book.tenant_id != binding.tenant_id or preview.book.id != binding.book_id
    ):
        raise WorkPricePreviewArtifactError("Work price preview scope differs.")
    seen = set()
    for entry in preview.rows:
        row = entry.row
        current = entry.current_price
        if type(row.number) is not int or row.number < 1 or row.number in seen:
            raise WorkPricePreviewArtifactError("Work price preview row references differ.")
        seen.add(row.number)
        if current is not None and (
            current.tenant_id != binding.tenant_id or current.price_book_id != binding.book_id
            or current.organization_work_item_id != row.work_item_id or current.currency != preview.book.currency
        ):
            raise WorkPricePreviewArtifactError("Stored price preview scope differs.")
        if (
            (entry.action == "INVALID") != bool(entry.issues)
            or entry.action == "CREATE" and current is not None
            or entry.action in ("UPDATE", "UNCHANGED") and current is None
        ):
            raise WorkPricePreviewArtifactError("Work price preview actions differ.")


def encode_work_price_preview(*, binding, preview):
    _check_preview(binding, preview)
    try:
        document = _PreviewDocument(schema_version=1, binding=binding, preview=preview)
        content = document.model_dump_json().encode("utf-8")
    except (TypeError, ValueError):
        raise WorkPricePreviewArtifactError("Work price preview could not be encoded.") from None
    return EncodedWorkPricePreview(content, sha256(content).hexdigest())


def decode_work_price_preview(*, content, expected_sha256, binding):
    if (
        not isinstance(content, bytes) or not content
        or not isinstance(expected_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
        or not isinstance(binding, WorkPricePreviewBinding)
        or not compare_digest(sha256(content).hexdigest(), expected_sha256)
    ):
        raise WorkPricePreviewArtifactError("Work price preview integrity check failed.")
    try:
        document = _PreviewDocument.model_validate_json(content)
    except ValidationError:
        raise WorkPricePreviewArtifactError("Stored work price preview is invalid.") from None
    if document.binding != binding or document.model_dump_json().encode("utf-8") != content:
        raise WorkPricePreviewArtifactError("Stored work price preview binding differs.")
    _check_preview(binding, document.preview)
    return document.preview


async def prepare_work_price_preview(*, import_service, actor, binding, source_content):
    """Read authorized source bytes and return the private preview artifact."""
    if (
        not isinstance(import_service, ConstructionWorkPriceImportService)
        or not isinstance(binding, WorkPricePreviewBinding)
        or (getattr(actor, "tenant_id", None), getattr(actor, "user_id", None))
           != (binding.tenant_id, binding.user_id)
    ):
        raise WorkPricePreviewArtifactError("Work price preview actor differs.")
    rows = await to_thread(read_work_price_xlsx, source_content, sheet_name=binding.sheet_name)
    preview = await import_service.preview_rows(actor=actor, book_id=binding.book_id, rows=rows)
    return encode_work_price_preview(binding=binding, preview=preview)
