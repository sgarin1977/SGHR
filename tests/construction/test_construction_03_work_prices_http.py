"""CON-025 HTTP test coverage with local price and receipt transactions."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from cryptography.fernet import Fernet
from fastapi import Depends
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import registry

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service,
    get_tenant_suite_access_service,
)
from api.routes import construction_work_prices as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from database.models import ApiIdempotencyRecord
from services.api_idempotency import ApiIdempotencyResponseCodec, ApiIdempotencyService
from services.construction.construction_work_price_workflow import ConstructionWorkPriceWorkflow
from test_construction_02_tax_profile_workflow import LocalRecords
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books
from test_construction_03_work_prices import audits, create_book, work_prices


@pytest.fixture
def prices_http(work_prices):
    c = work_prices
    c.receipts = ApiIdempotencyRecord.__table__.to_metadata(c.table.metadata)
    for name in ("created_at", "completed_at", "expires_at"):
        c.receipts.c[name].type = LocalUTC()
    c.receipts.create(c.sync.get_bind())
    mapper = registry()
    record = type("LocalWorkPriceReceipt", (), {})
    mapper.map_imperatively(record, c.receipts)
    c.order, c.fail_complete = [], None
    c.session.flush = AsyncMock(side_effect=c.sync.flush)
    workflow = ConstructionWorkPriceWorkflow(
        session=c.session, service=c.price_service,
        idempotency_service=ApiIdempotencyService(
            repository=LocalRecords(c, record, c.receipts),
            response_codec=ApiIdempotencyResponseCodec(encryption_key=Fernet.generate_key().decode("ascii")),
        ),
    )

    async def session():
        begin(c)
        try:
            yield c.session
        finally:
            if c.sync.in_transaction():
                c.sync.rollback()

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.price_service.resolver.resolve(actor=c.actor)

    c.app = create_app()
    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_work_price_service: lambda: c.price_service,
        routes.get_work_price_workflow: lambda: workflow,
        get_api_request_rate_limit_service: lambda: SimpleNamespace(ensure_authenticated_user_allowed=AsyncMock()),
        get_tenant_suite_access_service: lambda: SimpleNamespace(require_enabled=AsyncMock()),
        get_tenant_module_access_service: lambda: SimpleNamespace(require_enabled=AsyncMock()),
    })
    try:
        yield c
    finally:
        c.sync.close()
        mapper.dispose()


async def call(c, method, book, *, price_id=None, body=None, key=None, params=None):
    path = f"/api/v1/construction/settings/price-books/{book.id}/work-prices"
    if price_id is not None:
        path += f"/{price_id}"
    headers = {"X-Request-ID": "work-prices-http"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(method, path, headers=headers, json=body, params=params)


def body(c, amount):
    return {"organization_work_item_id": str(c.item), "base_sell_price": amount}


@pytest.mark.asyncio
async def test_exact_amount_replay_duplicate_conflict_and_version(prices_http):
    c = prices_http
    book = await create_book(c)
    amount = "1234.123456789012345678900"
    created = await call(c, "POST", book, body=body(c, amount), key="create")
    assert created.status_code == 201, created.text
    original = created.json()["data"]
    assert original["base_sell_price"] == amount and original["currency"] == "EUR"
    price_id = original["id"]
    patch = {"base_sell_price": "0.00", "expected_row_version": 1}
    updated = await call(c, "PATCH", book, price_id=price_id, body=patch, key="update")
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"] == original | {"row_version": 2, "base_sell_price": "0.00"}
    replay = await call(c, "POST", book, body=body(c, amount.rstrip("0")), key="create")
    assert replay.status_code == 201, replay.text
    assert replay.json()["data"] == original
    replay_edit = await call(c, "PATCH", book, price_id=price_id, body=patch, key="update")
    assert replay_edit.json()["data"] == updated.json()["data"]
    duplicate = await call(c, "POST", book, body=body(c, "200"), key="different-key")
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "WORK_PRICE_ALREADY_EXISTS"
    conflict = await call(c, "POST", book, body=body(c, "200"), key="create")
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    stale = await call(c, "PATCH", book, price_id=price_id, body=patch, key="stale")
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
    assert c.order.count("complete") == 2
    assert len(audits(c)) == len(c.sync.execute(select(c.receipts)).all()) == 2


@pytest.mark.asyncio
async def test_read_is_scoped_to_book_and_live_membership(prices_http):
    c = prices_http
    book = await create_book(c)
    other = await create_book(c, name="Other")
    created = await call(c, "POST", book, body=body(c, "45.00"), key="read-price")
    assert created.status_code == 201, created.text
    price_id = created.json()["data"]["id"]
    listed = await call(c, "GET", book)
    assert listed.status_code == 200 and listed.headers["cache-control"] == "private, no-store"
    assert [row["id"] for row in listed.json()["data"]] == [price_id]
    assert listed.json()["data"][0]["base_sell_price"] == "45.00"
    detail = await call(c, "GET", book, price_id=price_id)
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"] == listed.json()["data"][0]
    hidden = await call(c, "GET", other, price_id=price_id)
    assert hidden.status_code == 404, hidden.text
    cursor = routes.cursor_for(c.actor, book.id, UUID(price_id))
    invalid = await call(c, "GET", other, params={"cursor": cursor})
    assert invalid.status_code == 422, invalid.text
    c.membership = False
    assert (await call(c, "GET", book)).status_code == 403
    assert (await call(c, "POST", book, body=body(c, "45"), key="read-price")).status_code == 403


@pytest.mark.asyncio
async def test_required_key_numeric_string_and_rollback(prices_http):
    c = prices_http
    book = await create_book(c)
    assert (await call(c, "POST", book, body=body(c, "30"))).status_code == 422
    assert (await call(c, "POST", book, body=body(c, 30.25), key="numeric")).status_code == 422
    assert c.order == []
    c.fail_complete = "error"
    failed = await call(c, "POST", book, body=body(c, "30"), key="retry")
    assert failed.status_code == 500, failed.text
    assert c.order.count("complete") == 1
    assert c.sync.execute(select(c.prices)).all() == c.sync.execute(select(c.receipts)).all() == audits(c) == []
    c.fail_complete = None
    retried = await call(c, "POST", book, body=body(c, "30"), key="retry")
    assert retried.status_code == 201, retried.text


@pytest.mark.asyncio
async def test_cost_and_cost_plus_patch_share_the_existing_idempotency_scope(prices_http):
    c = prices_http
    book = await create_book(c)
    created = await call(c, "POST", book, body=body(c, "14"), key="create-priced-work")
    assert created.status_code == 201, created.text
    price_id = created.json()["data"]["id"]

    cost_patch = {"expected_row_version": 1, "internal_cost_unit": "8.125", "expected_currency": "EUR"}
    wrong = await call(c, "PATCH", book, price_id=price_id, body=cost_patch | {"expected_currency": "USD"}, key="wrong-cost")
    assert wrong.status_code == 409, wrong.text
    assert wrong.json()["error"]["code"] == "PRICE_BOOK_CURRENCY_CHANGED"
    fixed = await call(c, "PATCH", book, price_id=price_id, body=cost_patch, key="cost")
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["data"]["base_sell_price"] == "14"
    assert fixed.json()["data"]["row_version"] == 2
    assert "internal_cost_unit" not in fixed.json()["data"]

    cost_plus = {
        "expected_row_version": 2, "pricing_model": "COST_PLUS",
        "internal_cost_unit": "9.5", "markup_percent": "150.00",
    }
    different = await call(c, "PATCH", book, price_id=price_id, body=cost_plus, key="cost")
    assert different.status_code == 409, different.text
    assert different.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    result = await call(c, "PATCH", book, price_id=price_id, body=cost_plus, key="plus")
    assert result.status_code == 200, result.text
    assert result.json()["data"]["row_version"] == 3
    assert result.json()["data"]["base_sell_price"].rstrip("0") == "23.75"
    replay = await call(
        c, "PATCH", book, price_id=price_id,
        body=cost_plus | {"markup_percent": "150"}, key="plus",
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == result.json()["data"]

    plain = await call(c, "GET", book, price_id=price_id)
    assert plain.status_code == 200 and "cost" not in plain.json()["meta"]
    detail = await call(c, "GET", book, price_id=price_id, params={"include_cost": "true"})
    assert detail.status_code == 200, detail.text
    assert detail.json()["meta"]["cost"] == {
        "pricing_model": "COST_PLUS", "internal_cost_unit": "9.5", "markup_percent": "150.00",
    }
    assert len(audits(c)) == len(c.sync.execute(select(c.receipts)).all()) == 3

    c.membership = False
    assert (await call(c, "PATCH", book, price_id=price_id, body=cost_plus, key="plus")).status_code == 403
    assert (await call(c, "GET", book, price_id=price_id, params={"include_cost": "true"})).status_code == 403


@pytest.mark.asyncio
async def test_create_cost_plus_in_one_revision_and_audit(prices_http):
    c = prices_http
    book = await create_book(c)
    payload = {
        "organization_work_item_id": str(c.item), "pricing_model": "COST_PLUS",
        "internal_cost_unit": "9.5", "markup_percent": "150.00",
    }

    mixed = await call(c, "POST", book, body=payload | {"base_sell_price": "18"}, key="price")
    assert mixed.status_code == 422, mixed.text

    created = await call(c, "POST", book, body=payload, key="price")
    assert created.status_code == 201, created.text
    result = created.json()["data"]
    assert result["row_version"] == 1
    assert result["base_sell_price"].rstrip("0") == "23.75"

    replay = await call(c, "POST", book, body=payload | {"markup_percent": "150"}, key="price")
    assert replay.status_code == 201 and replay.json()["data"] == result, replay.text
    fixed = await call(c, "POST", book, body=body(c, "23.75"), key="price")
    assert fixed.status_code == 409 and fixed.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED", fixed.text

    detail = await call(c, "GET", book, price_id=result["id"], params={"include_cost": "true"})
    assert detail.status_code == 200, detail.text
    assert detail.json()["meta"]["cost"] == {
        "pricing_model": "COST_PLUS", "internal_cost_unit": "9.5", "markup_percent": "150.00",
    }
    events = audits(c)
    assert len(events) == len(c.sync.execute(select(c.receipts)).all()) == 1
    assert events[0]["event_type"] == "construction_work_price_created"
    assert {change["field"] for change in events[0]["payload"]["changes"]} == {
        "pricing_model", "internal_cost_unit", "markup_percent", "base_sell_price",
    }


@pytest.mark.asyncio
async def test_switch_back_to_fixed_is_explicit_even_when_sale_amount_is_unchanged(prices_http):
    c = prices_http
    book = await create_book(c)
    created = await call(c, "POST", book, key="plus-create", body={
        "organization_work_item_id": str(c.item), "pricing_model": "COST_PLUS",
        "internal_cost_unit": "9.5", "markup_percent": "150",
    })
    assert created.status_code == 201, created.text
    price_id = created.json()["data"]["id"]

    sale = {"base_sell_price": "23.75", "expected_row_version": 1}
    implicit = await call(c, "PATCH", book, price_id=price_id, body=sale, key="fixed")
    assert implicit.status_code == 422, implicit.text

    switch = sale | {"pricing_model": "FIXED_SELL_PRICE"}
    fixed = await call(c, "PATCH", book, price_id=price_id, body=switch, key="fixed")
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["data"]["row_version"] == 2
    replay = await call(c, "PATCH", book, price_id=price_id, body=switch, key="fixed")
    assert replay.status_code == 200 and replay.json()["data"] == fixed.json()["data"], replay.text

    detail = await call(c, "GET", book, price_id=price_id, params={"include_cost": "true"})
    assert detail.status_code == 200, detail.text
    assert detail.json()["meta"]["cost"] == {
        "pricing_model": "FIXED_SELL_PRICE", "internal_cost_unit": "9.5", "markup_percent": None,
    }
    events = audits(c)
    assert len(events) == 2
    assert [change["field"] for change in events[-1]["payload"]["changes"]] == ["pricing_model", "markup_percent"]

    updated = await call(c, "PATCH", book, price_id=price_id, key="fixed-next", body={
        "base_sell_price": "18", "expected_row_version": 2,
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["base_sell_price"] == "18"
    assert updated.json()["data"]["row_version"] == 3


@pytest.mark.asyncio
async def test_fixed_price_write_checks_reviewed_currency_and_preserves_replay(prices_http):
    c = prices_http
    book = await create_book(c)
    fixed = body(c, "45.00")
    mismatched = await call(c, "POST", book, body=fixed | {"expected_currency": "USD"}, key="wrong-currency")
    assert mismatched.status_code == 409, mismatched.text
    assert mismatched.json()["error"]["code"] == "PRICE_BOOK_CURRENCY_CHANGED"
    assert c.sync.execute(select(c.prices)).all() == audits(c) == []
    assert c.sync.execute(select(c.receipts)).all() == []

    confirmed = fixed | {"expected_currency": "EUR"}
    created = await call(c, "POST", book, body=confirmed, key="confirmed-currency")
    assert created.status_code == 201, created.text
    price_id = created.json()["data"]["id"]
    c.sync.execute(c.books.update().where(c.books.c.id == book.id).values(currency="USD"))
    c.sync.commit()

    replay = await call(c, "POST", book, body=confirmed, key="confirmed-currency")
    assert replay.status_code == 201, replay.text
    assert replay.json()["data"] == created.json()["data"]
    different = await call(c, "POST", book, body=confirmed | {"expected_currency": "USD"}, key="confirmed-currency")
    assert different.status_code == 409, different.text
    assert different.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    stale = await call(c, "PATCH", book, price_id=price_id, key="stale-currency", body={
        "expected_row_version": 1, "base_sell_price": "50.00", "expected_currency": "EUR",
    })
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "PRICE_BOOK_CURRENCY_CHANGED"
    unchanged = await call(c, "GET", book, price_id=price_id)
    assert unchanged.json()["data"]["base_sell_price"] == "45.00"
    assert unchanged.json()["data"]["row_version"] == 1
    assert len(audits(c)) == len(c.sync.execute(select(c.receipts)).all()) == 1

    updated = await call(c, "PATCH", book, price_id=price_id, key="reviewed-again", body={
        "expected_row_version": 1, "base_sell_price": "50.00", "expected_currency": "USD",
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["currency"] == "USD"
    assert updated.json()["data"]["base_sell_price"] == "50.00"
    assert updated.json()["data"]["row_version"] == 2
