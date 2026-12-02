"""CON-030A geographic suggestions with separate local Platform references."""
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import Boolean, Column, MetaData, String, Table, Uuid, create_engine, insert, select
from sqlalchemy.orm import Session

from database.repositories.construction.construction_price_books import PriceBookReferenceRepository
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_tax_profiles import LocalSession, case
from test_construction_03_price_books import begin, books, create as create_book
from test_construction_03_project_price_book import select_book, selection_case, selection_events

AS_OF = date(2027, 6, 1)


@pytest.fixture
def recommendations(selection_case):
    c = selection_case
    metadata = MetaData()
    countries = Table(
        "countries", metadata, Column("id", Uuid, primary_key=True),
        Column("code", String(2)), Column("is_active", Boolean),
    )
    cities = Table(
        "cities", metadata, Column("id", Uuid, primary_key=True), Column("country_id", Uuid),
        Column("is_active", Boolean), Column("name", String),
        *(Column(f"name_{code}", String) for code in ("ru", "en", "pt", "es", "uk", "pl", "de", "nl")),
    )
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    c.ref_cities = cities
    c.sync.execute(c.projects.update().values(country_code="PT", region=" Lisboa ", city=" Lisbon "))
    c.sync.commit()
    try:
        with Session(engine) as platform:
            platform.execute(insert(countries), {"id": c.country, "code": "pt", "is_active": True})
            platform.execute(insert(cities), {
                "id": c.city, "country_id": c.country, "is_active": True, "name": "Lisboa", "name_en": "Lisbon",
            })
            platform.commit()
            c.platform = platform
            c.selection.references = PriceBookReferenceRepository(LocalSession(platform))
            yield c
    finally:
        engine.dispose()


async def recommend(c, **options):
    begin(c)
    return await c.selection.recommend(actor=c.actor, project_id=c.project_id, as_of=AS_OF, **options)


@pytest.mark.asyncio
async def test_geo_recommendation_is_ordered_scoped_and_read_only(recommendations):
    c = recommendations
    country = await create_book(c, name="Country")
    region = await create_book(c, name="Region", region_name="LISBOA")
    city = await create_book(c, name="City", country_id=None, city_id=c.city, valid_until=AS_OF)
    elsewhere = await create_book(c, name="Elsewhere", region_name="Other")
    await create_book(c, name="Old", valid_from=date(2026, 1, 1), valid_until=date(2026, 12, 31))
    await create_book(c, name="Future", valid_from=date(2027, 6, 2))
    await create_book(c, name="Disabled", active=False)
    foreign = await create_book(c, name="Foreign")
    currency = c.books.metadata.tables["currencies"]
    c.sync.execute(currency.update().where(currency.c.code == "USD").values(is_active=True))
    c.sync.execute(c.books.update().where(c.books.c.id == foreign.id).values(tenant_id=c.foreign))
    c.sync.commit()
    await create_book(c, name="Other currency", currency="USD")
    await select_book(c, elsewhere.id)

    commits = c.session.commits
    page = await recommend(c)
    assert page.project_id == c.project_id and page.row_version == 2 and page.as_of == AS_OF
    assert [(item.id, item.geographic_match) for item in page.items] == [
        (city.id, "CITY"), (region.id, "REGION"), (country.id, "COUNTRY"),
    ]
    assert (await recommend(c, limit=1)).items == page.items[:1]
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() == elsewhere.id
    assert len(selection_events(c)) == 1 and c.session.commits == commits


@pytest.mark.asyncio
async def test_ambiguous_active_city_falls_back_to_matching_region(recommendations):
    c = recommendations
    region = await create_book(c, region_name="Lisboa")
    await create_book(c, name="City", country_id=None, city_id=c.city)
    c.platform.execute(insert(c.ref_cities), {
        "id": uuid4(), "country_id": c.country, "is_active": True, "name": "Another city", "name_en": "Lisbon",
    })
    c.platform.commit()
    assert [(item.id, item.geographic_match) for item in (await recommend(c)).items] == [(region.id, "REGION")]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["country_code", "currency"])
async def test_unknown_geography_or_currency_produces_no_inferred_selection(recommendations, field):
    c = recommendations
    await create_book(c)
    c.sync.execute(c.projects.update().values({field: None}))
    c.sync.commit()
    assert (await recommend(c)).items == ()
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["permission_revoked", "location_changed"])
async def test_recommendation_rechecks_authority_and_source_after_reference_read(recommendations, monkeypatch, scenario):
    c = recommendations
    await create_book(c)
    lookup = c.selection.references.resolve_project_geography

    async def changed(**kwargs):
        result = await lookup(**kwargs)
        if scenario == "permission_revoked":
            c.membership = False
        else:
            c.sync.execute(c.projects.update().values(region="Changed", row_version=2))
        return result

    monkeypatch.setattr(c.selection.references, "resolve_project_geography", changed)
    expected = ConstructionPermissionDeniedError if scenario == "permission_revoked" else ConstructionRowVersionConflictError
    with pytest.raises(expected):
        await recommend(c)
    assert c.sync.execute(select(c.projects.c.price_book_id)).scalar_one() is None
