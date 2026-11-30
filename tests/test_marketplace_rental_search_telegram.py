"""Search rentals through the trusted bot API and Telegram filters."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import Update
from sqlalchemy import update

from api.platform_bot_context import make_platform_bot_api_context
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from handlers import marketplace_rental as rental
from services import platform_bot_auth_proof
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_rental_http import api, identifier
from test_marketplace_rental_search import rental_database
from test_marketplace_rental_telegram import action, picker, tap


@pytest.fixture
def bot_clock(monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.replace(tzinfo=None) if tz is None else current.astimezone(tz)

    current = FixedClock(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(platform_bot_auth_proof, "datetime", FixedClock)
    return current


@pytest.mark.asyncio
async def test_bot_client_reads_shared_search_using_canonical_user(api, bot_clock):
    actor_id = identifier(12)
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=SimpleNamespace(user_id=actor_id, status="active")),
        get_by_id=AsyncMock(return_value=SimpleNamespace(id=actor_id, status="active", tenant_id=None)),
    )
    api.app.dependency_overrides[get_platform_bot_users] = lambda: users
    api.app.dependency_overrides[get_platform_bot_rates] = lambda: api.rate
    async with Bot(token="123456:local-rental-search-test") as bot:
        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": int(bot_clock.timestamp()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
                "text": "Search",
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=update)
        async with PlatformBotApiClient(application=api.app, context=context) as client:
            result = await client.search_rentals(
                country_id=identifier(1), city_id=identifier(3),
                property_type="apartment", rental_term="under_one_month",
            )
    listing, = result.data
    assert listing.id == identifier(30)
    assert "public_contact" not in listing.model_dump()
    users.get_by_platform_account.assert_awaited_once_with("telegram", "42")
    users.get_by_id.assert_awaited_once_with(actor_id)
    api.rate.ensure_platform_user_allowed.assert_awaited_once_with(user_id=actor_id)


@pytest.mark.asyncio
async def test_mine_uses_the_current_telegram_owner_and_keeps_russia_hidden(api, bot_clock):
    table = api.repository.listings
    api.session.execute(
        update(table).where(table.c.id.in_([identifier(30), identifier(32), identifier(33), identifier(37)]))
        .values(owner_user_id=identifier(12))
    )
    api.session.execute(update(table).where(table.c.id == identifier(31)).values(owner_user_id=identifier(13)))
    cities = api.repository.cities
    api.session.execute(update(cities).where(cities.c.id == identifier(3)).values(name_uk="Лісабон"))
    api.session.commit()
    user = SimpleNamespace(id=identifier(12), status="active", tenant_id=None)
    account = SimpleNamespace(user_id=user.id, status="active")
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=account),
        get_by_id=AsyncMock(return_value=user),
    )
    api.app.dependency_overrides[get_platform_bot_users] = lambda: users
    api.app.dependency_overrides[get_platform_bot_rates] = lambda: api.rate
    async with Bot(token="123456:local-rental-mine-test") as bot:
        event = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": int(bot_clock.timestamp()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
                "text": "My listings",
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=event)
        async with PlatformBotApiClient(application=api.app, context=context) as client:
            first = await client.my_rental_listings(language="uk", limit=1)
            assert [item.id for item in first.data] == [identifier(32)]
            assert first.data[0].status == "published" and first.data[0].city_name == "Лісабон"
            assert first.meta.next_cursor is not None
            second = await client.my_rental_listings(language="uk", limit=1, cursor=first.meta.next_cursor)
            assert [item.id for item in second.data] == [identifier(30)]
            assert second.meta.next_cursor is None
            account.user_id = user.id = identifier(13)
            another = await client.my_rental_listings(language="uk")
            assert [item.id for item in another.data] == [identifier(31)]


@pytest.mark.asyncio
async def test_telegram_filters_and_cursors_keep_the_exact_place_and_selections(picker, monkeypatch):
    item = SimpleNamespace(
        id=identifier(30), property_type="house", rental_term="three_months_to_one_year",
        description="A quiet house",
    )
    load = AsyncMock(side_effect=[
        SimpleNamespace(data=(item,), meta=SimpleNamespace(next_cursor="MQ")),
        SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)),
    ])
    monkeypatch.setattr(rental, "load_listings", load)
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "find"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    assert load.await_count == 0

    await tap(picker, action(picker, "types"))
    await tap(picker, action(picker, "types-house"))
    await tap(picker, action(picker, "terms"))
    await tap(picker, action(picker, "terms-three_months_to_one_year"))
    await tap(picker, action(picker, "search"))
    first = load.await_args.kwargs["form"]
    assert first["country"]["id"] == str(identifier(1))
    assert first["city"]["id"] == str(identifier(2))
    assert first["property_type"] == "house"
    assert first["rental_term"] == "three_months_to_one_year"
    assert first["pages"] == [None]
    card, controls = picker.bot.send_message.await_args_list[-2:]
    assert "A quiet house" in card.args[1]
    assert "A quiet house" not in controls.args[1]
    card_id, = picker.state.data[rental.FORM]["result_card_message_ids"]

    await tap(picker, action(picker, "next"))
    picker.bot.delete_message.assert_any_await(chat_id=42, message_id=card_id)
    second = load.await_args.kwargs["form"]
    assert second["pages"] == [None, "MQ"]
    for key in ("country", "city", "property_type", "rental_term"):
        assert second[key] == first[key]
    assert rental.t("rental_listings_empty", "uk") in picker.draw.await_args.kwargs["text"]

    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "selected"
    assert picker.state.data[rental.FORM]["property_type"] == "house"
