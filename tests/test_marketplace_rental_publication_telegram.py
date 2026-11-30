"""Telegram rental publication uses confirmed details and the canonical owner."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.types import Update
from sqlalchemy import select

from api.platform_bot_context import make_platform_bot_api_context
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from handlers import marketplace_rental as rental
from services.construction.construction_api_client import ConstructionApiClientError
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_rental_http import api, identifier, request
from test_marketplace_rental_search import rental_database
from test_marketplace_rental_telegram import action, message, picker, tap


@pytest.mark.asyncio
async def test_bot_publishes_to_shared_catalogue_for_verified_account(api):
    actor_id = identifier(12)
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=SimpleNamespace(user_id=actor_id, status="active")),
        get_by_id=AsyncMock(return_value=SimpleNamespace(id=actor_id, tenant_id=None, status="active")),
    )
    api.app.dependency_overrides[get_platform_bot_users] = lambda: users
    api.app.dependency_overrides[get_platform_bot_rates] = lambda: api.rate
    async with Bot(token="123456:local-rental-publication-test") as bot:
        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
                "text": "Confirm",
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=update)
        async with PlatformBotApiClient(application=api.app, context=context) as client:
            result = await client.publish_rental(
                country_id=identifier(1), city_id=identifier(3), property_type="room",
                rental_term="under_one_month", description="Quiet room", price_text="650 EUR / місяць",
            )

    response = await request(api, "GET", user=13, params={
        "country_id": str(identifier(1)), "city_id": str(identifier(3)), "property_type": "room",
    })
    assert response.status_code == 200, response.text
    item, = response.json()["data"]
    assert item["id"] == str(result.id) and item["description"] == "Quiet room"
    assert item["price_text"] == "650 EUR / місяць"
    table = api.repository.listings
    owner = api.session.execute(select(table.c.owner_user_id).where(table.c.id == result.id)).scalar_one()
    assert owner == actor_id


async def prepare_preview(picker):
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "host"))
    await tap(picker, action(picker, "host-publish"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    assert picker.state.data[rental.FORM]["step"] == "pub_type"
    await tap(picker, action(picker, "pub_type-room"))
    await tap(picker, action(picker, "pub_term-under_one_month"))
    await rental.rental_location_query(message(content="  Quiet room  "), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "pub_price"
    await rental.rental_location_query(message(content="650 EUR / місяць"), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "pub_review"
    text = picker.bot.send_message.await_args.args[1]
    assert "Quiet room" in text
    assert "Ціна: 650 EUR / місяць" in text


@pytest.mark.asyncio
async def test_confirm_is_required_and_duplicate_button_cannot_publish_twice(picker, monkeypatch):
    publish = AsyncMock(return_value=SimpleNamespace(id=UUID(int=70)))
    monkeypatch.setattr(rental, "publish_listing", publish)
    await prepare_preview(picker)
    publish.assert_not_awaited()
    confirm = action(picker, "pub_save")
    await tap(picker, confirm)
    assert picker.state.data[rental.FORM]["step"] == "pub_done"
    draft = publish.await_args.kwargs["form"]["draft"]
    assert draft == {
        "property_type": "room", "rental_term": "under_one_month",
        "description": "Quiet room", "price_text": "650 EUR / місяць",
    }
    await tap(picker, confirm)
    publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_discards_draft_without_writing(picker, monkeypatch):
    publish = AsyncMock()
    monkeypatch.setattr(rental, "publish_listing", publish)
    await prepare_preview(picker)
    await tap(picker, action(picker, "pub_cancel"))
    assert picker.state.data[rental.FORM]["step"] == "rental_host"
    assert picker.state.data[rental.FORM]["draft"] == {}
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_result_does_not_offer_retry(picker, monkeypatch):
    publish = AsyncMock(side_effect=ConstructionApiClientError(status_code=504, code="api_timeout"))
    monkeypatch.setattr(rental, "publish_listing", publish)
    await prepare_preview(picker)
    confirm = action(picker, "pub_save")
    await tap(picker, confirm)
    assert picker.state.data[rental.FORM]["step"] == "pub_uncertain"
    await tap(picker, confirm)
    publish.assert_awaited_once()
