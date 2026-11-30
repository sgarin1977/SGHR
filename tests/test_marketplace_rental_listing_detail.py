"""Listing details do not expose legacy rental contacts."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Update

from api.platform_bot_context import make_platform_bot_api_context
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from handlers import marketplace_rental as rental
from services import platform_bot_auth_proof
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_rental_http import api, identifier, request
from test_marketplace_rental_search import rental_database
from test_marketplace_rental_telegram import action, picker, tap


@pytest.mark.asyncio
async def test_legacy_contact_is_hidden_from_search_and_listing_detail(api):
    filters = {"country_id": str(identifier(1)), "city_id": str(identifier(3))}
    result = await request(api, "GET", params=filters)
    assert result.status_code == 200, result.text
    assert all("public_contact" not in item for item in result.json()["data"])

    token = api.codec.issue_access_token(user_id=identifier(13), tenant_id=None)
    root = "/api/v1/marketplace/rental-listings/"
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app, raise_app_exceptions=False),
        base_url="http://test.local",
    ) as client:
        response = await client.get(root + str(identifier(30)), headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert "public_contact" not in data and "owner_user_id" not in data
        assert "stored-contact" not in response.text
        assert (await client.get(root + str(identifier(30)))).status_code == 401
        for hidden in (33, 35, 36, 99):
            response = await client.get(root + str(identifier(hidden)), headers=headers)
            assert response.status_code == 404, response.text
            assert response.json()["error"]["code"] == "not_found"
            assert "stored-contact" not in response.text


@pytest.mark.asyncio
async def test_bot_client_reads_exact_card_without_tenant(api, monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now.astimezone(tz)

    fixed_now = FixedClock(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(platform_bot_auth_proof, "datetime", FixedClock)

    person = identifier(12)
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=SimpleNamespace(user_id=person, status="active")),
        get_by_id=AsyncMock(return_value=SimpleNamespace(id=person, status="active", tenant_id=None)),
    )
    api.app.dependency_overrides[get_platform_bot_users] = lambda: users
    api.app.dependency_overrides[get_platform_bot_rates] = lambda: api.rate
    async with Bot(token="123456:local-rental-card-test") as bot:
        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": int(fixed_now.timestamp()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
                "text": "Open",
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=update)
        async with PlatformBotApiClient(application=api.app, context=context) as client:
            item = await client.rental_listing_detail(listing_id=identifier(30))
    assert item.id == identifier(30) and "public_contact" not in item.model_dump()
    users.get_by_platform_account.assert_awaited_once_with("telegram", "42")
    users.get_by_id.assert_awaited_once_with(person)
    api.rate.ensure_platform_user_allowed.assert_awaited_once_with(user_id=person)


@pytest.mark.asyncio
async def test_telegram_opens_exact_listing_from_results(picker, monkeypatch):
    listing = SimpleNamespace(
        id=identifier(30), country_id=identifier(1), city_id=identifier(2),
        property_type="room", rental_term="under_one_month",
        description="Quiet room", public_contact="@owner", price_text="90 EUR / день",
    )
    other = SimpleNamespace(**(vars(listing) | {
        "id": identifier(31), "description": "Another room", "price_text": "110 EUR / день",
    }))
    search = AsyncMock(return_value=SimpleNamespace(
        data=(listing, other), meta=SimpleNamespace(next_cursor=None),
    ))
    load = AsyncMock(return_value=listing)
    monkeypatch.setattr(rental, "load_listings", search)
    monkeypatch.setattr(rental, "load_listing_detail", load)
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "find"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "search"))
    first, second, controls = picker.bot.send_message.await_args_list[-3:]
    assert "Ціна: 90 EUR / день" in first.args[1] and "Опис\nQuiet room" in first.args[1]
    assert "Another room" in second.args[1] and "Quiet room" not in second.args[1]
    assert "Знайдені оголошення" in controls.args[1] and "Quiet room" not in controls.args[1]
    assert "@owner" not in first.args[1]
    first_id, second_id = picker.state.data[rental.FORM]["result_card_message_ids"]
    open_first = first.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    wrong_source = await tap(picker, open_first, message_id=second_id)
    assert wrong_source.answer.await_args.kwargs["show_alert"] is True
    load.assert_not_awaited()

    await tap(picker, open_first, message_id=first_id)
    assert load.await_args.kwargs["listing_id"] == identifier(30)
    assert "@owner" not in picker.tracked.await_args.kwargs["text"]
    assert "Ціна: 90 EUR / день" in picker.tracked.await_args.kwargs["text"]
    for card_id in (first_id, second_id):
        picker.bot.delete_message.assert_any_await(chat_id=42, message_id=card_id)
    markup = picker.tracked.await_args.kwargs["reply_markup"]
    assert any(
        button.callback_data == action(picker, "booking-start")
        for row in markup.inline_keyboard for button in row
    )
    await tap(picker, action(picker, "back"))
    assert "@owner" not in picker.bot.send_message.await_args_list[-3].args[1]
    assert search.await_count == 2
