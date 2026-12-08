"""Project price book suggestions through the existing GET route."""
from dataclasses import replace
from datetime import date

import httpx
import pytest
from sqlalchemy import select

from api import construction_project_price_book_recommendations as wire
from api.routes import construction_project_read as read_routes
from test_construction_02_tax_profiles import case
from test_construction_03_price_books import books, create as create_book
from test_construction_03_project_price_book import selection_case, selection_events
from test_construction_03_project_price_book_http import project_price_http
from test_construction_03_project_price_book_recommendations import recommendations


@pytest.fixture
def recommendation_http(project_price_http, recommendations, monkeypatch):
    c = project_price_http
    assert c is recommendations
    c.platform_opens = 0

    async def platform():
        c.platform_opens += 1
        yield c.selection.references.session

    def build(*, session, platform_session):
        assert session is c.session and platform_session is c.selection.references.session
        return c.selection

    monkeypatch.setattr(wire, "get_api_session", platform)
    monkeypatch.setattr(wire, "build_project_price_book_service", build)
    return c


async def get(c, params=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False), base_url="https://testserver",
    ) as client:
        return await client.get(f"/api/v1/construction/projects/{c.project_id}", params=params)


@pytest.mark.asyncio
async def test_recommendations_are_opt_in_and_preserve_explicit_selection(recommendation_http):
    c = recommendation_http
    start, end = date(2000, 1, 1), date(2100, 12, 31)
    book = await create_book(c, region_name="LISBOA", valid_from=start, valid_until=end)
    commits = c.session.commits

    plain = await get(c)
    assert plain.status_code == 200, plain.text
    assert set(plain.json()["meta"]) == {"capabilities"}
    assert c.platform_opens == 0
    response = await get(c, {wire.RECOMMENDATIONS_SELECTOR: "true"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert body["data"]["price_book_id"] is None
    suggestions = body["meta"]["price_book_recommendations"]
    assert start <= date.fromisoformat(suggestions["as_of"]) <= end
    assert suggestions["items"] == [{
        "id": str(book.id), "name": book.name, "currency": "EUR",
        "valid_from": start.isoformat(), "valid_until": end.isoformat(), "geographic_match": "REGION",
    }]
    assert c.platform_opens == 1 and c.session.commits == commits
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() is None and selection_events(c) == []


@pytest.mark.asyncio
async def test_recommendations_keep_selection_after_project_state_expires(recommendation_http, monkeypatch):
    c = recommendation_http
    book = await create_book(c, valid_from=date(2000, 1, 1), valid_until=date(2100, 12, 31))
    c.sync.execute(
        c.projects.update().where(c.projects.c.id == c.project_id).values(price_book_id=book.id)
    )
    c.sync.commit()

    reader = c.app.dependency_overrides[read_routes.get_project_read_service]()
    read_project, recommend = reader.get_project, c.selection.recommend
    project = None

    async def capture_project(**kwargs):
        nonlocal project
        project = await read_project(**kwargs)
        return project

    async def expire_project(**kwargs):
        result = await recommend(**kwargs)
        # The ORM field is unavailable after the recommendation authorization refresh.
        del project.price_book_id
        return result

    monkeypatch.setattr(reader, "get_project", capture_project)
    monkeypatch.setattr(c.selection, "recommend", expire_project)
    response = await get(c, {wire.RECOMMENDATIONS_SELECTOR: "true"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["price_book_id"] == str(book.id)


@pytest.mark.asyncio
async def test_recommendations_validate_selector_authority_and_version(recommendation_http, monkeypatch):
    c = recommendation_http
    selector = wire.RECOMMENDATIONS_SELECTOR
    unusable = await get(c, {selector: "yes"})
    assert unusable.status_code == 422, unusable.text
    repeated = await get(c, [(selector, "true"), (selector, "false")])
    assert repeated.status_code == 422, repeated.text
    assert c.platform_opens == 0

    c.grant.role = "SURVEYOR"
    c.grant.scope_type, c.grant.scope_id = "project", c.project_id
    denied = await get(c, {selector: "true"})
    assert denied.status_code == 403, denied.text
    c.grant.role = "ADMIN"

    original = c.selection.recommend

    async def changed(**kwargs):
        result = await original(**kwargs)
        return replace(result, row_version=result.row_version + 1)

    monkeypatch.setattr(c.selection, "recommend", changed)
    stale = await get(c, {selector: "true"})
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
