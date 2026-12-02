"""CON-030 confirmed work-price imports with local transactions."""
from decimal import Decimal

import pytest
from sqlalchemy import select

from services.construction.construction_price_books import PriceBookOperationError, PriceBookValidationError
from services.construction.construction_work_price_import import WorkPriceImportRow
from services.construction.construction_work_price_import_service import WorkPriceImportConflictError
from test_construction_02_tax_profiles import case
from test_construction_03_price_books import begin, books
from test_construction_03_work_price_import_service import imports, preview
from test_construction_03_work_prices import audits, create, create_book, work_prices


async def confirm(c, shown, *, manage_transaction=True):
    begin(c)
    return await c.import_service.apply_confirmed_preview(
        actor=c.actor, preview=shown, trace_id="confirmed-work-price-import",
        manage_transaction=manage_transaction,
    )


def add_second_work(c):
    items = c.price_service.repository.work_items
    c.sync.execute(items.update().where(items.c.id == c.foreign_item).values(tenant_id=c.tenant))
    c.sync.commit()
    return c.foreign_item


def prices(c):
    return c.sync.execute(select(c.prices).order_by(c.prices.c.id)).mappings().all()


@pytest.mark.asyncio
async def test_confirm_creates_and_updates_in_one_commit(imports):
    c = imports
    second = add_second_work(c)
    book = await create_book(c)
    current = (await create(c, book, Decimal("20.00"))).price
    rows = (
        WorkPriceImportRow(2, c.item, "M2", Decimal("22.75")),
        WorkPriceImportRow(3, second, "M2", Decimal("0")),
    )
    shown = await preview(c, book.id, rows)
    assert [entry.action for entry in shown.rows] == ["UPDATE", "CREATE"]
    c.sync.rollback()
    commits = c.session.commits

    result = await confirm(c, shown)
    changed = {price.organization_work_item_id: price for price in result.changed_prices}
    assert changed[c.item].id == current.id and changed[c.item].row_version == 2
    assert changed[c.item].base_sell_price == Decimal("22.75")
    assert changed[second].base_sell_price == Decimal("0")
    assert result.unchanged_count == 0 and c.session.commits == commits + 1
    assert len(prices(c)) == 2 and len(audits(c)) == 3
    assert sum(event["trace_id"] == "confirmed-work-price-import" for event in audits(c)) == 2


@pytest.mark.asyncio
async def test_confirm_rejects_changed_price_before_any_other_row_is_written(imports):
    c = imports
    second = add_second_work(c)
    book = await create_book(c)
    current = (await create(c, book, Decimal("20"))).price
    shown = await preview(c, book.id, (
        WorkPriceImportRow(2, second, "M2", Decimal("5")),
        WorkPriceImportRow(3, c.item, "M2", Decimal("22")),
    ))
    c.sync.rollback()
    begin(c)
    await c.price_service.update_price(
        actor=c.actor, book_id=book.id, price_id=current.id,
        expected_row_version=1, base_sell_price=Decimal("21"),
    )
    commits = c.session.commits
    with pytest.raises(WorkPriceImportConflictError):
        await confirm(c, shown)
    assert c.session.commits == commits
    assert [(row["organization_work_item_id"], row["base_sell_price"]) for row in prices(c)] == [
        (c.item, Decimal("21")),
    ]
    assert len(audits(c)) == 2


@pytest.mark.asyncio
async def test_late_failure_rolls_back_earlier_price_and_audit(imports):
    c = imports
    second = add_second_work(c)
    book = await create_book(c)
    shown = await preview(c, book.id, (
        WorkPriceImportRow(2, c.item, "M2", Decimal("10")),
        WorkPriceImportRow(3, second, "M2", Decimal("12")),
    ))
    c.sync.rollback()
    commits = c.session.commits
    reached = 0

    def fail_second_audit():
        nonlocal reached
        reached += 1
        c.fail_audit = reached == 2

    c.after_audit = fail_second_audit
    with pytest.raises(PriceBookOperationError):
        await confirm(c, shown)
    assert reached == 2
    assert prices(c) == audits(c) == [] and c.session.commits == commits


@pytest.mark.asyncio
async def test_invalid_preview_is_rejected_and_unchanged_input_adds_no_audit(imports):
    c = imports
    book = await create_book(c)
    await create(c, book, Decimal("10.00"))
    invalid = await preview(c, book.id, (WorkPriceImportRow(2, c.item, "M", Decimal("10")),))
    with pytest.raises(PriceBookValidationError):
        await confirm(c, invalid)
    good = await preview(c, book.id, (WorkPriceImportRow(2, c.item, "M2", Decimal("10")),))
    result = await confirm(c, good)
    assert result.changed_prices == () and result.unchanged_count == 1 and len(audits(c)) == 1


@pytest.mark.asyncio
async def test_caller_owned_transaction_can_roll_back_confirmed_batch(imports):
    c = imports
    book = await create_book(c)
    shown = await preview(c, book.id, (WorkPriceImportRow(2, c.item, "M2", Decimal("12")),))
    c.sync.rollback()
    commits = c.session.commits
    result = await confirm(c, shown, manage_transaction=False)
    assert len(result.changed_prices) == 1 and c.session.commits == commits
    assert len(prices(c)) == len(audits(c)) == 1
    await c.session.rollback()
    assert prices(c) == audits(c) == []


@pytest.mark.asyncio
async def test_cost_plus_transition_invalidates_old_import_and_blocks_fixed_writes(imports):
    c = imports
    other_item = add_second_work(c)
    book = await create_book(c)
    price = (await create(c, book, Decimal("20"))).price
    rows = (
        WorkPriceImportRow(2, other_item, "M2", Decimal("5")),
        WorkPriceImportRow(3, c.item, "M2", Decimal("22")),
    )
    shown = await preview(c, book.id, rows)
    begin(c)
    command = dict(
        actor=c.actor, book_id=book.id, price_id=price.id,
        internal_cost_unit=Decimal("9.5"), markup_percent=Decimal("150"),
    )
    saved = await c.price_service.update_cost_plus(**command, expected_row_version=1)
    assert saved.changed and saved.cost.pricing_model == "COST_PLUS"
    assert saved.cost.price.base_sell_price == Decimal("23.75")
    assert saved.cost.price.row_version == 2
    assert saved.cost.internal_cost_unit == Decimal("9.5")
    assert saved.cost.markup_percent == Decimal("150")

    begin(c)
    assert (await c.price_service.update_cost_plus(**command, expected_row_version=2)).changed is False

    with pytest.raises(WorkPriceImportConflictError):
        await confirm(c, shown)

    current = await preview(c, book.id, rows)
    assert current.rows[1].action == "INVALID"
    assert current.rows[1].issues == ("COST_PLUS_PRICE",)
    assert "internal_cost_unit" not in current.rows[1].current_price.model_dump()

    begin(c)
    with pytest.raises(PriceBookValidationError):
        await c.price_service.update_price(
            actor=c.actor, book_id=book.id, price_id=price.id,
            expected_row_version=2, base_sell_price=Decimal("23.75"),
        )
    assert len(prices(c)) == 1
    events = audits(c)
    assert len(events) == 2
    assert {change["field"] for change in events[-1]["payload"]["changes"]} == {
        "base_sell_price", "internal_cost_unit", "markup_percent", "pricing_model",
    }
