"""Tenant price-book persistence and shared Platform reference reads."""
from sqlalchemy import and_, func, or_, select

from database.models import City, ConstructionPriceBook, Country, PlatformCurrency
from database.repositories.geo_repository import city_name_matches
from services.geo_provider import CITY_NAME_LANGUAGES
from database.repositories.construction.construction_organization_work_items import (
    ConstructionTenantCatalogRepository,
)


def display_place_name(columns, language, *, city=False):
    canonical = func.nullif(func.trim(columns.name), "")
    if language not in CITY_NAME_LANGUAGES:
        return canonical
    localized = func.nullif(func.trim(columns[f"name_{language}"]), "")
    if city:
        recorded = columns.metadata["localized_names"][language].as_string()
        return func.coalesce(localized, func.nullif(func.trim(recorded), ""), canonical)
    return func.coalesce(localized, canonical)


class ConstructionPriceBookRepository(ConstructionTenantCatalogRepository):
    def __init__(self, session):
        super().__init__(session, table=ConstructionPriceBook.__table__)


class PriceBookReferenceRepository:
    def __init__(self, platform_session):
        self.session = platform_session

    async def resolve_project_geography(self, *, country_code, city_name):
        countries = (
            await self.session.execute(
                select(Country.id).where(func.upper(Country.code) == country_code, Country.is_active.is_(True)).limit(2)
            )
        ).scalars().all()
        if len(countries) != 1:
            return None, None
        country = countries[0]
        if city_name is None:
            return country, None
        cities = (
            await self.session.execute(
                select(City.id).where(
                    City.country_id == country, City.is_active.is_(True), city_name_matches(city_name),
                ).limit(2)
            )
        ).scalars().all()
        return country, cities[0] if len(cities) == 1 else None

    async def read_geography(self, *, country_id, city_id, language):
        locale = (language or "").lower().replace("_", "-").split("-", 1)[0]
        country, city = Country.__table__.c, City.__table__.c
        statement = select(
            country.id.label("country_id"), display_place_name(country, locale).label("country_name"),
        ).select_from(Country.__table__)
        if city_id is None:
            statement = statement.where(country.id == country_id)
        else:
            statement = statement.add_columns(
                city.id.label("city_id"), display_place_name(city, locale, city=True).label("city_name"),
            ).join(City.__table__, city.country_id == country.id).where(city.id == city_id)
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        if row is None or row["country_name"] is None or city_id is not None and row["city_name"] is None:
            return None
        return dict(row)

    async def list_places(self, *, country_id, query, offset, limit, language):
        locale = (language or "").lower().replace("_", "-").split("-", 1)[0]
        countries, cities = Country.__table__, City.__table__
        is_city = country_id is not None
        table = cities if is_city else countries
        place = table.c
        name = display_place_name(place, locale, city=is_city)
        statement = select(place.id, name.label("name")).select_from(table).where(
            place.is_active.is_(True), name.is_not(None),
        )
        if is_city:
            statement = statement.join(countries, place.country_id == countries.c.id).where(
                countries.c.id == country_id, countries.c.is_active.is_(True),
            )
        if query:
            matches = [name.icontains(query, autoescape=True), place.name.icontains(query, autoescape=True)]
            if not is_city:
                matches.append(place.code.icontains(query, autoescape=True))
            statement = statement.where(or_(*matches))
        statement = statement.order_by(func.lower(name), place.id).offset(offset).limit(limit)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings())

    async def are_active(self, *, currency, country_id, city_id):
        currency_exists = select(PlatformCurrency.code).where(
            PlatformCurrency.code == currency, PlatformCurrency.is_active.is_(True),
        ).exists()
        location = select(Country.id).where(Country.is_active.is_(True))
        if city_id is None:
            location = location.where(Country.id == country_id)
        else:
            location = location.join(City, City.country_id == Country.id).where(
                City.id == city_id, City.is_active.is_(True),
            )
        statement = select(and_(currency_exists, location.exists())).execution_options(autoflush=False)
        return (await self.session.execute(statement)).scalar_one() is True
