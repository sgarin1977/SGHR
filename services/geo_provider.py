import logging
import os
from asyncio import Lock, sleep, wait_for
from contextlib import asynccontextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field, replace
from math import asin, cos, radians, sin, sqrt
from time import monotonic
from typing import Any
from unicodedata import combining, normalize

import httpx


_geo_http_client: httpx.AsyncClient | None = None
_private_geo_request: ContextVar[bool] = ContextVar("private_geo_request", default=False)


class _GeoHttpLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _private_geo_request.get()


# HTTPX logs the full request URL, including GPS coordinates in the query string.
logging.getLogger("httpx").addFilter(_GeoHttpLogFilter())

GEO_RESPONSE_CACHE_TTL_SECONDS = float(
    os.getenv(
        "NOMINATIM_CACHE_TTL_SECONDS",
        "3600",
    )
)
GEO_RESPONSE_CACHE_MAX_ENTRIES = max(
    1,
    int(
        os.getenv(
            "NOMINATIM_CACHE_MAX_ENTRIES",
            "512",
        )
    ),
)

_GEO_RESPONSE_CACHE: OrderedDict[
    tuple[
        str,
        str,
        tuple[tuple[str, str], ...],
    ],
    tuple[float, Any],
] = OrderedDict()


_public_geo_lock = Lock()
_next_public_geo_request = 0.0


@asynccontextmanager
async def geocoding_request_slot(base_url):
    global _next_public_geo_request
    if urlsplit(base_url).hostname != "nominatim.openstreetmap.org":
        yield
        return
    try:
        await wait_for(_public_geo_lock.acquire(), timeout=3)
    except TimeoutError:
        raise GeoProviderError("Public geocoder is busy.") from None
    try:
        await sleep(max(0.0, _next_public_geo_request - monotonic()))
        _next_public_geo_request = monotonic() + 1.0
        yield
    finally:
        _public_geo_lock.release()


def clear_geo_response_cache() -> None:
    _GEO_RESPONSE_CACHE.clear()


def _get_geo_http_client(
) -> httpx.AsyncClient:
    global _geo_http_client

    if (
        _geo_http_client is None
        or _geo_http_client.is_closed
    ):
        _geo_http_client = httpx.AsyncClient()

    return _geo_http_client


async def close_geo_http_client(
) -> None:
    global _geo_http_client

    client = _geo_http_client
    _geo_http_client = None
    clear_geo_response_cache()

    if (
        client is not None
        and not client.is_closed
    ):
        await client.aclose()


class GeoProviderError(Exception):
    pass


CITY_NAME_LANGUAGES = ("de", "en", "es", "nl", "pl", "pt", "ru", "uk")


def localized_place_names(raw, *, prefix=""):
    if not isinstance(raw, dict):
        return {}
    names = {}
    for language in CITY_NAME_LANGUAGES:
        value = raw.get(prefix + language)
        if isinstance(value, str) and value.strip():
            names[language] = value.strip()
    return names


@dataclass(frozen=True)
class GeoPlaceCandidate:
    name: str
    country_name: str
    country_code: str
    latitude: float
    longitude: float
    display_name: str
    provider: str = "nominatim"
    place_id: str | None = None
    osm_type: str | None = None
    osm_id: str | None = None
    place_type: str | None = None
    localized_names: dict[str, str] = field(default_factory=dict)
    region_name: str | None = None

    def to_state(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "country_name": self.country_name,
            "country_code": self.country_code,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "display_name": self.display_name,
            "provider": self.provider,
            "place_id": self.place_id,
            "osm_type": self.osm_type,
            "osm_id": self.osm_id,
            "place_type": self.place_type,
            "localized_names": dict(self.localized_names),
            "region_name": self.region_name,
        }



    @classmethod
    def from_state(cls, data: "GeoPlaceCandidate | dict[str, Any]") -> "GeoPlaceCandidate":
        if isinstance(data, cls):
            return data

        return cls(
            name=str(data.get("name") or "").strip(),
            country_name=str(data.get("country_name") or "").strip(),
            country_code=str(data.get("country_code") or "").strip().upper()[:2],
            latitude=float(data["latitude"]),
            longitude=float(data["longitude"]),
            display_name=str(data.get("display_name") or "").strip(),
            provider=str(data.get("provider") or "nominatim"),
            place_id=str(data["place_id"]) if data.get("place_id") is not None else None,
            osm_type=str(data["osm_type"]) if data.get("osm_type") is not None else None,
            osm_id=str(data["osm_id"]) if data.get("osm_id") is not None else None,
            place_type=str(data["place_type"]) if data.get("place_type") is not None else None,
            localized_names=localized_place_names(data.get("localized_names")),
            region_name=str(data.get("region_name") or "").strip() or None,
        )

def distance_km(
    latitude_a: float,
    longitude_a: float,
    latitude_b: float,
    longitude_b: float,
) -> float:
    earth_radius_km = 6371.0

    lat_a = radians(latitude_a)
    lon_a = radians(longitude_a)
    lat_b = radians(latitude_b)
    lon_b = radians(longitude_b)

    delta_lat = lat_b - lat_a
    delta_lon = lon_b - lon_a

    haversine = (
        sin(delta_lat / 2) ** 2
        + cos(lat_a) * cos(lat_b) * sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_km * asin(sqrt(haversine))

LOCALITY_TYPES = {
    "city", "town", "village", "hamlet", "municipality", "county", "district",
    "city_district", "borough", "suburb", "quarter", "neighbourhood",
}
LOCALITY_QUERY_ALIASES = {"сезимбра": "Sesimbra", "сезімбра": "Sesimbra"}


def locality_name_key(value: str) -> str:
    name = normalize("NFD", value.casefold())
    name = "".join(char for char in name if not combining(char))
    return " ".join("".join(char if char.isalnum() else " " for char in name).split())


class NominatimGeoProvider:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        user_agent: str | None = None,
        timeout_seconds: float | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        self.base_url = (
            base_url
            or os.getenv("NOMINATIM_BASE_URL")
            or "https://nominatim.openstreetmap.org"
        ).rstrip("/")
        self.user_agent = (
            user_agent
            or os.getenv("NOMINATIM_USER_AGENT")
            or "SGHR Beta Bot/0.1 OpenStreetMap geo-provider"
        )
        self.timeout_seconds = float(
            timeout_seconds
            or os.getenv("NOMINATIM_TIMEOUT_SECONDS")
            or 10
        )
        self.client = client

    async def search(
        self,
        *,
        query: str,
        language: str = "ru",
        limit: int = 5,
        country_code: str | None = None,
        localities_only: bool = False,
    ) -> list[GeoPlaceCandidate]:
        normalized_query = (query or "").strip()
        if len(normalized_query) < 2:
            return []

        if localities_only:
            locality, *qualifiers = (part.strip() for part in normalized_query.split(","))
            locality = LOCALITY_QUERY_ALIASES.get(locality_name_key(locality), locality)
            normalized_query = ", ".join([locality, *qualifiers])

        payload = await self._get_json(
            "/search",
            params={
                "q": normalized_query,
                "format": "jsonv2",
                "addressdetails": 1,
                "namedetails": 1,
                "dedupe": 1,
                "limit": max(1, min(int(limit), 10)),
                "featuretype": "settlement",
                "accept-language": language,
                **({"countrycodes": country_code.lower()} if country_code else {}),
            },
        )

        if not isinstance(payload, list):
            raise GeoProviderError("Unexpected Nominatim search response.")

        candidates = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            candidate = self._candidate_from_payload(item)
            if candidate is None:
                continue
            if localities_only:
                candidate = self._locality_candidate(
                    candidate, item, locality, qualifiers, language,
                )
                if candidate is None:
                    continue
            if country_code is not None and candidate.country_code != country_code.upper():
                continue
            if country_code is not None and not localities_only:
                place_type = item.get("addresstype") or candidate.place_type
                if (
                    place_type not in ("city", "town", "village", "hamlet")
                ):
                    continue
                details = item.get("namedetails")
                canonical = details.get("name") if isinstance(details, dict) else None
                name = canonical.strip() if isinstance(canonical, str) else ""
                candidate = replace(candidate, name=name or candidate.name, place_type=place_type)
            candidates.append(candidate)

        return candidates
    
    @staticmethod
    def _locality_candidate(candidate, payload, locality, qualifiers, language):
        address = payload.get("address") or {}
        category = payload.get("category") or payload.get("class")
        kind = payload.get("type")
        address_kind = payload.get("addresstype") or kind
        is_place = category == "place" and kind in LOCALITY_TYPES
        is_boundary = category == "boundary" and kind == "administrative"
        if not (is_place or is_boundary):
            return None

        name = str(payload.get("name") or "").strip() or candidate.display_name.split(",", 1)[0].strip()
        if address_kind not in LOCALITY_TYPES:
            if not is_boundary or address_kind != "administrative":
                return None
            address_kind = next(
                (
                    key for key in ("municipality", "city", "town", "county", "district")
                    if locality_name_key(str(address.get(key) or "")) == locality_name_key(name)
                ),
                None,
            )
            if address_kind is None:
                return None

        details = payload.get("namedetails")
        aliases = [name, *candidate.localized_names.values()]
        if isinstance(details, dict):
            aliases.extend(
                alias
                for key, value in details.items()
                if key.split(":", 1)[0] in {"name", "official_name", "short_name", "alt_name"}
                and isinstance(value, str)
                for alias in value.split(";")
            )
        locality_keys = {locality_name_key(alias) for alias in aliases}
        if locality_name_key(locality) not in locality_keys:
            return None
        address_keys = {locality_name_key(value) for value in address.values() if isinstance(value, str)}
        if any(locality_name_key(part) not in address_keys for part in qualifiers if part):
            return None

        names = dict(candidate.localized_names)
        if "sesimbra" in locality_keys and candidate.country_code == "PT":
            names.setdefault("ru", "Сезимбра")
        region = next(
            (
                value.strip()
                for key in ("district", "state_district", "state", "province", "county")
                if isinstance(value := address.get(key), str)
                and locality_name_key(value) not in locality_keys | {"", locality_name_key(candidate.country_name)}
            ),
            None,
        )
        return replace(
            candidate,
            name=names.get(language, name),
            localized_names=names,
            region_name=region,
            place_type=address_kind,
        )

    async def reverse(
        self,
        *,
        latitude: float,
        longitude: float,
        language: str = "ru",
    ) -> GeoPlaceCandidate | None:
        payload = await self._get_json(
            "/reverse",
            params={
                "lat": latitude,
                "lon": longitude,
                "format": "jsonv2",
                "addressdetails": 1,
                "namedetails": 1,
                "zoom": 10,
                "accept-language": language,
            },
        )

        if not isinstance(payload, dict):
            raise GeoProviderError("Unexpected Nominatim reverse response.")

        return self._candidate_from_payload(payload)

    async def search_nearby(
        self,
        *,
        latitude: float,
        longitude: float,
        language: str = "ru",
        limit: int = 4,
        radius_km: float = 25,
    ) -> list[GeoPlaceCandidate]:
        lat_delta = radius_km / 111.0
        lon_delta = radius_km / max(1.0, 111.0 * abs(cos(radians(latitude))))

        left = longitude - lon_delta
        right = longitude + lon_delta
        top = latitude + lat_delta
        bottom = latitude - lat_delta

        payload = await self._get_json(
            "/search",
            params={
                "format": "jsonv2",
                "addressdetails": 1,
                "namedetails": 1,
                "limit": max(limit * 4, 12),
                "accept-language": language,
                "dedupe": 1,
                "bounded": 1,
                "viewbox": f"{left},{top},{right},{bottom}",
                "q": "city OR town OR village OR hamlet OR suburb",
            },
        )
        if not isinstance(payload, list):
            raise GeoProviderError("Invalid nearby response from Nominatim.")

        candidates: list[tuple[float, GeoPlaceCandidate]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue

            candidate = self._candidate_from_payload(item)
            if not candidate:
                continue

            if candidate.place_type not in {
                "city",
                "town",
                "village",
                "hamlet",
                "suburb",
                "municipality",
                "county",
                "administrative",
            }:
                continue

            distance = distance_km(
                latitude,
                longitude,
                candidate.latitude,
                candidate.longitude,
            )
            candidates.append((distance, candidate))

        candidates.sort(key=lambda item: item[0])

        unique_candidates: list[GeoPlaceCandidate] = []
        seen: set[tuple[str | None, str | None, str, str]] = set()

        for _, candidate in candidates:
            key = (
                candidate.osm_id,
                candidate.place_id,
                candidate.name.lower(),
                candidate.country_code.upper(),
            )
            if key in seen:
                continue

            seen.add(key)
            unique_candidates.append(candidate)

            if len(unique_candidates) >= limit:
                break

        return unique_candidates

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any],
    ) -> Any:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        private = any(key in params for key in ("lat", "lon", "viewbox"))
        cache_key = None if private else (
            self.base_url, path,
            tuple(sorted((str(key), str(value)) for key, value in params.items())),
        )
        now = monotonic()
        cached = _GEO_RESPONSE_CACHE.get(cache_key) if cache_key is not None else None

        if cached is not None:
            expires_at, payload = cached

            if expires_at > now:
                _GEO_RESPONSE_CACHE.move_to_end(
                    cache_key
                )
                return deepcopy(payload)

            del _GEO_RESPONSE_CACHE[cache_key]

        log_context = _private_geo_request.set(private)
        try:
            client = (
                self.client
                or _get_geo_http_client()
            )
            async with geocoding_request_slot(self.base_url):
                response = await client.get(
                    f"{self.base_url}{path}",
                    params=params,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            if private:
                raise GeoProviderError("Nominatim location request failed.") from None
            raise GeoProviderError(f"Nominatim request failed: {exc}") from exc
        finally:
            _private_geo_request.reset(log_context)

        if cache_key is not None and GEO_RESPONSE_CACHE_TTL_SECONDS > 0:
            _GEO_RESPONSE_CACHE[cache_key] = (
                (
                    now
                    + GEO_RESPONSE_CACHE_TTL_SECONDS
                ),
                deepcopy(payload),
            )
            _GEO_RESPONSE_CACHE.move_to_end(
                cache_key
            )

            while (
                len(_GEO_RESPONSE_CACHE)
                > GEO_RESPONSE_CACHE_MAX_ENTRIES
            ):
                _GEO_RESPONSE_CACHE.popitem(
                    last=False
                )

        return payload

    def _candidate_from_payload(self, payload: dict[str, Any]) -> GeoPlaceCandidate | None:
        address = payload.get("address") or {}
        display_name = str(payload.get("display_name") or "").strip()
        name = self._address_name(address) or str(payload.get("name") or "").strip()

        if not name and display_name:
            name = display_name.split(",", 1)[0].strip()

        country_name = str(address.get("country") or "").strip()
        country_code = str(address.get("country_code") or "").strip().upper()[:2]

        try:
            latitude = float(payload["lat"])
            longitude = float(payload["lon"])
        except (KeyError, TypeError, ValueError):
            return None

        if not name or not country_name or len(country_code) != 2:
            return None

        return GeoPlaceCandidate(
            name=name,
            country_name=country_name,
            country_code=country_code,
            latitude=latitude,
            longitude=longitude,
            display_name=display_name or f"{name}, {country_name}",
            provider="nominatim",
            place_id=str(payload["place_id"]) if payload.get("place_id") is not None else None,
            osm_type=str(payload["osm_type"]) if payload.get("osm_type") is not None else None,
            osm_id=str(payload["osm_id"]) if payload.get("osm_id") is not None else None,
            place_type=str(payload.get("type") or payload.get("category") or ""),
            localized_names=localized_place_names(payload.get("namedetails"), prefix="name:"),
        )

    def _address_name(self, address: dict[str, Any]) -> str | None:
        for key in (
            "city",
            "town",
            "village",
            "hamlet",
            "suburb",
            "municipality",
            "county",
            "state_district",
        ):
            value = str(address.get(key) or "").strip()
            if value:
                return value

        return None