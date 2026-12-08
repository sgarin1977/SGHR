"""CON-024 HTTP contract and real local write/receipt atomicity."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import registry

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service,
    get_tenant_suite_access_service,
)
from api.routes import construction_price_books as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from database.models import ApiIdempotencyRecord
from services.api_idempotency import ApiIdempotencyResponseCodec, ApiIdempotencyService
from services.construction.construction_price_book_workflow import ConstructionPriceBookWorkflow
from test_construction_02_tax_profile_workflow import LocalRecords
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books

PATH = "/api/v1/construction/settings/price-books"


@pytest.fixture
def books_http(books):
    c = books
    c.receipts = ApiIdempotencyRecord.__table__.to_metadata(c.table.metadata)
    for name in ("created_at", "completed_at", "expires_at"):
        c.receipts.c[name].type = LocalUTC()
    c.receipts.create(c.sync.get_bind())
    mapper = registry()
    record = type("LocalPriceBookReceipt", (), {})
    mapper.map_imperatively(record, c.receipts)
    c.order, c.fail_complete = [], None
    c.session.flush = AsyncMock(side_effect=c.sync.flush)
    c.workflow = ConstructionPriceBookWorkflow(
        session=c.session, service=c.book_service,
        idempotency_service=ApiIdempotencyService(
            repository=LocalRecords(c, record, c.receipts),
            response_codec=ApiIdempotencyResponseCodec(encryption_key=Fernet.generate_key().decode("ascii")),
        ),
    )
    c.app = create_app()
    c.suite = SimpleNamespace(require_enabled=AsyncMock())
    c.core = SimpleNamespace(require_enabled=AsyncMock())
    c.rates = SimpleNamespace(ensure_authenticated_user_allowed=AsyncMock())

    async def session():
        begin(c)
        try:
            yield c.session
        finally:
            if c.sync.in_transaction():
                c.sync.rollback()

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.book_service.resolver.resolve(actor=c.actor)

    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_price_book_service: lambda: c.book_service,
        routes.get_price_book_workflow: lambda: c.workflow,
        get_api_request_rate_limit_service: lambda: c.rates,
        get_tenant_suite_access_service: lambda: c.suite,
        get_tenant_module_access_service: lambda: c.core,
    })
    c.body = dict(
        name="Lisbon 2027", currency="EUR", country_id=str(c.country),
        valid_from="2027-01-01", valid_until="2027-12-31", active=True,
    )
    try:
        yield c
    finally:
        c.sync.close()
        mapper.dispose()


async def call(c, method, path="", *, body=None, key=None, params=None):
    headers = {"X-Request-ID": "price-books-http"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(method, PATH + path, headers=headers, json=body, params=params)


@pytest.mark.asyncio
async def test_create_exact_dates_edit_and_replay(books_http):
    c = books_http
    created = await call(c, "POST", body=c.body, key="create")
    assert created.status_code == 201, created.text
    original = created.json()["data"]
    assert original["valid_from"] == "2027-01-01"
    assert original["row_version"] == 1 and original["changed"] is True
    path = "/" + original["id"]
    edit = {"expected_row_version": 1, "valid_until": "2027-06-30"}
    edited = await call(c, "PATCH", path, body=edit, key="edit")
    assert edited.status_code == 200, edited.text
    expected = original | {"row_version": 2, "valid_until": "2027-06-30"}
    assert edited.json()["data"] == expected
    assert (await call(c, "POST", body=c.body, key="create")).json()["data"] == original
    assert (await call(c, "PATCH", path, body=edit, key="edit")).json()["data"] == expected
    assert c.order.count("complete") == 2
    assert len(c.sync.execute(select(c.audits)).all()) == len(c.sync.execute(select(c.receipts)).all()) == 2
    conflict = await call(c, "POST", body=c.body | {"active": False}, key="create")
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    stale = await call(c, "PATCH", path, body=edit, key="stale")
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"


@pytest.mark.asyncio
async def test_list_detail_and_tenant_boundary(books_http):
    c = books_http
    ids = []
    for key in ("one", "two"):
        created = await call(c, "POST", body=c.body | {"name": key}, key=key)
        assert created.status_code == 201, created.text
        ids.append(created.json()["data"]["id"])
    first = await call(c, "GET", params={"limit": 1})
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, no-store"
    start_id, end_id = sorted(ids)
    assert first.json()["data"][0]["id"] == start_id
    cursor = first.json()["meta"]["pagination"]["next_cursor"]
    second = await call(c, "GET", params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert second.json()["data"][0]["id"] == end_id
    assert second.json()["meta"]["pagination"]["next_cursor"] is None
    detail = await call(c, "GET", "/" + end_id)
    assert detail.status_code == 200, detail.text
    assert "tenant_id" not in detail.json()["data"]
    foreign_cursor = routes.cursor_for(SimpleNamespace(tenant_id=c.foreign, user_id=c.user), uuid4())
    assert (await call(c, "GET", params={"cursor": foreign_cursor})).status_code == 422
    c.sync.execute(c.books.update().where(c.books.c.id == UUID(end_id)).values(tenant_id=c.foreign))
    c.sync.commit()
    hidden = await call(c, "GET", "/" + end_id)
    missing = await call(c, "GET", "/" + str(uuid4()))
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()
    c.membership = False
    denied = await call(c, "POST", body=c.body | {"name": "one"}, key="one")
    assert denied.status_code == 403, denied.text


@pytest.mark.asyncio
async def test_required_key_strict_dates_and_rollback_after_receipt_flush(books_http):
    c = books_http
    assert (await call(c, "POST", body=c.body)).status_code == 422
    assert (await call(c, "POST", body=c.body | {"valid_from": 0}, key="date")).status_code == 422
    assert c.order == []
    c.fail_complete = "error"
    failed = await call(c, "POST", body=c.body, key="retry")
    assert failed.status_code == 500, failed.text
    assert failed.json()["error"]["code"] == "internal_error"
    assert c.order.count("complete") == 1
    for table in (c.books, c.audits, c.receipts):
        assert c.sync.execute(select(table)).all() == []
    c.fail_complete = None
    retried = await call(c, "POST", body=c.body, key="retry")
    assert retried.status_code == 201, retried.text


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["country", "region", "city"])
async def test_explicit_price_book_geography_uses_shared_names(books_http, scope):
    c = books_http
    c.actor.language_code = "uk"
    fields = {}
    if scope == "region":
        fields = {"region_name": "Лісабонський регіон"}
    elif scope == "city":
        fields = {"country_id": None, "city_id": str(c.city)}
    created = await call(c, "POST", body=c.body | fields, key="geography")
    assert created.status_code == 201, created.text
    path = "/" + created.json()["data"]["id"]

    original = await call(c, "GET", path)
    enriched = await call(c, "GET", path, params={"include_geography": "true"})
    assert enriched.status_code == 200, enriched.text
    assert original.json()["meta"] == {}
    assert enriched.json()["data"] == original.json()["data"]
    assert enriched.json()["meta"] == {"geography": {
        "country_id": str(c.country), "country_name": "Португалія",
        "city_id": str(c.city) if scope == "city" else None,
        "city_name": "Лісабон" if scope == "city" else None,
    }}
    c.sync.execute(c.books.update().values(tenant_id=c.foreign))
    c.sync.commit()
    hidden = await call(c, "GET", path, params={"include_geography": "true"})
    assert hidden.status_code == 404 and "data" not in hidden.json()


@pytest.mark.asyncio
async def test_price_book_place_options_read_active_shared_geography(books_http):
    c = books_http
    c.actor.language_code = "uk"
    country, city = (c.table.metadata.tables[name] for name in ("countries", "cities"))
    another_country = uuid4()
    c.sync.execute(country.insert().values(
        id=another_country, code="ES", name="Spain", name_uk="Іспанія", is_active=True,
    ))
    c.sync.execute(city.insert(), [
        {"id": uuid4(), "country_id": another_country, "name": "Lisboa", "name_uk": "Інше місто", "is_active": True},
        {"id": uuid4(), "country_id": c.country, "name": "Lisboa old", "name_uk": "Старий запис", "is_active": False},
        {"id": uuid4(), "country_id": c.inactive_country, "name": "Hidden", "name_uk": "Приховане", "is_active": True},
    ])
    c.sync.execute(country.update().where(country.c.id == c.country).values(code="PT"))
    c.sync.commit()

    plain = await call(c, "GET", params={"limit": 1})
    countries = await call(c, "GET", params={"limit": 1, "place_catalog": "countries"})
    assert countries.status_code == 200, countries.text
    body = countries.json()
    assert plain.json()["meta"] == {"pagination": {"next_cursor": None}}
    assert body["data"] == plain.json()["data"] == []
    assert body["meta"]["place_options"] == {
        "kind": "countries", "country_id": None, "items": [{"id": str(another_country), "name": "Іспанія"}],
        "next_page": 1,
    }
    second = await call(c, "GET", params={"limit": 1, "place_catalog": "countries", "page": 1})
    assert second.json()["meta"]["place_options"]["items"] == [{"id": str(c.country), "name": "Португалія"}]
    by_code = await call(c, "GET", params={"place_catalog": "countries", "q": "pt"})
    assert by_code.json()["meta"]["place_options"]["items"] == [{"id": str(c.country), "name": "Португалія"}]
    cities = await call(c, "GET", params={"place_catalog": "cities", "country_id": str(c.country), "q": "Lisboa"})
    assert cities.status_code == 200, cities.text
    assert cities.json()["meta"]["place_options"] == {
        "kind": "cities", "country_id": str(c.country), "items": [{"id": str(c.city), "name": "Лісабон"}],
        "next_page": None,
    }
    hidden = await call(c, "GET", params={"place_catalog": "cities", "country_id": str(c.inactive_country)})
    assert hidden.json()["meta"]["place_options"]["items"] == []
    for invalid in ({"q": "PT"}, {"place_catalog": "cities"}, {"place_catalog": "countries", "country_id": str(c.country)}):
        assert (await call(c, "GET", params=invalid)).status_code == 422
