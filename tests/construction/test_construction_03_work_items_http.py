"""CON-022 HTTP reads through the real service and local SQLite repository."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service,
    get_tenant_suite_access_service,
)
from api.routes import construction_organization_work_items as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from test_construction_03_work_items import case, create, work_items

PATH = "/api/v1/construction/settings/work-items"


@pytest.fixture
def work_items_http(work_items):
    c = work_items
    c.app = create_app()
    c.suite = SimpleNamespace(require_enabled=AsyncMock())
    c.core = SimpleNamespace(require_enabled=AsyncMock())
    c.rates = SimpleNamespace(ensure_authenticated_user_allowed=AsyncMock())

    async def session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.work_item_service.resolver.resolve(actor=c.actor)

    async def service(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return c.work_item_service

    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_work_item_service: service,
        get_api_request_rate_limit_service: lambda: c.rates,
        get_tenant_suite_access_service: lambda: c.suite,
        get_tenant_module_access_service: lambda: c.core,
    })
    return c


async def read(c, path="", params=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            PATH + path, params=params, headers={"X-Request-ID": "work-items-http"},
        )


@pytest.mark.asyncio
async def test_private_list_detail_and_cursor_through_public_routes(work_items_http):
    c = work_items_http
    left = await create(c)
    right = await create(c, name="Ґрунтування стін", active=False)
    expected = sorted((left, right), key=lambda item: item.id)
    commits = c.session.commits
    c.events.create_event.reset_mock()
    first = await read(c, params={"limit": 1})
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, no-store"
    body = first.json()
    assert body["request_id"] == "work-items-http"
    assert body["data"][0]["id"] == str(expected[0].id)
    cursor = body["meta"]["pagination"]["next_cursor"]
    second = await read(c, params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert second.json()["data"][0]["id"] == str(expected[1].id)
    assert second.json()["meta"]["pagination"]["next_cursor"] is None

    detail = await read(c, f"/{right.id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"] == {
        "id": str(right.id), "name": "Ґрунтування стін", "unit_code": "M2",
        "work_phase_code": "PAINT_FINISH", "source_language": "uk", "active": False, "row_version": 1,
    }
    assert c.rates.ensure_authenticated_user_allowed.await_count == 3
    assert c.suite.require_enabled.await_count == c.core.require_enabled.await_count == 3
    assert c.session.commits == commits
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_cursor_and_query_selectors_are_rejected(work_items_http):
    c = work_items_http
    cursor = routes.encode_cursor(uuid4(), actor=SimpleNamespace(tenant_id=c.foreign, user_id=c.user))
    for params in ({"cursor": cursor}, [("limit", "1"), ("limit", "2")], {"tenant_id": str(c.foreign)}):
        response = await read(c, params=params)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_foreign_and_missing_detail_return_same_error(work_items_http):
    c = work_items_http
    item = await create(c)
    c.sync.execute(c.work_items.update().where(c.work_items.c.id == item.id).values(tenant_id=c.foreign))
    c.sync.commit()
    foreign = await read(c, f"/{item.id}")
    missing = await read(c, f"/{uuid4()}")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()


@pytest.mark.asyncio
async def test_access_is_rechecked_and_internal_error_is_sanitized(work_items_http):
    c = work_items_http
    item = await create(c)
    c.membership = False
    forbidden = await read(c, f"/{item.id}")
    assert forbidden.status_code == 403, forbidden.text
    c.membership = True
    c.work_item_service.get_item = AsyncMock(side_effect=RuntimeError("private-storage-error"))
    failed = await read(c, f"/{item.id}")
    assert failed.status_code == 500
    assert "private-storage-error" not in failed.text


def test_openapi_has_registered_reads_with_exact_work_item_version(work_items_http):
    schema = work_items_http.app.openapi()
    assert "get" in schema["paths"][PATH]
    assert "get" in schema["paths"][PATH + "/{item_id}"]
    maximum = schema["components"]["schemas"]["WorkItemReadData"]["properties"]["row_version"]["maximum"]
    assert type(maximum) is int and maximum == (2**63) - 1
