"""Namedetails can fill several city locales in a single confirmation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database.repositories.geo_repository import GeoRepository
from services.geo_provider import GeoPlaceCandidate, NominatimGeoProvider


@pytest.mark.asyncio
async def test_geo_search_requests_and_preserves_available_language_names(monkeypatch):
    provider = NominatimGeoProvider(base_url="https://geo.test")
    read = AsyncMock(return_value=[{
        "name": "Lisboa", "lat": "38.72", "lon": "-9.13", "type": "city",
        "address": {"city": "Lisboa", "country": "Portugal", "country_code": "pt"},
        "namedetails": {"name:uk": "Lisbon-UK", "name:en": "Lisbon", "name:pt": "Lisboa", "ref": "wrong"},
    }])
    monkeypatch.setattr(provider, "_get_json", read)
    place, = await provider.search(query="Lisbon", language="uk")
    assert read.await_args.kwargs["params"]["namedetails"] == 1
    assert GeoPlaceCandidate.from_state(place.to_state()).localized_names == {
        "uk": "Lisbon-UK", "en": "Lisbon", "pt": "Lisboa",
    }


def test_city_confirmation_fills_available_names_and_preserves_existing_names():
    repository = GeoRepository(None)
    city = SimpleNamespace(name_uk="Existing", extra_metadata={"localized_names": {"uk": "Existing"}})
    place = GeoPlaceCandidate(
        name="Lisboa", country_name="Portugal", country_code="PT",
        latitude=38.72, longitude=-9.13, display_name="Lisboa, Portugal",
        localized_names={"pt": "Lisboa", "en": "Lisbon", "uk": "Different"},
    )
    repository._fill_city_names(city, place, language="uk")
    assert city.name_uk == "Existing"
    assert city.name_pt == "Lisboa" and city.name_en == "Lisbon"
    assert city.extra_metadata["localized_names"] == {
        "uk": "Existing", "pt": "Lisboa", "en": "Lisbon",
    }
    assert getattr(city, "name_pl", None) is None
