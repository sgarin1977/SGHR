"""Tenant price-book persistence and shared Platform reference reads."""
from sqlalchemy import and_, func, select

from database.models import City, ConstructionPriceBook, Country, PlatformCurrency
from database.repositories.geo_repository import city_name_matches
from database.repositories.construction.construction_organization_work_items import (
    ConstructionTenantCatalogRepository,
)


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
