"""CON-030 private preview binding and exact-price round trip."""
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest

from services.construction.construction_work_price_import import WorkPriceImportRow
from services.construction.construction_work_price_import_artifact import (
    WorkPricePreviewArtifactError, WorkPricePreviewBinding, decode_work_price_preview,
    encode_work_price_preview, prepare_work_price_preview,
)
from test_construction_02_tax_profiles import case
from test_construction_03_price_books import begin, books
from test_construction_03_work_price_import_service import imports, preview
from test_construction_03_work_price_xlsx import row, workbook
from test_construction_03_work_prices import create, create_book, work_prices


def binding_for(c, book):
    return WorkPricePreviewBinding(
        job_id=uuid4(), import_id=uuid4(), tenant_id=c.tenant, user_id=c.user,
        book_id=book.id, source_file_id=uuid4(), sheet_name="Prices",
    )


def decode(artifact, binding):
    return decode_work_price_preview(
        content=artifact.content, expected_sha256=artifact.sha256_hex, binding=binding,
    )


@pytest.mark.asyncio
async def test_preview_artifact_round_trips_into_the_confirmed_workflow(imports):
    c = imports
    book = await create_book(c)
    await create(c, book, Decimal("20.00"))
    binding = binding_for(c, book)
    raw = "123.456789012345678900"
    content = workbook(row(5, c.item, f'<c r="C5"><v>{raw}</v></c>'))
    begin(c)
    artifact = await prepare_work_price_preview(
        import_service=c.import_service, actor=c.actor, binding=binding, source_content=content,
    )
    visible = decode(artifact, binding)
    assert visible.rows[0].row.number == 5 and visible.rows[0].action == "UPDATE"
    assert visible.rows[0].row.amount == Decimal(raw)
    assert visible.rows[0].current_price.base_sell_price == Decimal("20.00")
    assert encode_work_price_preview(binding=binding, preview=visible) == artifact
    c.sync.rollback()
    begin(c)
    applied = await c.import_service.apply_confirmed_preview(actor=c.actor, preview=visible)
    assert applied.changed_prices[0].base_sell_price == Decimal(raw)
    assert applied.changed_prices[0].row_version == 2


@pytest.mark.asyncio
async def test_invalid_preview_keeps_source_row_issues(imports):
    c = imports
    book = await create_book(c)
    binding = binding_for(c, book)
    content = workbook(row(7, c.item, '<c r="C7"><f>1+2</f><v>3</v></c>'))
    begin(c)
    artifact = await prepare_work_price_preview(
        import_service=c.import_service, actor=c.actor, binding=binding, source_content=content,
    )
    result = decode(artifact, binding).rows[0]
    assert result.row.number == 7 and result.row.amount is None
    assert result.row.source_issues == result.issues == ("INVALID_PRICE",)
    assert result.action == "INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["job_id", "import_id", "tenant_id", "user_id", "book_id", "source_file_id", "sheet_name"])
async def test_preview_cannot_be_resolved_under_a_different_binding(imports, field):
    c = imports
    book = await create_book(c)
    binding = binding_for(c, book)
    visible = await preview(c, book.id, (WorkPriceImportRow(2, c.item, "M2", Decimal("20")),))
    artifact = encode_work_price_preview(binding=binding, preview=visible)
    other = binding.model_copy(update={field: "Other" if field == "sheet_name" else uuid4()})
    with pytest.raises(WorkPricePreviewArtifactError):
        decode(artifact, other)


@pytest.mark.asyncio
async def test_preview_rejects_modified_bytes_and_noncanonical_record(imports):
    c = imports
    book = await create_book(c)
    binding = binding_for(c, book)
    visible = await preview(c, book.id, ())
    artifact = encode_work_price_preview(binding=binding, preview=visible)
    modified = artifact.content + b" "
    for digest in (artifact.sha256_hex, sha256(modified).hexdigest()):
        with pytest.raises(WorkPricePreviewArtifactError):
            decode_work_price_preview(content=modified, expected_sha256=digest, binding=binding)
