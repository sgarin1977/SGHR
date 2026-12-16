"""Read the Platform geography used in rental filters and publication."""
from dataclasses import dataclass
from functools import lru_cache
import gettext
from uuid import UUID

import pycountry
from pydantic import BaseModel

from database.repositories.geo_repository import GeoRepository
from database.repositories.marketplace_rental_listings import RENTAL_EXCLUDED_COUNTRY_CODES
from services.api_platform_principal import ApiPlatformPrincipal
from services.geo_provider import NominatimGeoProvider


@lru_cache(maxsize=8)
def translated_country_names(language):
    catalog = gettext.translation(
        "iso3166-1", pycountry.LOCALES_DIR, languages=[language], fallback=True,
    )
    names = {}
    for country in pycountry.countries:
        label = catalog.gettext(country.name)
        if language == "en" or label != country.name:
            names[country.alpha_2] = label
    return names


def localized_country_options(rows, *, language, query, offset, limit):
    names = translated_country_names(language)
    english_names = translated_country_names("en")
    needle = (query or "").casefold()
    options = []
    for row in rows:
        code = row["code"].strip().upper()
        preferred = (row["translated_name"] or "").strip()
        canonical = row["name"]
        english = english_names.get(code, "")
        localized = names.get(code)
        if localized and (not preferred or preferred.casefold() == english.casefold()):
            preferred = localized
        label = preferred or canonical
        if needle and not any(needle in name.casefold() for name in (label, canonical, english)):
            continue
        options.append({"id": row["id"], "name": label})
    options.sort(key=lambda item: (item["name"].casefold(), item["id"]))
    return options[offset:offset + limit]


class RentalLocationItem(BaseModel):
    id: UUID
    name: str


@dataclass(frozen=True)
class RentalLocationPage:
    items: tuple[RentalLocationItem, ...]
    next_page: int | None


class RentalCityAlternative(BaseModel):
    country: RentalLocationItem
    city: RentalLocationItem


class VacancyPhrasePlace(BaseModel):
    role_query: str
    places: tuple[RentalCityAlternative, ...]


def vacancy_phrase_suffixes(query):
    words = query.split()
    prepositions = {"в", "у", "in", "em", "en", "w", "we", "à"}
    for index in range(max(1, len(words) - 5), len(words)):
        if words[index].casefold() in prepositions:
            continue
        has_preposition = index > 1 and words[index - 1].casefold() in prepositions
        role = " ".join(words[:index - int(has_preposition)]).rstrip(", ")
        city = " ".join(words[index:]).strip(", ")
        if not role or len(city) < 2:
            continue
        yield role, city
        # A locative ending is tried only if the shortened form is in the city directory.
        if (
            has_preposition and words[index - 1].casefold() in {"в", "у"}
            and len(city) >= 4 and city[-1].lower() in {"і", "е"}
            and city[-2].lower() in "бвгґджзклмнпрстфхцчшщ"
        ):
            yield role, city[:-1]


class RentalCityCandidate(BaseModel):
    key: str
    label: str


class MarketplaceRentalLocationService:
    def __init__(self, session):
        self.repository = GeoRepository(session)

    async def _search_external_cities(self, *, country_id, query, language):
        country = await self.repository.get_active_country(country_id)
        code = country.code.strip().upper() if country else ""
        if not code or code in RENTAL_EXCLUDED_COUNTRY_CODES:
            return code, {}
        matches = await NominatimGeoProvider().search(
            query=query, language=language, country_code=code, limit=5,
        )
        candidates = {}
        for place in matches:
            if (
                place.provider != "nominatim" or place.country_code != code
                or place.osm_type not in ("node", "way", "relation")
                or place.place_type not in ("city", "town", "village", "hamlet")
                or not place.osm_id or not place.osm_id.isascii() or not place.osm_id.isdecimal()
                or not (-90 <= place.latitude <= 90 and -180 <= place.longitude <= 180)
            ):
                continue
            candidates.setdefault(f"{place.osm_type}:{place.osm_id}", place)
        return code, candidates

    async def city_alternatives(self, *, principal, country_id, query, language):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise PermissionError("Marketplace user is unavailable.")
        rows = await self.repository.find_city_alternatives(
            country_id=country_id, query=query, language=language,
            excluded_country_codes=RENTAL_EXCLUDED_COUNTRY_CODES,
        )
        countries = {
            row["country_id"]: {
                "id": row["country_id"], "code": row["code"], "name": row["country_name"],
                "translated_name": row["country_translation"],
            }
            for row in rows
        }
        names = {
            country["id"]: country["name"]
            for country in localized_country_options(countries.values(), language=language, query=None, offset=0, limit=5)
        }
        return tuple(
            RentalCityAlternative(
                city=RentalLocationItem(id=row["city_id"], name=row["city_name"]),
                country=RentalLocationItem(id=row["country_id"], name=names[row["country_id"]]),
            )
            for row in rows
        )


    async def resolve_vacancy_phrase(self, *, principal, query, language):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise PermissionError("Marketplace user is unavailable.")
        for role, city in vacancy_phrase_suffixes(query):
            places = await self.city_alternatives(
                principal=principal, country_id=None, query=city, language=language,
            )
            if places:
                return VacancyPhrasePlace(role_query=role, places=places)
        return None


    async def discover_cities(self, *, principal, country_id, query, language):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise PermissionError("Marketplace user is unavailable.")
        _, candidates = await self._search_external_cities(
            country_id=country_id, query=query, language=language,
        )
        found = []
        seen_city_ids = set()
        for key, place in candidates.items():
            try:
                city = await self.repository.find_nominatim_settlement(
                    country_id=country_id, candidate=place,
                )
            except ValueError:
                continue
            if city is not None:
                if city.id in seen_city_ids:
                    continue
                seen_city_ids.add(city.id)
            found.append(RentalCityCandidate(key=key, label=place.display_name[:160]))
        return tuple(found)

    async def confirm_city(self, *, principal, country_id, query, language, key):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise PermissionError("Marketplace user is unavailable.")
        code, candidates = await self._search_external_cities(
            country_id=country_id, query=query, language=language,
        )
        place = candidates.get(key)
        if place is None:
            raise ValueError("City result is unavailable.")
        country = await self.repository.get_active_country(country_id, lock=True)
        if country is None or country.code.strip().upper() != code:
            raise ValueError("Country is unavailable.")
        city = await self.repository.ensure_nominatim_settlement(
            country=country, candidate=place, language=language,
        )
        if city.country_id != country_id:
            raise ValueError("City belongs to another country.")
        name = (getattr(city, f"name_{language}", None) or "").strip() or city.name
        result = RentalLocationItem(id=city.id, name=name)
        await self.repository.session.commit()
        return result

    async def read(self, *, principal, country_id, query, page, limit, language=None):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise PermissionError("Marketplace user is unavailable.")
        if type(page) is not int or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Invalid rental geography page.")
        if not 0 <= page < (2**63 - 1) // limit:
            raise ValueError("Invalid rental geography page.")
        offset = page * limit
        if country_id is None and language is not None:
            rows = await self.repository.list_active_country_names(
                language=language, excluded_country_codes=RENTAL_EXCLUDED_COUNTRY_CODES,
            )
            rows = localized_country_options(
                rows, language=language, query=query, offset=offset, limit=limit + 1,
            )
        else:
            rows = await self.repository.list_active_place_options(
                country_id=country_id, query=query, offset=offset, limit=limit + 1,
                language=language, excluded_country_codes=RENTAL_EXCLUDED_COUNTRY_CODES,
            )
        return RentalLocationPage(
            items=tuple(RentalLocationItem.model_validate(row) for row in rows[:limit]),
            next_page=page + 1 if len(rows) > limit else None,
        )

# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1

# MARKETPLACE_JOB_CITY_PHRASE_V1
