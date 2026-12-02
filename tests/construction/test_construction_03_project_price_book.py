"""CON-030A selection, project scope, and audit in local transactions."""
from uuid import uuid4

import pytest
from sqlalchemy import Column, ForeignKeyConstraint, Integer, String, Table, Uuid, insert, select

from database.models import ConstructionProject
from database.repositories.construction.construction_project_price_book import ConstructionProjectPriceBookRepository
from services.construction.construction_foundation import ConstructionProjectTerminalError, ConstructionRowVersionConflictError
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_price_books import PriceBookNotFoundError, PriceBookOperationError, PriceBookValidationError
from services.construction.construction_project_price_book import ConstructionProjectPriceBookService
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books, create as create_book


@pytest.fixture
def selection_case(books):
    c = books
    c.projects = Table(
        "construction_projects", c.books.metadata,
        Column("id", Uuid, primary_key=True),
        Column("tenant_id", Uuid, nullable=False),
        Column("client_id", Uuid),
        Column("status", String, nullable=False),
        Column("deleted_at", LocalUTC()),
        Column("currency", String(3)),
        Column("country_code", String(2)),
        Column("region", String),
        Column("city", String),
        Column("price_book_id", Uuid),
        Column("row_version", Integer, nullable=False),
        Column("updated_at", LocalUTC(), nullable=False),
        ForeignKeyConstraint(["tenant_id", "price_book_id"], ["price_books.tenant_id", "price_books.id"], ondelete="RESTRICT"),
    )
    c.projects.create(c.sync.get_bind())
    c.project_id, c.client_id = uuid4(), uuid4()
    c.sync.execute(insert(c.projects), {
        "id": c.project_id, "tenant_id": c.tenant, "client_id": c.client_id,
        "status": "active", "currency": "EUR", "row_version": 1, "updated_at": c.now,
    })
    c.sync.commit()
    repository = ConstructionProjectPriceBookRepository(c.session)
    repository.projects, repository.books = c.projects, c.books
    c.selection = ConstructionProjectPriceBookService(
        session=c.session, repository=repository, access_repository=c.access, event_repository=c.events,
        serialization=c.serialization, now_provider=lambda: c.now,
    )
    return c


async def select_book(c, book_id, *, version=1, manage_transaction=True):
    begin(c)
    return await c.selection.select_price_book(
        actor=c.actor, project_id=c.project_id, price_book_id=book_id, expected_row_version=version,
        trace_id="select-project-price-book", manage_transaction=manage_transaction,
    )


def selection_events(c):
    return c.sync.execute(select(c.audits).where(c.audits.c.event_type == "construction_project_updated")).mappings().all()


def test_project_model_matches_reviewed_selection_storage():
    table = ConstructionProject.__table__
    column = table.c.price_book_id
    assert column.nullable and column.default is None and column.server_default is None
    fk = next(fk for fk in table.foreign_key_constraints if fk.name == "fk_construction_projects_tenant_price_book")
    assert fk.column_keys == ["tenant_id", "price_book_id"] and fk.ondelete == "RESTRICT"
    assert [part.target_fullname for part in fk.elements] == ["price_books.tenant_id", "price_books.id"]


@pytest.mark.asyncio
async def test_explicit_selection_preserves_scope_currency_and_audit(selection_case):
    c = selection_case
    first = await create_book(c)
    second = await create_book(c, name="Second book")
    c.grant.role = "ADMIN"
    c.grant.scope_type, c.grant.scope_id = "project", c.project_id
    begin(c)
    assert (await c.selection.get_selection(actor=c.actor, project_id=c.project_id)).price_book_id is None
    commits = c.session.commits
    chosen = await select_book(c, first.id)
    assert chosen.changed and chosen.project.price_book_id == first.id and chosen.project.row_version == 2
    assert chosen.project.currency == "EUR" and c.session.commits == commits + 1
    assert not (await select_book(c, first.id, version=2)).changed
    with pytest.raises(ConstructionRowVersionConflictError):
        await select_book(c, first.id)
    updated = await select_book(c, second.id, version=2)
    assert updated.project.price_book_id == second.id and updated.project.row_version == 3

    by_old = {
        event["payload"]["changes"][0]["old_value"]: event for event in selection_events(c)
    }
    assert len(by_old) == 2
    assert by_old[None]["payload"]["changes"] == [
        {"field": "price_book_id", "old_value": None, "new_value": str(first.id)},
    ]
    assert by_old[str(first.id)]["payload"]["changes"][0]["new_value"] == str(second.id)
    assert all(
        event["trace_id"] == "select-project-price-book" and event["entity_id"] == c.project_id
        and event["payload"]["related_client_id"] == str(c.client_id)
        for event in by_old.values()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["foreign_book", "inactive_book", "currency", "other_project_scope", "terminal"])
async def test_unavailable_selection_never_writes(selection_case, scenario):
    c = selection_case
    book = await create_book(c, active=scenario != "inactive_book")
    if scenario == "foreign_book":
        c.sync.execute(c.books.update().where(c.books.c.id == book.id).values(tenant_id=c.foreign))
    if scenario == "currency":
        c.sync.execute(c.projects.update().values(currency="USD"))
    if scenario == "terminal":
        c.sync.execute(c.projects.update().values(status="completed"))
    if scenario == "other_project_scope":
        c.grant.scope_type, c.grant.scope_id = "project", uuid4()
    c.sync.commit()

    expected = {
        "foreign_book": PriceBookNotFoundError,
        "inactive_book": PriceBookValidationError,
        "currency": PriceBookValidationError,
        "other_project_scope": ConstructionScopeDeniedError,
        "terminal": ConstructionProjectTerminalError,
    }[scenario]
    with pytest.raises(expected):
        await select_book(c, book.id)
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() is None
    assert c.sync.execute(select(c.projects.c.row_version)).scalar_one() == 1
    assert selection_events(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["audit_failure", "membership_revoked", "caller_rollback"])
async def test_selection_and_audit_are_atomic(selection_case, scenario):
    c = selection_case
    book = await create_book(c)
    commits = c.session.commits
    if scenario == "caller_rollback":
        selected = await select_book(c, book.id, manage_transaction=False)
        assert selected.changed and len(selection_events(c)) == 1
        await c.session.rollback()
    else:
        c.fail_audit = scenario == "audit_failure"
        if scenario == "membership_revoked":
            c.after_audit = lambda: setattr(c, "membership", False)
        expected = PriceBookOperationError if c.fail_audit else ConstructionPermissionDeniedError
        with pytest.raises(expected):
            await select_book(c, book.id)
    assert c.session.commits == commits
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() is None
    assert selection_events(c) == []
