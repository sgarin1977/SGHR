"""CON-024 service tests with local SQLite transactions."""
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Boolean, Column, DefaultClause, String, Table, Uuid, insert, select, text

from database.models import ConstructionPriceBook
from database.repositories.construction.construction_price_books import (
    ConstructionPriceBookRepository, PriceBookReferenceRepository,
)
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_price_books import (
    ConstructionPriceBookService, PriceBookNotFoundError, PriceBookValidationError,
)
from test_construction_02_tax_profiles import LocalSession, LocalUTC, case


@pytest.fixture
def books(case):
    c = case
    c.sync.rollback()
    metadata = c.table.metadata
    countries = Table("countries", metadata, Column("id", Uuid, primary_key=True),
                      Column("is_active", Boolean), Column("code", String(2)),
                      Column("name", String), Column("name_uk", String))
    cities = Table("cities", metadata, Column("id", Uuid, primary_key=True),
                   Column("country_id", Uuid), Column("is_active", Boolean),
                   Column("name", String), Column("name_uk", String), Column("metadata", JSON))
    currencies = Table("currencies", metadata, Column("code", String(3), primary_key=True),
                       Column("is_active", Boolean))
    table = ConstructionPriceBook.__table__.to_metadata(metadata)
    for column in (table.c.created_at, table.c.updated_at):
        column.type = LocalUTC()
        column.server_default = DefaultClause(text("'2026-01-01 00:00:00.000000'"))
    for constraint in tuple(table.constraints):
        if constraint.name in {
            "ck_price_books_name", "ck_price_books_currency",
            "ck_price_books_region_name", "ck_price_books_valid_dates",
        }:
            table.constraints.remove(constraint)
    metadata.create_all(c.sync.get_bind(), tables=[countries, cities, currencies, table])
    c.country, c.city, c.inactive_country = uuid4(), uuid4(), uuid4()
    c.sync.execute(insert(countries), [
        {"id": c.country, "is_active": True, "name": "Portugal", "name_uk": "Португалія"},
        {"id": c.inactive_country, "is_active": False, "name": "Inactive", "name_uk": None},
    ])
    c.sync.execute(insert(cities), {
        "id": c.city, "country_id": c.country, "is_active": True,
        "name": "Lisboa", "name_uk": None, "metadata": {"localized_names": {"uk": "Лісабон"}},
    })
    c.sync.execute(insert(currencies), [
        {"code": "EUR", "is_active": True}, {"code": "USD", "is_active": False},
    ])
    c.sync.commit()
    c.session.get_transaction = c.sync.get_transaction
    repository = ConstructionPriceBookRepository(c.session)
    repository.table = c.books = table
    c.book_service = ConstructionPriceBookService(
        session=c.session, repository=repository, references=PriceBookReferenceRepository(LocalSession(c.sync)),
        access_repository=c.access, event_repository=c.events, serialization=c.serialization,
        now_provider=lambda: c.now,
    )
    return c


def begin(c):
    if not c.sync.in_transaction():
        c.sync.begin()


async def create(c, **overrides):
    begin(c)
    fields = dict(name="Lisbon prices", currency="EUR", country_id=c.country,
                  valid_from=date(2027, 1, 1), valid_until=date(2027, 12, 31), active=True)
    return (await c.book_service.create_book(
        actor=c.actor, fields=fields | overrides, trace_id="book-create",
    )).book


@pytest.mark.asyncio
@pytest.mark.parametrize("geography", ["country", "region", "city"])
async def test_geography_and_audited_create(books, geography):
    c = books
    location = {}
    if geography == "region":
        location = {"region_name": "Lisbon"}
    elif geography == "city":
        location = {"country_id": None, "city_id": c.city}
    book = await create(c, **location)
    assert book.tenant_id == c.tenant and book.row_version == 1 and book.created_by == c.user
    assert book.country_id == (None if geography == "city" else c.country)
    assert book.city_id == location.get("city_id") and book.region_name == location.get("region_name")
    audit = c.sync.execute(select(c.audits)).mappings().one()
    assert (audit["entity_id"], audit["event_type"], audit["trace_id"]) == (
        book.id, "construction_price_book_created", "book-create",
    )
    assert {"field": "valid_from", "old_value": None, "new_value": "2027-01-01"} in audit["payload"]["changes"]
    assert await c.book_service.get_book(actor=c.actor, book_id=book.id) == book


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["currency", "country", "city", "dates", "mixed_geography"])
async def test_validation_performs_no_write(books, invalid):
    c = books
    overrides = {
        "currency": {"currency": "USD"},
        "country": {"country_id": c.inactive_country},
        "city": {"country_id": None, "city_id": uuid4()},
        "dates": {"valid_until": date(2026, 12, 31)},
        "mixed_geography": {"city_id": c.city},
    }
    with pytest.raises(PriceBookValidationError):
        await create(c, **overrides[invalid])
    assert c.sync.execute(select(c.books)).all() == c.sync.execute(select(c.audits)).all() == []


@pytest.mark.asyncio
async def test_update_and_current_or_stale_noop(books):
    c = books
    book = await create(c)
    patch = dict(actor=c.actor, book_id=book.id, fields={"valid_until": date(2027, 9, 30)})
    begin(c)
    result = await c.book_service.update_book(**patch, expected_row_version=1, trace_id="book-edit")
    assert result.changed and result.book.row_version == 2 and result.book.currency == "EUR"
    begin(c)
    result = await c.book_service.update_book(**patch, expected_row_version=2)
    assert not result.changed and result.book.row_version == 2
    begin(c)
    with pytest.raises(ConstructionRowVersionConflictError):
        await c.book_service.update_book(**patch, expected_row_version=1)
    audits = c.sync.execute(select(c.audits)).mappings().all()
    assert len(audits) == 2
    edited = next(audit for audit in audits if audit["trace_id"] == "book-edit")
    assert edited["payload"]["changes"] == [
        {"field": "valid_until", "old_value": "2027-12-31", "new_value": "2027-09-30"},
    ]


@pytest.mark.asyncio
async def test_foreign_book_is_absent_from_get_and_list(books):
    c = books
    foreign_book = await create(c)
    visible = await create(c, name="Visible")
    c.sync.execute(c.books.update().where(c.books.c.id == foreign_book.id).values(tenant_id=c.foreign))
    c.sync.commit()
    begin(c)
    with pytest.raises(PriceBookNotFoundError):
        await c.book_service.get_book(actor=c.actor, book_id=foreign_book.id)
    begin(c)
    page = await c.book_service.list_books(actor=c.actor, limit=1)
    assert page.items == (visible,) and page.next_after_id is None


@pytest.mark.asyncio
async def test_membership_revocation_after_audit_rolls_back_both_rows(books):
    c = books
    c.after_audit = lambda: setattr(c, "membership", False)
    with pytest.raises(ConstructionPermissionDeniedError):
        await create(c)
    assert c.sync.execute(select(c.books)).all() == c.sync.execute(select(c.audits)).all() == []
