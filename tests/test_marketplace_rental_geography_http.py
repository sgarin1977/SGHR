"""Rental geography routes query local canonical dictionaries."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from sqlalchemy import Boolean, Column, JSON, MetaData, String, Table, Uuid, create_engine, insert, update
from sqlalchemy.orm import Session

from api.app import create_app
from api.dependencies import get_api_request_rate_limit_service
from api.platform_principal import get_authenticated_platform_principal
from api.routes.marketplace_rental_listings import get_rental_location_service
from database.repositories import geo_repository
from services.api_platform_principal import ApiPlatformPrincipal
from services.marketplace_rental_geography import MarketplaceRentalLocationService, localized_country_options


COUNTRIES = "/api/v1/marketplace/rental-listings/countries"


def identifier(number):
    return UUID(int=number)


@pytest.fixture
def app(monkeypatch):
    metadata = MetaData()
    countries = Table(
        "countries", metadata, Column("id", Uuid, primary_key=True),
        Column("name", String), Column("is_active", Boolean),
        Column("code", String), Column("name_uk", String),
    )
    cities = Table(
        "cities", metadata, Column("id", Uuid, primary_key=True),
        Column("name", String), Column("is_active", Boolean), Column("country_id", Uuid),
        *(Column(f"name_{lang}", String) for lang in geo_repository.CITY_NAME_LANGUAGES),
        Column("metadata", JSON),
    )
    monkeypatch.setattr(geo_repository, "Country", SimpleNamespace(__table__=countries))
    monkeypatch.setattr(geo_repository, "City", SimpleNamespace(__table__=cities))

    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.execute(insert(countries), [
                {"id": identifier(1), "name": "Portugal", "is_active": True, "code": "PT", "name_uk": "Португалія"},
                {"id": identifier(2), "name": "Spain", "is_active": True, "code": "ES", "name_uk": None},
                {"id": identifier(3), "name": "Disabled", "is_active": False, "code": "DE", "name_uk": None},
                {"id": identifier(10), "name": "Russia", "is_active": True, "code": "ru", "name_uk": "Росія"},
            ])
            session.execute(insert(cities), [
                {"id": identifier(4), "name": "Lisbon", "is_active": True, "country_id": identifier(1)},
                {"id": identifier(5), "name": "Porto", "is_active": True, "country_id": identifier(1)},
                {"id": identifier(6), "name": "Lisbon", "is_active": True, "country_id": identifier(2)},
                {"id": identifier(7), "name": "Hidden", "is_active": False, "country_id": identifier(1)},
                {"id": identifier(8), "name": "Hidden country", "is_active": True, "country_id": identifier(3)},
                {"id": identifier(11), "name": "Excluded city", "is_active": True, "country_id": identifier(10)},
            ])
            session.execute(
                update(cities).where(cities.c.id == identifier(4)).values(name_uk="Лісабон")
            )
            session.execute(
                update(cities).where(cities.c.id == identifier(5)).values(
                    metadata={"localized_names": {"uk": "Порту", "en": "Oporto"}},
                )
            )
            application = create_app()
            rate = SimpleNamespace(ensure_platform_user_allowed=AsyncMock())
            client_session = SimpleNamespace(execute=AsyncMock(side_effect=session.execute))
            application.dependency_overrides[get_authenticated_platform_principal] = (
                lambda: ApiPlatformPrincipal(identifier(9))
            )
            application.dependency_overrides[get_api_request_rate_limit_service] = lambda: rate
            application.dependency_overrides[get_rental_location_service] = (
                lambda: MarketplaceRentalLocationService(client_session)
            )
            yield application
    finally:
        engine.dispose()


async def get(app, path, **params):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test.local",
    ) as client:
        return await client.get(path, params=params)


@pytest.mark.asyncio
async def test_country_choices_are_active_searchable_and_paginated(app):
    first = await get(app, COUNTRIES, limit=1)
    assert first.status_code == 200, first.text
    assert [item["name"] for item in first.json()["data"]] == ["Portugal"]
    cursor = first.json()["meta"]["next_cursor"]
    assert cursor
    second = await get(app, COUNTRIES, limit=1, cursor=cursor)
    assert [item["name"] for item in second.json()["data"]] == ["Spain"]
    assert second.json()["meta"]["next_cursor"] is None
    match = await get(app, COUNTRIES, q="  PORT  ")
    assert match.json()["data"] == [{"id": str(identifier(1)), "name": "Portugal"}]
    wildcard = await get(app, COUNTRIES, q="%")
    assert wildcard.json()["data"] == []


@pytest.mark.asyncio
async def test_city_choices_require_active_country_and_stay_in_its_scope(app):
    path = f"{COUNTRIES}/{identifier(1)}/cities"
    response = await get(app, path, q="lis")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == [{"id": str(identifier(4)), "name": "Lisbon"}]
    assert [item["name"] for item in (await get(app, path)).json()["data"]] == ["Lisbon", "Porto"]
    inactive = await get(app, f"{COUNTRIES}/{identifier(3)}/cities")
    assert inactive.status_code == 200
    assert inactive.json()["data"] == []
    assert (await get(app, path, tenant_id=str(identifier(9)))).status_code == 422


@pytest.mark.asyncio
async def test_country_names_follow_requested_language_with_iso_fallback(app):
    response = await get(app, COUNTRIES, language="uk", q="порту")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == [{"id": str(identifier(1)), "name": "Португалія"}]
    response = await get(app, COUNTRIES, language="uk", q="Spain")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == [{"id": str(identifier(2)), "name": "Іспанія"}]
    response = await get(app, COUNTRIES, language="uk", q="%")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == []


@pytest.mark.asyncio
async def test_city_names_use_interface_language_and_ru_is_hidden(app):
    path = f"{COUNTRIES}/{identifier(1)}/cities"
    localized = await get(app, path, q="Lisbon", language="uk")
    assert localized.status_code == 200, localized.text
    assert localized.json()["data"] == [{"id": str(identifier(4)), "name": "Лісабон"}]
    imported = await get(app, path, q="Oporto", language="uk")
    assert imported.status_code == 200, imported.text
    assert imported.json()["data"] == [{"id": str(identifier(5)), "name": "Порту"}]

    for params in ({"q": "Russia"}, {"q": "Росія", "language": "uk"}):
        excluded = await get(app, COUNTRIES, **params)
        assert excluded.status_code == 200, excluded.text
        assert excluded.json()["data"] == []

    cities = await get(app, f"{COUNTRIES}/{identifier(10)}/cities")
    assert cities.status_code == 200, cities.text
    assert cities.json()["data"] == []


@pytest.mark.parametrize(("language", "stored_name", "expected"), [
    ("ru", "Hungary", "Венгрия"),
    ("uk", "Hungary", "Угорщина"),
    ("ru", "Венгерская Республика", "Венгерская Республика"),
    ("en", "Hungary", "Hungary"),
])
def test_english_country_translation_uses_requested_language(language, stored_name, expected):
    rows = [{"id": identifier(12), "code": "HU", "name": "Magyarország", "translated_name": stored_name}]
    for query in (None, "Hungary", expected):
        assert localized_country_options(
            rows, language=language, query=query, offset=0, limit=10,
        ) == [{"id": identifier(12), "name": expected}]


@pytest.mark.asyncio
async def test_city_alternatives_return_only_exact_active_matches_outside_the_selected_country(app):
    from api.routes.marketplace_rental_listings import require_rental_bot_principal

    app.dependency_overrides[require_rental_bot_principal] = lambda: ApiPlatformPrincipal(identifier(9))
    route = "/api/v1/platform/bot/marketplace/rental-listings/city-alternatives"
    params = {"country_id": str(identifier(2)), "language": "uk"}
    response = await get(app, route, **params, query="Lisbon")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == [{
        "country": {"id": str(identifier(1)), "name": "Португалія"},
        "city": {"id": str(identifier(4)), "name": "Лісабон"},
    }]
    alias = await get(app, route, **params, query="Oporto")
    assert alias.status_code == 200, alias.text
    assert alias.json()["data"][0]["city"]["name"] == "Порту"
    for query in ("Lis", "Hidden", "Hidden country", "Excluded city"):
        missing = await get(app, route, **params, query=query)
        assert missing.status_code == 200, missing.text
        assert missing.json()["data"] == []

# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1


@pytest.mark.asyncio
async def test_vacancy_phrase_finds_translated_city_and_preserves_ambiguity(app):
    from api.routes.marketplace_job_vacancies import require_marketplace_bot_principal

    app.dependency_overrides[require_marketplace_bot_principal] = lambda: ApiPlatformPrincipal(identifier(9))
    route = "/api/v1/platform/bot/marketplace/job-vacancies/search-place"
    response = await get(app, route, language="uk", query="електрик у Лісабоні")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["role_query"] == "електрик"
    assert data["places"] == [{
        "city": {"id": str(identifier(4)), "name": "Лісабон"},
        "country": {"id": str(identifier(1)), "name": "Португалія"},
    }]
    response = await get(app, route, language="uk", query="eletricista Lisbon")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["role_query"] == "eletricista"
    assert {item["country"]["id"] for item in data["places"]} == {str(identifier(1)), str(identifier(2))}
    response = await get(app, route, language="uk", query="ремонт кавомашин")
    assert response.status_code == 200, response.text
    assert response.json()["data"] is None

# MARKETPLACE_JOB_CITY_PHRASE_V1
