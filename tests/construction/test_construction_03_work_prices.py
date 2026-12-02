"""CON-025 service tests using local transactions and exact Decimal fixtures."""
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import DefaultClause, Text, insert, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.types import TypeDecorator

from database.models import ConstructionOrganizationWorkItem, ConstructionWorkPrice
from database.repositories.construction.construction_work_prices import ConstructionWorkPriceRepository
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_price_books import PriceBookNotFoundError, PriceBookValidationError
from services.construction.construction_work_prices import ConstructionWorkPriceService, WorkPriceAlreadyExistsError
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books, create as create_book


class LocalExactAmount(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return format(value, "f") if value is not None else None

    def process_result_value(self, value, dialect):
        return Decimal(value) if value is not None else None


@pytest.fixture
def work_prices(books):
    c = books
    metadata = c.table.metadata
    items = ConstructionOrganizationWorkItem.__table__.to_metadata(metadata)
    for column in (items.c.created_at, items.c.updated_at):
        column.type = LocalUTC()
        column.server_default = DefaultClause(text("'2026-01-01 00:00:00.000000'"))
    for constraint in tuple(items.constraints):
        if constraint.name in {
            "ck_con_022_work_items_name", "ck_con_022_work_items_unit",
            "ck_con_022_work_items_phase", "ck_con_022_work_items_language",
            "ck_con_022_work_items_timestamps",
        }:
            items.constraints.remove(constraint)
    c.prices = table = ConstructionWorkPrice.__table__.to_metadata(metadata)
    for name in ("base_sell_price", "internal_cost_unit", "markup_percent"):
        table.c[name].type = LocalExactAmount()
    for column in (table.c.created_at, table.c.updated_at):
        column.type = LocalUTC()
        column.server_default = DefaultClause(text("'2026-01-01 00:00:00.000000'"))
    for constraint in tuple(table.constraints):
        if constraint.name in {"ck_price_book_work_prices_amount", "ck_price_book_work_prices_timestamps"}:
            table.constraints.remove(constraint)
    metadata.create_all(c.sync.get_bind(), tables=[items, table])
    c.item, c.foreign_item = uuid4(), uuid4()
    work_fields = dict(name="Painting", unit_code="M2", work_phase_code="PAINT_FINISH",
                       source_language="en", active=True, created_by=c.user)
    c.sync.execute(insert(items), [
        work_fields | {"id": c.item, "tenant_id": c.tenant},
        work_fields | {"id": c.foreign_item, "tenant_id": c.foreign},
    ])
    c.sync.commit()
    repository = ConstructionWorkPriceRepository(c.session)
    repository.table, repository.books, repository.work_items = table, c.books, items
    repository._insert = lambda: sqlite_insert(table)
    c.price_service = ConstructionWorkPriceService(
        session=c.session, repository=repository, access_repository=c.access,
        event_repository=c.events, serialization=c.serialization, now_provider=lambda: c.now,
    )
    return c


async def create(c, book, amount, *, item_id=None, manage_transaction=True):
    begin(c)
    return await c.price_service.create_price(
        actor=c.actor, book_id=book.id, work_item_id=c.item if item_id is None else item_id,
        base_sell_price=amount, trace_id="work-price-create", manage_transaction=manage_transaction,
    )


def audits(c):
    return c.sync.execute(select(c.audits).where(
        c.audits.c.event_type.in_(("construction_work_price_created", "construction_work_price_updated")),
    )).mappings().all()


@pytest.mark.asyncio
async def test_exact_sales_price_zero_and_unique_pair(work_prices):
    c = work_prices
    first = await create_book(c)
    other = await create_book(c, name="Other")
    amount = Decimal("1234.12345678901234567890")
    created = await create(c, first, amount)
    price = created.price
    assert created.changed and price.base_sell_price == amount and price.currency == "EUR"
    assert price.row_version == 1 and price.organization_work_item_id == c.item
    with pytest.raises(WorkPriceAlreadyExistsError):
        await create(c, first, Decimal("50"))
    zero = await create(c, other, Decimal("0"))
    assert zero.price.base_sell_price == Decimal("0")
    begin(c)
    assert await c.price_service.get_price(actor=c.actor, book_id=first.id, price_id=price.id) == price
    with pytest.raises(PriceBookNotFoundError):
        await c.price_service.get_price(actor=c.actor, book_id=other.id, price_id=price.id)
    begin(c)
    page = await c.price_service.list_prices(actor=c.actor, book_id=first.id)
    assert page.items == (price,) and page.next_after_id is None
    relevant = next(audit for audit in audits(c) if audit["entity_id"] == price.id)
    assert relevant["payload"]["changes"] == [
        {"field": "base_sell_price", "old_value": None, "new_value": "1234.12345678901234567890"},
    ]


@pytest.mark.asyncio
async def test_update_and_stale_noop_conflict(work_prices):
    c = work_prices
    book = await create_book(c)
    price = (await create(c, book, Decimal("10"))).price
    options = dict(actor=c.actor, book_id=book.id, price_id=price.id, base_sell_price=Decimal("12.50"))
    begin(c)
    changed = await c.price_service.update_price(**options, expected_row_version=1)
    assert changed.changed and changed.price.row_version == 2 and changed.price.base_sell_price == Decimal("12.50")
    begin(c)
    unchanged = await c.price_service.update_price(**options, expected_row_version=2)
    assert unchanged.changed is False and unchanged.price == changed.price
    begin(c)
    with pytest.raises(ConstructionRowVersionConflictError):
        await c.price_service.update_price(**options, expected_row_version=1)
    assert len(audits(c)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [Decimal("-1"), Decimal("NaN"), Decimal("Infinity"), 10.5])
async def test_invalid_amount_never_writes(work_prices, amount):
    c = work_prices
    book = await create_book(c)
    with pytest.raises(PriceBookValidationError):
        await create(c, book, amount)
    assert c.sync.execute(select(c.prices)).all() == audits(c) == []


@pytest.mark.asyncio
async def test_foreign_work_and_membership_recheck(work_prices):
    c = work_prices
    book = await create_book(c)
    with pytest.raises(PriceBookNotFoundError):
        await create(c, book, Decimal("20"), item_id=c.foreign_item)
    c.after_audit = lambda: setattr(c, "membership", False)
    with pytest.raises(ConstructionPermissionDeniedError):
        await create(c, book, Decimal("20"))
    assert c.sync.execute(select(c.prices)).all() == audits(c) == []


@pytest.mark.asyncio
async def test_caller_transaction_rolls_back_sale_price_and_audit(work_prices):
    c = work_prices
    book = await create_book(c)
    await create(c, book, Decimal("50"), manage_transaction=False)
    assert len(c.sync.execute(select(c.prices)).all()) == len(audits(c)) == 1
    await c.session.rollback()
    assert c.sync.execute(select(c.prices)).all() == audits(c) == []


@pytest.mark.asyncio
async def test_work_cost_stays_in_its_price_book_and_requires_cost_read(work_prices):
    c = work_prices
    lisbon = await create_book(c)
    cascais = await create_book(c, name="Cascais")
    lisbon_price = (await create(c, lisbon, Decimal("14"))).price
    cascais_price = (await create(c, cascais, Decimal("17"))).price
    amount = Decimal("8.1234567890123456789")
    c.sync.execute(c.prices.update().where(c.prices.c.id == lisbon_price.id).values(
        internal_cost_unit=amount,
    ))
    c.sync.commit()

    begin(c)
    cost = await c.price_service.get_cost(actor=c.actor, book_id=lisbon.id, price_id=lisbon_price.id)
    assert cost.price == lisbon_price
    assert cost.internal_cost_unit == amount
    assert cost.pricing_model == "FIXED_SELL_PRICE"
    assert cost.markup_percent is None
    assert "internal_cost_unit" not in cost.price.model_dump()

    begin(c)
    assert (await c.price_service.get_cost(
        actor=c.actor, book_id=cascais.id, price_id=cascais_price.id,
    )).internal_cost_unit is None

    begin(c)
    with pytest.raises(PriceBookNotFoundError):
        await c.price_service.get_cost(actor=c.actor, book_id=cascais.id, price_id=lisbon_price.id)

    c.grant.role = "EXECUTOR"
    c.grant.scope_type, c.grant.scope_id = "project", uuid4()
    begin(c)
    with pytest.raises(ConstructionPermissionDeniedError):
        await c.price_service.get_cost(actor=c.actor, book_id=lisbon.id, price_id=lisbon_price.id)


async def update_fixed_cost(c, price, amount, *, version=None):
    begin(c)
    return await c.price_service.update_fixed_cost(
        actor=c.actor, book_id=price.price_book_id, price_id=price.id,
        expected_row_version=price.row_version if version is None else version,
        internal_cost_unit=amount, trace_id="work-cost-test",
    )


@pytest.mark.asyncio
async def test_fixed_work_cost_write_preserves_sale_price_and_audits_exact_amount(work_prices):
    c = work_prices
    book = await create_book(c)
    price = (await create(c, book, Decimal("14"))).price
    amount = Decimal("8.1234567890123456789")

    changed = await update_fixed_cost(c, price, amount)
    assert changed.changed and changed.cost.internal_cost_unit == amount
    assert changed.cost.price.base_sell_price == Decimal("14")
    assert changed.cost.price.row_version == 2
    assert (await update_fixed_cost(c, price, amount, version=2)).changed is False
    with pytest.raises(ConstructionRowVersionConflictError):
        await update_fixed_cost(c, price, amount)

    events = audits(c)
    assert len(events) == 2
    assert events[1]["trace_id"] == "work-cost-test"
    assert events[1]["payload"]["changes"] == [
        {"field": "internal_cost_unit", "old_value": None, "new_value": format(amount, "f")},
    ]
    cleared = await update_fixed_cost(c, price, None, version=2)
    assert cleared.changed and cleared.cost.internal_cost_unit is None
    assert cleared.cost.price.row_version == 3
    assert cleared.cost.price.base_sell_price == Decimal("14")


@pytest.mark.asyncio
async def test_fixed_work_cost_write_rolls_back_on_authority_loss_after_audit(work_prices):
    c = work_prices
    book = await create_book(c)
    price = (await create(c, book, Decimal("14"))).price
    c.after_audit = lambda: setattr(c, "membership", False)

    with pytest.raises(ConstructionPermissionDeniedError):
        await update_fixed_cost(c, price, Decimal("8"))

    assert len(audits(c)) == 1
    row = c.sync.execute(select(c.prices).where(c.prices.c.id == price.id)).mappings().one()
    assert row["internal_cost_unit"] is None and row["row_version"] == 1
    assert row["base_sell_price"] == Decimal("14")


@pytest.mark.asyncio
async def test_fixed_work_cost_write_requires_cost_edit_and_leaves_cost_plus_for_pricing(work_prices):
    c = work_prices
    book = await create_book(c)
    price = (await create(c, book, Decimal("14"))).price
    c.grant.role, c.grant.scope_type, c.grant.scope_id = "OBSERVER", "project", uuid4()
    with pytest.raises(ConstructionPermissionDeniedError):
        await update_fixed_cost(c, price, Decimal("8"))

    c.grant.role, c.grant.scope_type, c.grant.scope_id = "OWNER", "tenant", c.tenant
    c.sync.execute(c.prices.update().where(c.prices.c.id == price.id).values(
        pricing_model="COST_PLUS", internal_cost_unit=Decimal("7"), markup_percent=Decimal("100"),
    ))
    c.sync.commit()
    with pytest.raises(PriceBookValidationError):
        await update_fixed_cost(c, price, Decimal("8"))

    assert len(audits(c)) == 1
