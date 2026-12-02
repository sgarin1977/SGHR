"""CON-030 authorized preview with local organization and price tables."""
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from services.construction import construction_work_price_import_service as import_service
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_price_books import PriceBookNotFoundError
from services.construction.construction_work_price_import import WorkPriceImportRow
from test_construction_02_tax_profiles import case
from test_construction_03_price_books import begin, books
from test_construction_03_work_prices import audits, create, create_book, work_prices


@pytest.fixture
def imports(work_prices):
    c = work_prices
    c.import_service = import_service.ConstructionWorkPriceImportService(prices=c.price_service)
    return c


async def preview(c, book_id, rows):
    begin(c)
    return await c.import_service.preview_rows(actor=c.actor, book_id=book_id, rows=rows)


@pytest.mark.asyncio
async def test_preview_is_scoped_to_selected_book_and_does_not_write(imports, monkeypatch):
    c = imports
    chosen = await create_book(c)
    other = await create_book(c, name="Other")
    price = (await create(c, chosen, Decimal("20.00"))).price
    await create(c, other, Decimal("95.00"))
    commits = c.session.commits
    before = c.sync.execute(select(c.prices).order_by(c.prices.c.id)).all()
    audit_count = len(audits(c))
    repo = c.price_service.repository
    repo.load_import_batch = AsyncMock(wraps=repo.load_import_batch)
    monkeypatch.setattr(import_service, "BATCH_SIZE", 1)

    rows = (
        WorkPriceImportRow(2, c.item, "M2", Decimal("22.75")),
        WorkPriceImportRow(5, c.foreign_item, "M2", Decimal("12")),
    )
    result = await preview(c, chosen.id, rows)
    assert result.book == chosen
    assert result.rows[0].action == "UPDATE" and result.rows[0].current_price == price
    assert result.rows[1].issues == ("WORK_ITEM_NOT_FOUND",)
    assert result.rows[1].current_price is None
    assert repo.load_import_batch.await_count == 2
    assert {call.kwargs["work_item_ids"] for call in repo.load_import_batch.await_args_list} == {
        (c.item,), (c.foreign_item,),
    }
    assert c.sync.execute(select(c.prices).order_by(c.prices.c.id)).all() == before
    assert len(audits(c)) == audit_count and c.session.commits == commits


@pytest.mark.asyncio
async def test_foreign_and_missing_price_book_have_same_result(imports):
    c = imports
    book = await create_book(c)
    c.sync.execute(c.books.update().where(c.books.c.id == book.id).values(tenant_id=c.foreign))
    c.sync.commit()
    for identifier in (book.id, uuid4()):
        with pytest.raises(PriceBookNotFoundError, match="Price book is unavailable"):
            await preview(c, identifier, ())


@pytest.mark.asyncio
async def test_revoked_membership_after_query_cannot_return_preview(imports):
    c = imports
    book = await create_book(c)
    repo = c.price_service.repository
    original = repo.load_import_batch

    async def revoked(**kwargs):
        result = await original(**kwargs)
        c.membership = False
        return result

    repo.load_import_batch = revoked
    row = WorkPriceImportRow(2, c.item, "M2", Decimal("22"))
    with pytest.raises(ConstructionPermissionDeniedError):
        await preview(c, book.id, (row,))
    assert c.sync.execute(select(c.prices)).all() == audits(c) == []


@pytest.mark.asyncio
async def test_missing_membership_denies_preview_before_loading_book(imports):
    c = imports
    book = await create_book(c)
    c.membership = False
    repo = c.price_service.repository
    repo.get_import_book = AsyncMock(wraps=repo.get_import_book)
    with pytest.raises(ConstructionPermissionDeniedError):
        await preview(c, book.id, ())
    repo.get_import_book.assert_not_awaited()
