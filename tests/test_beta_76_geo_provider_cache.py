from pathlib import Path

import pytest

from services import geo_provider


class FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return []


class FakeClient:
    def __init__(self):
        self.calls = []

    async def get(
        self,
        url,
        *,
        params,
        headers,
        timeout,
    ):
        self.calls.append(
            {
                "url": url,
                "params": params,
            }
        )
        return FakeResponse()


@pytest.mark.asyncio
async def test_identical_geo_queries_share_cache(
    monkeypatch,
):
    clear_cache = getattr(
        geo_provider,
        "clear_geo_response_cache",
    )
    clear_cache()

    now = [100.0]
    monkeypatch.setattr(
        geo_provider,
        "monotonic",
        lambda: now[0],
    )
    monkeypatch.setattr(
        geo_provider,
        "GEO_RESPONSE_CACHE_TTL_SECONDS",
        10.0,
    )

    first_client = FakeClient()
    second_client = FakeClient()

    first = geo_provider.NominatimGeoProvider(
        base_url="https://cache.test",
        client=first_client,
    )
    second = geo_provider.NominatimGeoProvider(
        base_url="https://cache.test",
        client=second_client,
    )

    assert await first.search(
        query="Kyiv",
        language="en",
    ) == []

    now[0] = 105.0

    assert await second.search(
        query="Kyiv",
        language="en",
    ) == []

    assert len(first_client.calls) == 1
    assert second_client.calls == []

    now[0] = 111.0

    assert await second.search(
        query="Kyiv",
        language="en",
    ) == []

    assert len(second_client.calls) == 1


@pytest.mark.asyncio
async def test_gps_requests_skip_cache_and_keep_coordinates_out_of_http_logs(caplog):
    import httpx

    geo_provider.clear_geo_response_cache()
    requests = []

    def respond(request):
        requests.append(request.url)
        if request.url.path == "/reverse":
            return httpx.Response(503)
        return httpx.Response(200, json=[])

    caplog.set_level("INFO", logger="httpx")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = geo_provider.NominatimGeoProvider(base_url="https://cache.test", client=client)
        for _ in range(2):
            assert await provider.search_nearby(latitude=38.123456, longitude=-9.654321) == []
        with pytest.raises(geo_provider.GeoProviderError) as error:
            await provider.reverse(latitude=38.123456, longitude=-9.654321)
        assert "38.123456" not in str(error.value)
        assert not [record for record in caplog.records if record.name == "httpx"]
        assert len(requests) == 3

        assert await provider.search(query="Cascais") == []
        assert any(record.name == "httpx" for record in caplog.records)

    geo_provider.clear_geo_response_cache()


@pytest.mark.asyncio
async def test_geo_cache_is_bounded(
    monkeypatch,
):
    clear_cache = getattr(
        geo_provider,
        "clear_geo_response_cache",
    )
    clear_cache()

    monkeypatch.setattr(
        geo_provider,
        "monotonic",
        lambda: 100.0,
    )
    monkeypatch.setattr(
        geo_provider,
        "GEO_RESPONSE_CACHE_TTL_SECONDS",
        60.0,
    )
    monkeypatch.setattr(
        geo_provider,
        "GEO_RESPONSE_CACHE_MAX_ENTRIES",
        2,
    )

    client = FakeClient()
    provider = geo_provider.NominatimGeoProvider(
        base_url="https://bounded-cache.test",
        client=client,
    )

    for query in ("Kyiv", "Lviv", "Odesa"):
        await provider.search(
            query=query,
            language="en",
        )

    assert len(client.calls) == 3

    # Kyiv was the oldest entry and must
    # have been evicted.
    await provider.search(
        query="Kyiv",
        language="en",
    )

    assert len(client.calls) == 4


def test_geo_cache_settings_are_documented():
    source = Path(".env.example").read_text(
        encoding="utf-8-sig"
    )

    assert (
        "NOMINATIM_CACHE_TTL_SECONDS=3600"
        in source
    )
    assert (
        "NOMINATIM_CACHE_MAX_ENTRIES=512"
        in source
    )
