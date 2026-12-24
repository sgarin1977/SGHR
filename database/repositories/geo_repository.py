from unicodedata import normalize
from uuid import UUID

from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import City, Country
from services.geo_provider import (
    CITY_NAME_LANGUAGES, GeoPlaceCandidate, distance_km, localized_place_names,
)


def city_name_matches(normalized_name):
    fields = (
        City.name, City.name_ru, City.name_en, City.name_pt, City.name_es,
        City.name_uk, City.name_pl, City.name_de, City.name_nl,
    )
    return or_(*(func.lower(func.trim(field)) == normalized_name for field in fields))


class GeoRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_active_country_names(self, *, language, excluded_country_codes=()):
        country = Country.__table__.c
        translation = country[f"name_{language}"].label("translated_name")
        statement = select(country.id, country.code, country.name, translation).where(
            country.is_active.is_(True)
        )
        if excluded_country_codes:
            statement = statement.where(func.upper(func.trim(country.code)).not_in(excluded_country_codes))
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings())

    async def list_active_place_options(
        self, *, country_id, query, offset, limit, language=None, excluded_country_codes=(),
    ):
        countries, cities = Country.__table__, City.__table__
        places = countries if country_id is None else cities
        place = places.c
        name = place.name
        if country_id is not None and language is not None:
            recorded = place.metadata["localized_names"][language].as_string()
            name = func.coalesce(
                func.nullif(func.trim(place[f"name_{language}"]), ""),
                func.nullif(func.trim(recorded), ""),
                place.name,
            )

        statement = select(place.id, name.label("name")).select_from(places).where(place.is_active.is_(True))
        if country_id is not None:
            statement = statement.join(countries, place.country_id == countries.c.id).where(
                countries.c.id == country_id, countries.c.is_active.is_(True),
            )
        if excluded_country_codes:
            statement = statement.where(func.upper(func.trim(countries.c.code)).not_in(excluded_country_codes))
        if query:
            match = name.icontains(query, autoescape=True)
            if country_id is not None:
                aliases = (
                    place.name,
                    *(place[f"name_{lang}"] for lang in CITY_NAME_LANGUAGES),
                    *(place.metadata["localized_names"][lang].as_string() for lang in CITY_NAME_LANGUAGES),
                )
                match = or_(match, *(alias.icontains(query, autoescape=True) for alias in aliases))
            statement = statement.where(match)
        statement = statement.order_by(func.lower(name), place.id).offset(offset).limit(limit)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings())

    async def find_city_alternatives(self, *, country_id, query, language, excluded_country_codes):
        countries, cities = Country.__table__, City.__table__
        country, city = countries.c, cities.c
        metadata_names = city.metadata["localized_names"]
        aliases = (
            city.name,
            *(city[f"name_{lang}"] for lang in CITY_NAME_LANGUAGES),
            *(metadata_names[lang].as_string() for lang in CITY_NAME_LANGUAGES),
        )
        city_name = func.coalesce(
            func.nullif(func.trim(city[f"name_{language}"]), ""),
            func.nullif(func.trim(metadata_names[language].as_string()), ""),
            city.name,
        )
        name = func.lower(literal(normalize("NFC", query.strip())))
        statement = select(
            city.id.label("city_id"), city_name.label("city_name"),
            country.id.label("country_id"), country.code,
            country.name.label("country_name"), country[f"name_{language}"].label("country_translation"),
        ).select_from(cities.join(countries, city.country_id == country.id)).where(
            city.is_active.is_(True), country.is_active.is_(True),
            func.upper(func.trim(country.code)).not_in(excluded_country_codes),
            or_(*(func.lower(func.trim(alias)) == name for alias in aliases)),
        )
        if country_id is not None:
            statement = statement.where(country.id != country_id)
        statement = statement.order_by(func.lower(city_name), country.id, city.id).limit(5)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings())


    async def get_active_country(self, country_id: UUID, *, lock=False) -> Country | None:
        statement = select(Country).where(Country.id == country_id, Country.is_active.is_(True))
        if lock:
            statement = statement.with_for_update(key_share=True).execution_options(populate_existing=True)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def get_country_by_code(self, code: str) -> Country | None:
        normalized_code = (code or "").strip().upper()[:2]
        if not normalized_code:
            return None

        result = await self.session.execute(
            select(Country).where(func.upper(Country.code) == normalized_code)
        )
        return result.scalar_one_or_none()

    async def get_city_by_country_name_and_coordinates(
        self,
        *,
        country_id: UUID,
        name: str,
        latitude: float,
        longitude: float,
    ) -> City | None:
        normalized_name = (name or "").strip()
        if not normalized_name:
            return None

        result = await self.session.execute(
            select(City).where(
                City.country_id == country_id,
                func.lower(City.name) == normalized_name.lower(),
                City.latitude == latitude,
                City.longitude == longitude,
            )
        )
        return result.scalar_one_or_none()

    async def get_city_by_country_and_name(
        self,
        *,
        country_id: UUID,
        name: str,
    ) -> City | None:
        normalized_name = (
            name or ""
        ).strip().lower()

        if not normalized_name:
            return None

        statement = select(City).where(
            City.country_id == country_id,
            city_name_matches(normalized_name),
        )
        active = await self.session.execute(statement.where(City.is_active.is_(True)))
        city = active.scalar_one_or_none()
        if city is not None:
            return city

        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def find_city_by_provider_metadata(
        self,
        *,
        provider: str,
        osm_type: str | None,
        osm_id: str | None,
        place_id: str | None,
    ) -> City | None:
        identifier_conditions = []

        if osm_id:
            osm_conditions = [
                City.extra_metadata[
                    "osm_id"
                ].astext
                == str(osm_id)
            ]

            if osm_type:
                osm_conditions.append(
                    City.extra_metadata[
                        "osm_type"
                    ].astext
                    == str(osm_type)
                )

            identifier_conditions.append(
                and_(*osm_conditions)
            )

        if place_id:
            identifier_conditions.append(
                City.extra_metadata[
                    "place_id"
                ].astext
                == str(place_id)
            )

        if not identifier_conditions:
            return None

        result = await self.session.execute(
            select(City)
            .where(
                City.extra_metadata[
                    "provider"
                ].astext
                == provider,
                or_(*identifier_conditions),
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _normalize_language(
        language: str | None,
    ) -> str:
        normalized = (
            language or ""
        ).strip().lower()

        if normalized in {
            "ru",
            "en",
            "pt",
            "es",
            "uk",
            "pl",
            "de",
            "nl",
        }:
            return normalized

        return "ru"

    @classmethod
    def _apply_localized_name(
        cls,
        entity: City | Country,
        *,
        language: str | None,
        name: str,
        display_name: str | None = None,
    ) -> None:
        normalized_language = (
            cls._normalize_language(language)
        )
        cleaned_name = (name or "").strip()

        if not cleaned_name:
            return

        setattr(
            entity,
            f"name_{normalized_language}",
            cleaned_name,
        )

        metadata = dict(
            entity.extra_metadata or {}
        )

        stored_names = metadata.get(
            "localized_names"
        )
        localized_names = (
            dict(stored_names)
            if isinstance(stored_names, dict)
            else {}
        )
        localized_names[
            normalized_language
        ] = cleaned_name
        metadata["localized_names"] = (
            localized_names
        )

        cleaned_display_name = (
            display_name or ""
        ).strip()

        if cleaned_display_name:
            stored_display_names = metadata.get(
                "localized_display_names"
            )
            localized_display_names = (
                dict(stored_display_names)
                if isinstance(
                    stored_display_names,
                    dict,
                )
                else {}
            )
            localized_display_names[
                normalized_language
            ] = cleaned_display_name
            metadata[
                "localized_display_names"
            ] = localized_display_names

        entity.extra_metadata = metadata

    async def ensure_country(
        self,
        candidate: GeoPlaceCandidate,
        *,
        language: str = "ru",
    ) -> Country:
        country = await self.get_country_by_code(
            candidate.country_code
        )

        if country:
            if not country.is_active:
                country.is_active = True

            metadata = dict(
                country.extra_metadata or {}
            )
            metadata.setdefault(
                "provider",
                candidate.provider,
            )
            metadata.setdefault(
                "source",
                "geo_provider",
            )
            metadata.setdefault(
                "display_name",
                candidate.country_name,
            )
            country.extra_metadata = metadata

            self._apply_localized_name(
                country,
                language=language,
                name=candidate.country_name,
                display_name=(
                    candidate.country_name
                ),
            )
            return country

        country = Country(
            code=(
                candidate.country_code
                .upper()[:2]
            ),
            name=candidate.country_name,
            is_active=True,
            extra_metadata={
                "provider": candidate.provider,
                "source": "geo_provider",
                "display_name": (
                    candidate.country_name
                ),
            },
        )

        self._apply_localized_name(
            country,
            language=language,
            name=candidate.country_name,
            display_name=candidate.country_name,
        )

        self.session.add(country)
        await self.session.flush()
        return country

    def _fill_city_names(self, city, candidate, *, language):
        selected_language = self._normalize_language(language)
        labels = localized_place_names(candidate.localized_names)
        if candidate.provider != "nominatim":
            labels.setdefault(selected_language, candidate.name)

        metadata = city.extra_metadata or {}
        recorded = metadata.get("localized_names")
        recorded = recorded if isinstance(recorded, dict) else {}
        for lang, supplied in labels.items():
            if (getattr(city, f"name_{lang}", None) or "").strip():
                continue
            previous = recorded.get(lang)
            value = previous.strip() if isinstance(previous, str) else ""
            self._apply_localized_name(
                city, language=lang, name=value or supplied,
                display_name=candidate.display_name if lang == selected_language else None,
            )

    async def find_nominatim_settlement(self, *, country_id, candidate):
        metadata = City.extra_metadata
        same_osm = and_(
            metadata["provider"].as_string() == "nominatim",
            metadata["osm_type"].as_string() == candidate.osm_type,
            metadata["osm_id"].as_string() == candidate.osm_id,
        )
        # A 2 km match cannot differ by more than 0.02 degrees of latitude.
        latitude = candidate.latitude
        result = await self.session.execute(
            select(City, same_osm.label("same_osm")).where(
                City.country_id == country_id,
                or_(same_osm, City.latitude.between(latitude - 0.02, latitude + 0.02)),
            ).order_by(City.id)
        )
        names = {self._settlement_name(name) for name in (
            candidate.name, *candidate.localized_names.values(),
        )}
        nearby = []
        inactive = excluded_osm = False
        for city, exact in result:
            details = city.extra_metadata or {}
            if details.get("city_catalog_excluded") is True:
                excluded_osm = excluded_osm or bool(exact)
                continue
            if exact and city.is_active:
                return city
            if exact:
                inactive = True
            if city.latitude is None or city.longitude is None:
                continue
            local_names = (
                city.name,
                *(getattr(city, f"name_{lang}") for lang in CITY_NAME_LANGUAGES),
                *localized_place_names(details.get("localized_names")).values(),
            )
            if not any(name and self._settlement_name(name) in names for name in local_names):
                continue
            if distance_km(latitude, candidate.longitude, float(city.latitude), float(city.longitude)) > 2:
                continue
            if city.is_active:
                nearby.append(city)
            else:
                inactive = True

        if excluded_osm or len(nearby) > 1 or (inactive and not nearby):
            raise ValueError("City result is unavailable.")
        return nearby[0] if nearby else None

    @staticmethod
    def _settlement_name(value):
        return " ".join(normalize("NFC", value).casefold().split())

    async def ensure_nominatim_settlement(self, *, country, candidate, language):
        city = await self.find_nominatim_settlement(country_id=country.id, candidate=candidate)
        if city is None:
            return await self._insert_city(country=country, candidate=candidate, language=language)
        if city.latitude is None:
            city.latitude = candidate.latitude
        if city.longitude is None:
            city.longitude = candidate.longitude
        self._fill_city_names(city, candidate, language=language)
        return city

    async def ensure_city(
        self,
        *,
        country: Country,
        candidate: GeoPlaceCandidate,
        language: str = "ru",
    ) -> City:
        by_provider = (
            await self.find_city_by_provider_metadata(
                provider=candidate.provider,
                osm_type=candidate.osm_type,
                osm_id=candidate.osm_id,
                place_id=candidate.place_id,
            )
        )

        if by_provider:
            if not by_provider.is_active:
                by_provider.is_active = True

            if by_provider.latitude is None:
                by_provider.latitude = (
                    candidate.latitude
                )

            if by_provider.longitude is None:
                by_provider.longitude = (
                    candidate.longitude
                )

            self._fill_city_names(by_provider, candidate, language=language)
            return by_provider

        by_name = (
            await self.get_city_by_country_and_name(
                country_id=country.id,
                name=candidate.name,
            )
        )

        if by_name:
            metadata = dict(
                by_name.extra_metadata or {}
            )
            metadata.setdefault(
                "provider",
                candidate.provider,
            )
            metadata.setdefault(
                "source",
                "geo_provider",
            )
            metadata.setdefault(
                "place_id",
                candidate.place_id,
            )
            metadata.setdefault(
                "osm_type",
                candidate.osm_type,
            )
            metadata.setdefault(
                "osm_id",
                candidate.osm_id,
            )
            metadata.setdefault(
                "place_type",
                candidate.place_type,
            )
            metadata.setdefault(
                "display_name",
                candidate.display_name,
            )
            by_name.extra_metadata = metadata

            if by_name.latitude is None:
                by_name.latitude = (
                    candidate.latitude
                )

            if by_name.longitude is None:
                by_name.longitude = (
                    candidate.longitude
                )

            if not by_name.is_active:
                by_name.is_active = True

            self._fill_city_names(by_name, candidate, language=language)
            return by_name

        return await self._insert_city(country=country, candidate=candidate, language=language)

    async def _insert_city(self, *, country, candidate, language):
        city = City(
            country_id=country.id,
            name=candidate.name,
            latitude=candidate.latitude,
            longitude=candidate.longitude,
            is_active=True,
            extra_metadata={
                "provider": candidate.provider,
                "source": "geo_provider",
                "place_id": candidate.place_id,
                "osm_type": candidate.osm_type,
                "osm_id": candidate.osm_id,
                "place_type": (
                    candidate.place_type
                ),
                "display_name": (
                    candidate.display_name
                ),
            },
        )

        self._fill_city_names(city, candidate, language=language)

        self.session.add(city)
        await self.session.flush()
        return city

# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1

# MARKETPLACE_JOB_CITY_PHRASE_V1
