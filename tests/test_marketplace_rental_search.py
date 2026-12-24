"""Exercise rental filters with local SQLite rows."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import Boolean, Column, Date, DateTime, Integer, JSON, MetaData, Numeric, Table, Text, Uuid, create_engine, func, insert, select, text
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator

from database.models import MarketplaceRentalListing
from database.repositories.marketplace_rental_listings import MarketplaceRentalListingRepository
from services.api_platform_principal import ApiPlatformPrincipal, ApiPlatformPrincipalService
from services.marketplace_rental_publication import (
    MarketplaceRentalPublicationService, OwnedRentalListingConflict, OwnedRentalListingNotFound,
    RentalPublicationAccessError, RentalPublicationValidationError,
)
from services.marketplace_rental_search import (
    MarketplaceRentalSearchService, RentalSearchAccessError, RentalSearchValidationError,
)


def identifier(number):
    return UUID(int=number)


class LocalUTC(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_result_value(self, value, dialect):
        return None if value is None else value.replace(tzinfo=timezone.utc)


def principal(number=12):
    return ApiPlatformPrincipal(user_id=identifier(number))


def filters(**extra):
    return {"country_id": identifier(1), "city_id": identifier(3), **extra}


@pytest.fixture
def rental_database():
    metadata = MetaData()
    place_languages = ("de", "en", "nl", "pl", "pt", "ru", "uk")
    countries = Table(
        "countries", metadata, Column("id", Uuid, primary_key=True), Column("is_active", Boolean),
        Column("code", Text, nullable=False),
        Column("name", Text, server_default=text("'Portugal'")),
        *(Column(f"name_{language}", Text) for language in place_languages),
    )
    cities = Table(
        "cities", metadata, Column("id", Uuid, primary_key=True), Column("country_id", Uuid),
        Column("is_active", Boolean),
        Column("name", Text, server_default=text("'Lisbon'")),
        *(Column(f"name_{language}", Text) for language in place_languages),
        Column("metadata", JSON),
    )
    listings = Table(
        "marketplace_rental_listings", metadata,
        Column("id", Uuid, primary_key=True), Column("city_id", Uuid),
        Column("property_type", Text), Column("rental_term", Text), Column("description", Text),
        Column("public_contact", Text), Column("price_text", Text), Column("status", Text), Column("owner_user_id", Uuid),
        Column("photo_storage_path", Text),
        Column("district", Text), Column("room_count", Integer), Column("area_m2", Numeric),
        Column("price_amount", Numeric), Column("price_currency", Text), Column("price_period", Text),
        Column("created_at", LocalUTC(), server_default=func.now()),
        Column("updated_at", LocalUTC(), server_default=func.now()),
        Column("row_version", Integer, server_default=text("1")),
    )
    bookings = Table(
        "marketplace_rental_bookings", metadata,
        Column("id", Uuid, primary_key=True), Column("listing_id", Uuid),
        Column("check_in", Date), Column("check_out", Date), Column("status", Text),
    )
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.execute(insert(countries), [
                {"id": identifier(1), "is_active": True, "code": "PT"},
                {"id": identifier(2), "is_active": False, "code": "DE"},
                {"id": identifier(6), "is_active": True, "code": "ES"},
                {"id": identifier(7), "is_active": True, "code": "ru"},
            ])
            session.execute(insert(cities), [
                {"id": identifier(3), "country_id": identifier(1), "is_active": True},
                {"id": identifier(4), "country_id": identifier(1), "is_active": False},
                {"id": identifier(5), "country_id": identifier(2), "is_active": True},
                {"id": identifier(8), "country_id": identifier(7), "is_active": True},
            ])
            values = {
                "city_id": identifier(3), "property_type": "apartment",
                "rental_term": "under_one_month", "description": None, "public_contact": "stored-contact",
                "status": "published", "created_at": datetime(2026, 11, 24, tzinfo=timezone.utc),
            }
            session.execute(insert(listings), [
                {"id": identifier(30), **values},
                {"id": identifier(31), **(values | {"property_type": "house"})},
                {"id": identifier(32), **(values | {"rental_term": "three_months_to_one_year"})},
                {"id": identifier(33), **(values | {"status": "withdrawn"})},
                {"id": identifier(35), **(values | {"city_id": identifier(4)})},
                {"id": identifier(36), **(values | {"city_id": identifier(5)})},
                {"id": identifier(37), **(values | {"city_id": identifier(8)})},
            ])
            session.commit()
            adapter = SimpleNamespace(
                execute=AsyncMock(side_effect=session.execute),
                commit=AsyncMock(side_effect=session.commit),
                rollback=AsyncMock(side_effect=session.rollback),
            )
            repository = MarketplaceRentalListingRepository(adapter)
            repository.listings, repository.cities, repository.countries = listings, cities, countries
            repository.bookings = bookings
            yield session, adapter, repository
    finally:
        engine.dispose()


@pytest.fixture
def service(rental_database):
    _, adapter, repository = rental_database
    return MarketplaceRentalSearchService(adapter, repository=repository)


@pytest.mark.asyncio
async def test_both_users_see_the_same_published_listings(service):
    selected = filters(property_type="apartment", rental_term="under_one_month")
    result = await service.search(principal=principal(), filters=selected)
    another_user = await service.search(principal=principal(13), filters=selected)
    assert another_user.items == result.items
    item, = result.items
    assert item.id == identifier(30) and item.country_id == identifier(1)
    assert item.created_at.utcoffset().total_seconds() == 0
    assert "public_contact" not in item.model_dump()


@pytest.mark.asyncio
async def test_unfiltered_results_have_stable_order_and_next_page(service):
    first = await service.search(principal=principal(), filters=filters(), limit=2)
    second = await service.search(principal=principal(), filters=filters(), page=first.next_page, limit=2)
    assert [item.id for item in first.items] == [identifier(32), identifier(31)]
    assert first.next_page == 1
    assert [item.id for item in second.items] == [identifier(30)] and second.next_page is None


@pytest.mark.asyncio
@pytest.mark.parametrize("country,city", [(6, 3), (1, 4), (2, 5)])
async def test_wrong_country_or_disabled_geography_returns_no_ads(service, country, city):
    selected = filters(country_id=identifier(country), city_id=identifier(city))
    result = await service.search(principal=principal(), filters=selected)
    assert result.items == ()


@pytest.mark.asyncio
async def test_actor_and_filter_validation_stops_before_query():
    repository = SimpleNamespace(search=AsyncMock())
    service = MarketplaceRentalSearchService(None, repository=repository)
    with pytest.raises(RentalSearchAccessError):
        await service.search(principal=None, filters=filters())
    for selected in (filters(tenant_id=identifier(11)), filters(property_type="a%"), filters(rental_term="any")):
        with pytest.raises(RentalSearchValidationError):
            await service.search(principal=principal(), filters=selected)
    repository.search.assert_not_awaited()


def test_listing_uses_canonical_city_and_owner_keys():
    table = MarketplaceRentalListing.__table__
    assert {"country_id", "tenant_id"}.isdisjoint(table.c.keys())
    assert {key.target_fullname for key in table.foreign_keys} == {"users.id", "cities.id"}


def publication(rental_database):
    _, adapter, repository = rental_database
    authority = AsyncMock(return_value=identifier(12))
    identity = ApiPlatformPrincipalService(repository=SimpleNamespace(
        session=adapter, get_active_user_id=authority,
    ))
    return MarketplaceRentalPublicationService(adapter, repository=repository, identity=identity), authority


@pytest.mark.asyncio
async def test_owner_can_edit_then_withdraw_a_listing(rental_database, service):
    publisher, authority = publication(rental_database)
    fields = filters(property_type="apartment", rental_term="under_one_month", description="Before edit")
    created = await publisher.publish(principal=principal(), fields=fields | {"price_text": " 650 EUR / місяць "})
    authority.return_value = identifier(13)
    with pytest.raises(OwnedRentalListingNotFound):
        await publisher.change_owned(principal=principal(13), listing_id=created.id, expected_row_version=1)
    authority.return_value = identifier(12)
    with pytest.raises(RentalPublicationValidationError):
        await publisher.change_owned(
            principal=principal(), listing_id=created.id, expected_row_version=1,
            fields=fields | {"country_id": identifier(7), "city_id": identifier(8)},
        )
    updated = await publisher.change_owned(
        principal=principal(), listing_id=created.id, expected_row_version=1,
        fields=fields | {"description": "After edit", "public_contact": "@owner"},
    )
    assert updated.row_version == 2
    public = await service.read_listing(principal=principal(13), listing_id=created.id)
    assert public.description == "After edit" and "public_contact" not in public.model_dump()
    assert public.price_text == "650 EUR / місяць"
    owned, = (await service.list_owned(principal=principal(), language="uk")).items
    assert owned.price_text == public.price_text
    cleared = await publisher.change_owned(
        principal=principal(), listing_id=created.id, expected_row_version=2,
        fields=fields | {"price_text": None},
    )
    assert cleared.row_version == 3
    assert (await service.read_listing(principal=principal(13), listing_id=created.id)).price_text is None
    with pytest.raises(OwnedRentalListingConflict):
        await publisher.change_owned(principal=principal(), listing_id=created.id, expected_row_version=1)
    withdrawn = await publisher.change_owned(principal=principal(), listing_id=created.id, expected_row_version=3)
    assert withdrawn.row_version == 4
    assert await service.read_listing(principal=principal(13), listing_id=created.id) is None
    assert (await service.list_owned(principal=principal(), language="uk")).items == ()


@pytest.mark.asyncio
async def test_publish_uses_current_owner_and_appears_in_shared_search(rental_database, service):
    session, adapter, repository = rental_database
    publisher, authority = publication(rental_database)
    selected = filters(property_type="apartment", rental_term="one_to_under_three_months")
    result = await publisher.publish(
        principal=principal(),
        fields=selected | {"description": "  Furnished  ", "public_contact": "  @owner  "},
    )
    authority.assert_awaited_once_with(user_id=identifier(12))
    adapter.commit.assert_awaited_once()
    row = session.execute(select(repository.listings).where(repository.listings.c.id == result.id)).one()
    assert row.owner_user_id == identifier(12)
    assert row.status == "published" and row.row_version == result.row_version == 1
    assert row.description == "Furnished" and row.public_contact is None
    result_page = await service.search(principal=principal(13), filters=selected)
    item, = result_page.items
    assert item.id == result.id and "public_contact" not in item.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("country,city", [(6, 3), (1, 4), (2, 5), (1, 99)])
async def test_publish_rejects_invalid_geography(rental_database, country, city):
    _, adapter, _ = rental_database
    publisher, _ = publication(rental_database)
    fields = filters(
        country_id=identifier(country), city_id=identifier(city),
        property_type="apartment", rental_term="one_to_under_three_months",
    )
    with pytest.raises(RentalPublicationValidationError, match="active city"):
        await publisher.publish(principal=principal(), fields=fields)
    adapter.commit.assert_not_awaited()
    adapter.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_publish_rejects_supplied_owner_and_inactive_account(rental_database):
    _, adapter, _ = rental_database
    publisher, authority = publication(rental_database)
    fields = filters(property_type="apartment", rental_term="one_to_under_three_months")
    for invalid in ({"owner_user_id": identifier(13)}, {"tenant_id": identifier(10)}, {"description": " "}):
        with pytest.raises(RentalPublicationValidationError):
            await publisher.publish(principal=principal(), fields=fields | invalid)
    with pytest.raises(RentalPublicationAccessError):
        await publisher.publish(principal=None, fields=fields)
    authority.assert_not_awaited()
    authority.return_value = None
    with pytest.raises(RentalPublicationAccessError):
        await publisher.publish(principal=principal(), fields=fields)
    adapter.execute.assert_not_awaited()
    adapter.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_publish_rolls_back_when_commit_fails(rental_database, service):
    _, adapter, _ = rental_database
    publisher, _ = publication(rental_database)
    adapter.commit.side_effect = RuntimeError("commit failed")
    fields = filters(property_type="apartment", rental_term="one_to_under_three_months")
    with pytest.raises(RuntimeError, match="commit failed"):
        await publisher.publish(principal=principal(), fields=fields)
    adapter.rollback.assert_awaited_once()
    assert (await service.search(principal=principal(13), filters=fields)).items == ()


@pytest.mark.asyncio
async def test_ru_listing_is_hidden_and_cannot_be_published(rental_database, service):
    _, adapter, _ = rental_database
    publisher, _ = publication(rental_database)
    selected = filters(country_id=identifier(7), city_id=identifier(8))
    assert (await service.search(principal=principal(), filters=selected)).items == ()
    assert await service.read_listing(principal=principal(), listing_id=identifier(37)) is None
    with pytest.raises(RentalPublicationValidationError, match="active city"):
        await publisher.publish(
            principal=principal(),
            fields=selected | {"property_type": "room", "rental_term": "under_one_month"},
        )
    adapter.commit.assert_not_awaited()

# MARKETPLACE_RENTAL_BUDGET_BACKEND_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

# MARKETPLACE_RENTAL_PHOTO_API_V1
