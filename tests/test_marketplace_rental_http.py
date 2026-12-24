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


@pytest.mark.asyncio
async def test_browse_rentals_without_location_and_by_country(api):
    cities = api.repository.cities
    api.session.execute(cities.insert().values(id=identifier(9), country_id=identifier(6), is_active=True))
    api.session.commit()
    created = await request(api, "POST", json=LISTING | {
        "country_id": str(identifier(6)), "city_id": str(identifier(9)),
    })
    assert created.status_code == 201, created.text

    response = await request(api, "GET")
    assert response.status_code == 200, response.text
    assert {item["id"] for item in response.json()["data"]} == {
        created.json()["data"]["id"], *(str(identifier(number)) for number in (30, 31, 32)),
    }
    response = await request(api, "GET", params={"country_id": FILTERS["country_id"], "property_type": "house"})
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["data"]] == [str(identifier(31))]
    response = await request(api, "GET", params={"city_id": FILTERS["city_id"]})
    assert response.status_code == 422, response.text
    rejected = await request(api, "POST", json={"property_type": "house", "rental_term": "under_one_month"})
    assert rejected.status_code == 422, rejected.text

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1


@pytest.mark.asyncio
async def test_budget_compares_only_structured_monthly_euro_amounts(api):
    from decimal import Decimal

    def price(amount, currency="EUR", period="month"):
        return {"price_amount": amount, "price_currency": currency, "price_period": period}

    payloads = [
        LISTING | price("700.00"),
        LISTING | price("700.01"),
        LISTING | price("80", period="day"),
        LISTING | price("500", currency="USD"),
        LISTING | {"price_text": "600 EUR / month"},
        LISTING | price("500") | {"property_type": "apartment"},
    ]
    ids = []
    for payload in payloads:
        created = await request(api, "POST", json=payload)
        assert created.status_code == 201, created.text
        ids.append(created.json()["data"]["id"])

    params = FILTERS | {"property_type": "room", "max_monthly_eur": "700"}
    result = await request(api, "GET", user=13, params=params)
    assert result.status_code == 200, result.text
    item, = result.json()["data"]
    assert item["id"] == ids[0]
    assert Decimal(item["price_amount"]) == Decimal("700.00")
    assert (item["price_currency"], item["price_period"]) == ("EUR", "month")
    result = await request(api, "GET", user=13, params=FILTERS)
    assert set(ids) <= {item["id"] for item in result.json()["data"]}

    for fields in (
        {"price_amount": "700"}, price("-1"), price(700.01), price("NaN"), price("700", period="week"),
        {"district": "First\nSecond"}, {"room_count": -1}, {"room_count": "2"},
        {"area_m2": "0"}, {"area_m2": "NaN"},
    ):
        rejected = await request(api, "POST", json=LISTING | fields)
        assert rejected.status_code == 422, rejected.text
    invalid_budget = await request(api, "GET", params={"max_monthly_eur": "-1"})
    assert invalid_budget.status_code == 422, invalid_budget.text


@pytest.mark.asyncio
async def test_legacy_edit_clears_structured_price_only_if_text_changes(api):
    service = api.app.dependency_overrides[get_rental_publication_service]()
    reader = MarketplaceRentalSearchService(api.adapter, repository=api.repository)
    from services.api_platform_principal import ApiPlatformPrincipal

    principal = ApiPlatformPrincipal(identifier(12))
    fields = LISTING | {"country_id": identifier(1), "city_id": identifier(3)}
    published = await service.publish(principal=principal, fields=fields | {
        "district": "  Alfama  ", "room_count": 0, "area_m2": "24.5",
        "price_text": "600 EUR / month", "price_amount": "600", "price_currency": "EUR", "price_period": "month",
    })
    first = await service.change_owned(
        principal=principal, listing_id=published.id, expected_row_version=1,
        fields=fields | {"description": "New description", "price_text": "600 EUR / month"},
    )
    first_item = await reader.read_listing(principal=principal, listing_id=published.id)
    assert first_item.price_amount == 600
    assert (first_item.district, first_item.room_count, str(first_item.area_m2.normalize())) == ("Alfama", 0, "24.5")
    second = await service.change_owned(
        principal=principal, listing_id=published.id, expected_row_version=first.row_version,
        fields=fields | {"price_text": "650 EUR / month"},
    )
    listing = await reader.read_listing(principal=principal, listing_id=published.id)
    assert listing.price_text == "650 EUR / month" and listing.price_amount is None
    assert listing.price_currency is None and listing.price_period is None

    third = await service.change_owned(
        principal=principal, listing_id=published.id, expected_row_version=second.row_version,
        fields=fields | {"price_amount": "650", "price_currency": "EUR", "price_period": "month"},
    )
    assert (await reader.read_listing(principal=principal, listing_id=published.id)).price_amount == 650
    await service.change_owned(
        principal=principal, listing_id=published.id, expected_row_version=third.row_version,
        fields=fields | {"price_amount": None, "price_currency": None, "price_period": None, "price_text": None,
                         "district": None},
    )
    listing = await reader.read_listing(principal=principal, listing_id=published.id)
    assert listing.district is None and listing.room_count == 0
    assert listing.price_text is None and listing.price_amount is None

# MARKETPLACE_RENTAL_BUDGET_BACKEND_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1


@pytest.mark.asyncio
async def test_rental_photo_is_owned_and_does_not_expose_storage_path(api):
    from uuid import UUID

    from api.routes.marketplace_rental_listings import get_rental_photo_service
    from services.api_platform_principal import ApiPlatformPrincipal
    from services.marketplace_rental_publication import MarketplaceRentalPhotoService

    identity = api.app.dependency_overrides[get_platform_principal_service]()
    storage = SimpleNamespace(
        upload=AsyncMock(), delete=AsyncMock(),
        create_signed_download_url=AsyncMock(return_value="https://storage.example.invalid/signed"),
    )
    api.app.dependency_overrides[get_rental_photo_service] = lambda: MarketplaceRentalPhotoService(
        api.adapter, repository=api.repository, identity=identity, storage=storage,
    )
    published = await request(api, "POST", json=LISTING)
    assert published.status_code == 201, published.text
    listing_id = UUID(published.json()["data"]["id"])
    path = f"{PATH}/{listing_id}"
    owner = api.codec.issue_access_token(user_id=identifier(12), tenant_id=None)
    reader = api.codec.issue_access_token(user_id=identifier(13), tenant_id=None)
    owner_header = {"Authorization": f"Bearer {owner}"}
    reader_header = {"Authorization": f"Bearer {reader}"}
    image = b"\x89PNG\r\n\x1a\nfixture"
    transport = httpx.ASGITransport(app=api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        for headers, content, status in (
            (reader_header, image, 404), (owner_header, b"broken", 422),
        ):
            denied = await client.put(
                path + "/photo", params={"expected_row_version": 1}, content=content,
                headers=headers | {"Content-Type": "image/png"},
            )
            assert denied.status_code == status, denied.text
        storage.upload.assert_not_awaited()

        upload_headers = owner_header | {"Content-Type": "image/png"}
        saved = await client.put(
            path + "/photo", params={"expected_row_version": 1}, headers=upload_headers, content=image,
        )
        assert saved.status_code == 200 and saved.json()["data"]["row_version"] == 2, saved.text
        stale = await client.put(
            path + "/photo", params={"expected_row_version": 1}, headers=upload_headers, content=image,
        )
        assert stale.status_code == 409, stale.text
        storage.upload.assert_awaited_once()
        key = storage.upload.await_args.kwargs["storage_path"]
        assert key.startswith(f"marketplace/rental-listings/{listing_id}/") and key.endswith(".png")
        detail = await client.get(path, headers=reader_header)
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["has_photo"] and key not in detail.text
        assert (await client.get(path + "/photo")).status_code == 401
        link = await client.get(path + "/photo", headers=reader_header)
        assert link.status_code == 200 and link.headers["Cache-Control"] == "private, no-store", link.text
        assert link.json()["data"]["download_url"] == "https://storage.example.invalid/signed"
        publisher = api.app.dependency_overrides[get_rental_publication_service]()
        await publisher.change_owned(
            principal=ApiPlatformPrincipal(identifier(12)), listing_id=listing_id, expected_row_version=2,
        )
        assert (await client.get(path + "/photo", headers=reader_header)).status_code == 404

# MARKETPLACE_RENTAL_PHOTO_API_V1
