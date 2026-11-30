"""Trusted Telegram rental geography uses the existing canonical account."""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Update

from api.platform_bot_context import make_platform_bot_api_context
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from services.construction.construction_api_client import ConstructionApiClientError
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_rental_geography_http import app, identifier


PATH = "/api/v1/platform/bot/marketplace/rental-listings/locations"


@pytest.mark.asyncio
async def test_city_discovery_is_scoped_and_writes_only_after_selection(monkeypatch):
    from services import marketplace_rental_geography as geography
    from services.api_platform_principal import ApiPlatformPrincipal
    from services.geo_provider import GeoPlaceCandidate, NominatimGeoProvider

    country_id = identifier(1)
    country = SimpleNamespace(code="GB")
    place = GeoPlaceCandidate(
        name="London", display_name="Лондон, Англія", country_name="United Kingdom",
        country_code="GB", latitude=51.5074, longitude=-0.1278,
        osm_type="relation", osm_id="123", place_type="city", localized_names={"uk": "Лондон", "en": "London"},
    )
    alternate = replace(place, osm_type="node", osm_id="124")
    district = replace(place, osm_id="125", place_type="county")
    search = AsyncMock(return_value=[place, alternate, district])
    monkeypatch.setattr(NominatimGeoProvider, "search", search)
    service = geography.MarketplaceRentalLocationService(None)
    repo = SimpleNamespace(
        get_active_country=AsyncMock(return_value=country),
        find_nominatim_settlement=AsyncMock(return_value=SimpleNamespace(id=identifier(2))),
        ensure_nominatim_settlement=AsyncMock(return_value=SimpleNamespace(
            id=identifier(2), country_id=country_id, name="London", name_uk="Лондон",
        )),
        session=SimpleNamespace(commit=AsyncMock()),
    )
    service.repository = repo
    filters = dict(principal=ApiPlatformPrincipal(identifier(12)), country_id=country_id,
                   query="Лондон", language="uk")
    item, = await service.discover_cities(**filters)
    assert item.key == "relation:123"
    assert repo.find_nominatim_settlement.await_count == 2
    search.assert_awaited_once_with(query="Лондон", language="uk", country_code="GB", limit=5)
    with pytest.raises(ValueError):
        await service.confirm_city(**filters, key="relation:999")
    with pytest.raises(ValueError):
        await service.confirm_city(**filters, key="relation:125")
    repo.ensure_nominatim_settlement.assert_not_awaited()
    repo.session.commit.assert_not_awaited()
    selected = await service.confirm_city(**filters, key=item.key)
    assert selected.id == identifier(2) and selected.name == "Лондон"
    repo.get_active_country.assert_awaited_with(country_id, lock=True)
    repo.ensure_nominatim_settlement.assert_awaited_once_with(country=country, candidate=place, language="uk")
    repo.session.commit.assert_awaited_once()
    search.reset_mock()
    country.code = "RU"
    assert await service.discover_cities(**filters) == ()
    search.assert_not_awaited()



@pytest.mark.asyncio
async def test_bot_location_api_requires_trusted_dispatch_even_with_headers(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test.local",
    ) as client:
        result = await client.get(PATH, headers={"X-Telegram-User-Id": "42"})
    assert result.status_code == 401, result.text


@pytest.mark.asyncio
async def test_bot_can_choose_country_and_city_with_no_organization(app):
    person_id = identifier(12)
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=SimpleNamespace(user_id=person_id, status="active")),
        get_by_id=AsyncMock(return_value=SimpleNamespace(id=person_id, tenant_id=None, status="active")),
    )
    rate = SimpleNamespace(ensure_platform_user_allowed=AsyncMock())
    app.dependency_overrides[get_platform_bot_users] = lambda: users
    app.dependency_overrides[get_platform_bot_rates] = lambda: rate

    async with Bot(token="123456:local-marketplace-transport-test") as bot:
        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
                "text": "Lisbon",
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=update)
        async with PlatformBotApiClient(application=app, context=context) as client:
            countries = await client.rental_locations(q="port")
            country, = countries.data
            assert country.name == "Portugal"
            cities = await client.rental_locations(country_id=country.id, q="lis")
            city, = cities.data
            assert city.id == identifier(4) and city.name == "Lisbon"
            assert cities.meta.next_cursor is None
            users.get_by_platform_account.return_value = None
            with pytest.raises(ConstructionApiClientError) as denied:
                await client.rental_locations()
            assert denied.value.status_code == 403

    assert users.get_by_platform_account.await_count == 3
    users.get_by_platform_account.assert_awaited_with("telegram", "42")
    assert rate.ensure_platform_user_allowed.await_count == 2
    rate.ensure_platform_user_allowed.assert_awaited_with(user_id=person_id)
