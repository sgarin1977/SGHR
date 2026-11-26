"""Test registered rental routes with real JWT validation and local SQLite."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from api.app import create_app
from api.auth import get_access_token_codec
from api.dependencies import get_api_request_rate_limit_service
from api.platform_principal import get_platform_principal_service
from api.routes.marketplace_rental_listings import get_rental_publication_service, get_rental_search_service
from api.security import AccessTokenCodec
from services.api_platform_principal import ApiPlatformPrincipalService
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.marketplace_rental_publication import MarketplaceRentalPublicationService
from services.marketplace_rental_search import MarketplaceRentalSearchService
from test_marketplace_rental_search import identifier, rental_database


PATH = "/api/v1/marketplace/rental-listings"
FILTERS = {"country_id": str(identifier(1)), "city_id": str(identifier(3))}
LISTING = FILTERS | {"property_type": "room", "rental_term": "one_to_under_three_months"}


@pytest.fixture
def api(rental_database):
    session, adapter, repository = rental_database
    app = create_app()
    codec = AccessTokenCodec(
        secret="rental-http-unit-test-only-key-0001",
        issuer="marketplace-test", audience="marketplace-test", access_ttl_seconds=120,
    )

    async def active_user(*, user_id):
        return user_id if user_id in (identifier(12), identifier(13)) else None

    identity = ApiPlatformPrincipalService(repository=SimpleNamespace(
        session=adapter, get_active_user_id=active_user,
    ))
    rate = SimpleNamespace(ensure_platform_user_allowed=AsyncMock())
    app.dependency_overrides[get_access_token_codec] = lambda: codec
    app.dependency_overrides[get_platform_principal_service] = lambda: identity
    app.dependency_overrides[get_api_request_rate_limit_service] = lambda: rate
    app.dependency_overrides[get_rental_search_service] = (
        lambda: MarketplaceRentalSearchService(adapter, repository=repository)
    )
    app.dependency_overrides[get_rental_publication_service] = (
        lambda: MarketplaceRentalPublicationService(adapter, repository=repository, identity=identity)
    )
    return SimpleNamespace(app=app, codec=codec, rate=rate, session=session, repository=repository, adapter=adapter)


async def request(api, method, *, user=12, **kwargs):
    headers = {}
    if user is not None:
        token = api.codec.issue_access_token(user_id=identifier(user), tenant_id=None)
        headers["Authorization"] = f"Bearer {token}"
    transport = httpx.ASGITransport(app=api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        return await client.request(method, PATH, headers=headers, **kwargs)


@pytest.mark.asyncio
async def test_account_without_organization_publishes_for_another_to_find(api):
    created = await request(api, "POST", json=LISTING | {"public_contact": "@owner"})
    assert created.status_code == 201, created.text
    assert created.headers["Cache-Control"] == "private, no-store"
    data = created.json()["data"]
    assert set(data) == {"id", "row_version"} and data["row_version"] == 1

    response = await request(api, "GET", user=13, params=LISTING)
    assert response.status_code == 200, response.text
    item, = response.json()["data"]
    assert item["id"] == data["id"] and "public_contact" not in item and "owner_user_id" not in item
    table = api.repository.listings
    owner = api.session.execute(select(table.c.owner_user_id).where(table.c.property_type == "room")).scalar_one()
    assert owner == identifier(12)


@pytest.mark.asyncio
async def test_cursor_continues_filtered_search(api):
    first = await request(api, "GET", params=FILTERS | {"limit": 1})
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["data"]) == 1 and page["meta"]["next_cursor"]
    second = await request(api, "GET", params=FILTERS | {
        "limit": 1, "cursor": page["meta"]["next_cursor"],
    })
    assert second.status_code == 200, second.text
    assert len(second.json()["data"]) == 1
    assert second.json()["data"][0]["id"] != page["data"][0]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [None, 99])
async def test_both_routes_require_an_active_platform_account(api, user):
    assert (await request(api, "GET", user=user, params=FILTERS)).status_code == 401
    assert (await request(api, "POST", user=user, json=LISTING)).status_code == 401
    api.adapter.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_organization_and_owner_selectors_are_rejected(api):
    extra = {"tenant_id": str(identifier(10))}
    assert (await request(api, "GET", params=FILTERS | extra)).status_code == 422
    assert (await request(api, "POST", params=extra, json=LISTING)).status_code == 422
    assert (await request(api, "POST", json=LISTING | {"owner_user_id": str(identifier(13))})).status_code == 422
    api.adapter.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_platform_rate_limit_precedes_listing_operations(api):
    api.rate.ensure_platform_user_allowed.side_effect = ApiRequestRateLimitExceededError()
    assert (await request(api, "GET", params=FILTERS)).status_code == 429
    assert (await request(api, "POST", json=LISTING)).status_code == 429
    api.adapter.execute.assert_not_awaited()
