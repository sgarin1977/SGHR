"""CON-030A through the existing project HTTP routes with local selection writes."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import Depends
import httpx
import pytest
from sqlalchemy import select

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service, get_tenant_suite_access_service,
)
from api.routes import construction_project_patch as patch_routes
from api.routes import construction_project_read as read_routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from services.construction.construction_project_read import ConstructionProjectReadService
from test_construction_02_tax_profiles import case
from test_construction_03_price_books import begin, books, create as create_book
from test_construction_03_project_price_book import selection_case, selection_events


@pytest.fixture
def project_price_http(selection_case, monkeypatch):
    c = selection_case

    async def scoped_session():
        begin(c)
        try:
            yield c.session
        finally:
            if c.sync.in_transaction():
                c.sync.rollback()

    async def context(session=Depends(get_construction_scoped_session)):
        assert session is c.session
        return await c.selection.resolver.resolve(actor=c.actor)

    async def read_project(*, tenant_id, project_id):
        row = await c.selection.repository.get_project(tenant_id=tenant_id, project_id=project_id)
        if row is None:
            return None
        return SimpleNamespace(
            **row, name="Project", responsible_user_id=None, comment=None, address_raw="Address",
            address_formatted=None, country_code="PT", region=None, city=None, postal_code=None,
            latitude=None, longitude=None, address_provider=None, provider_place_id=None,
            address_verification_status="pending", created_by=c.user, created_at=c.now, deleted_at=None,
        )

    reader = ConstructionProjectReadService(repository=SimpleNamespace(session=c.session, get_active_project=read_project))
    original_patch = AsyncMock(side_effect=AssertionError("Selection must use the pricing service."))
    c.app = create_app()
    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: scoped_session,
        get_construction_access_context: context,
        patch_routes.get_project_patch_service: lambda: SimpleNamespace(session=c.session, patch_project=original_patch),
        read_routes.get_project_read_service: lambda: reader,
        get_api_request_rate_limit_service: lambda: SimpleNamespace(ensure_authenticated_user_allowed=AsyncMock()),
        get_tenant_suite_access_service: lambda: SimpleNamespace(require_enabled=AsyncMock()),
        get_tenant_module_access_service: lambda: SimpleNamespace(require_enabled=AsyncMock()),
    })
    monkeypatch.setattr(patch_routes, "build_project_price_book_service", lambda *, session: c.selection)
    return c


async def call(c, method, body=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False), base_url="https://testserver",
    ) as client:
        return await client.request(
            method, f"/api/v1/construction/projects/{c.project_id}", json=body,
            headers={"X-Request-ID": "price-book-selection-http"},
        )


@pytest.mark.asyncio
async def test_existing_project_routes_save_and_read_the_explicit_selection(project_price_http):
    c = project_price_http
    book = await create_book(c)
    first = await call(c, "GET")
    assert first.status_code == 200 and first.json()["data"]["price_book_id"] is None
    body = {"price_book_id": str(book.id), "expected_row_version": 1}
    changed = await call(c, "PATCH", body)
    assert changed.status_code == 200, changed.text
    receipt = changed.json()["data"]
    assert datetime.fromisoformat(receipt["updated_at"]) == c.now
    assert set(receipt) == {"id", "price_book_id", "row_version", "updated_at"}
    assert (receipt["id"], receipt["price_book_id"], receipt["row_version"]) == (str(c.project_id), str(book.id), 2)
    current = await call(c, "GET")
    assert current.status_code == 200, current.text
    assert current.json()["data"]["price_book_id"] == str(book.id)
    assert current.headers["cache-control"] == "private, no-store"
    stale = await call(c, "PATCH", body)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
    noop = await call(c, "PATCH", body | {"expected_row_version": 2})
    assert noop.status_code == 200 and noop.json()["data"] == changed.json()["data"]
    assert len(selection_events(c)) == 1
    c.sync.rollback()

    c.grant.role = "SURVEYOR"
    c.grant.scope_type, c.grant.scope_id = "project", c.project_id
    hidden = await call(c, "GET")
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["data"]["price_book_id"] is None
    assert str(book.id) not in hidden.text


@pytest.mark.asyncio
async def test_price_selection_requires_pricing_edit_and_an_explicit_uuid(project_price_http):
    c = project_price_http
    book = await create_book(c)
    body = {"price_book_id": str(book.id), "expected_row_version": 1}
    for invalid in (body | {"price_book_id": None}, body | {"name": "Mixed patch"}):
        denied = await call(c, "PATCH", invalid)
        assert denied.status_code == 422, denied.text
    missing = await call(c, "PATCH", body | {"price_book_id": str(uuid4())})
    assert missing.status_code == 404, missing.text
    c.grant.role = "PROJECT_MANAGER"
    c.grant.scope_type, c.grant.scope_id = "project", c.project_id
    denied = await call(c, "PATCH", body)
    assert denied.status_code == 403, denied.text
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() is None
    assert selection_events(c) == []
