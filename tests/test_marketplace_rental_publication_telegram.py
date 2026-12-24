"""Telegram rental publication uses confirmed details and the canonical owner."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.types import PhotoSize, Update
from sqlalchemy import select

from api.platform_bot_context import make_platform_bot_api_context
from api.platform_principal import get_platform_principal_service
from api.routes.marketplace_rental_listings import get_rental_photo_service
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from handlers import marketplace_rental as rental
from services.construction.construction_api_client import ConstructionApiClientError
from services.marketplace_rental_publication import MarketplaceRentalPhotoService
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_rental_http import api, identifier, request
from test_marketplace_rental_search import rental_database
from test_marketplace_rental_telegram import action, callback, message, page, picker, tap


@pytest.fixture(autouse=True)
def no_saved_publication_location(monkeypatch):
    monkeypatch.setattr(rental, "publication_locale", AsyncMock(return_value=(None, None)))


@pytest.mark.asyncio
async def test_bot_publishes_to_shared_catalogue_for_verified_account(api):
    actor_id = identifier(12)
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=SimpleNamespace(user_id=actor_id, status="active")),
        get_by_id=AsyncMock(return_value=SimpleNamespace(id=actor_id, tenant_id=None, status="active")),
    )
    api.app.dependency_overrides[get_platform_bot_users] = lambda: users
    api.app.dependency_overrides[get_platform_bot_rates] = lambda: api.rate
    storage = SimpleNamespace(upload=AsyncMock())
    identity = api.app.dependency_overrides[get_platform_principal_service]()
    api.app.dependency_overrides[get_rental_photo_service] = lambda: MarketplaceRentalPhotoService(
        api.adapter, repository=api.repository, identity=identity, storage=storage,
    )
    photo = b"\x89PNG\r\n\x1a\nfixture"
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
                district="Alfama", room_count=0, area_m2="24.5",
                price_amount="650", price_currency="EUR", price_period="month",
            )
            uploaded = await client.replace_my_rental_photo(
                listing_id=result.id, expected_row_version=result.row_version,
                mime_type="image/png", content=photo,
            )
            assert (uploaded.id, uploaded.row_version) == (result.id, result.row_version + 1)
    storage.upload.assert_awaited_once()
    assert storage.upload.await_args.kwargs["content"] == photo

    response = await request(api, "GET", user=13, params={
        "country_id": str(identifier(1)), "city_id": str(identifier(3)), "property_type": "room",
    })
    assert response.status_code == 200, response.text
    item, = response.json()["data"]
    assert item["id"] == str(result.id) and item["description"] == "Quiet room"
    assert item["has_photo"] is True
    assert item["district"] == "Alfama" and item["room_count"] == 0
    assert rental.display_rental_amount(item["area_m2"]) == "24.5"
    assert item["price_text"] == "650 EUR / місяць"
    assert rental.display_rental_amount(item["price_amount"]) == "650"
    assert (item["price_currency"], item["price_period"]) == ("EUR", "month")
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
    for field, value in (("district", "Alfama"), ("room_count", "0"), ("area_m2", "24,5")):
        await tap(picker, action(picker, f"pub-fact-{field}"))
        await rental.rental_location_query(message(content=value), picker.state, picker.bot, object())
        assert picker.state.data[rental.FORM]["step"] == "pub_review"
    text, _ = rental.publication_rows(picker.state.data[rental.FORM])
    assert "Район · Alfama" in text and "Кімнати · 0" in text and "Площа · 24.5 м²" in text
    publish.assert_not_awaited()
    confirm = action(picker, "pub_save")
    await tap(picker, confirm)
    assert picker.state.data[rental.FORM]["step"] == "pub_done"
    draft = publish.await_args.kwargs["form"]["draft"]
    assert draft == {
        "property_type": "room", "rental_term": "under_one_month",
        "description": "Quiet room", "price_text": "650 EUR / місяць",
        "district": "Alfama", "room_count": 0, "area_m2": "24.5",
        "price_amount": "650", "price_currency": "EUR", "price_period": "month",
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

# MARKETPLACE_RENTAL_BUDGET_TELEGRAM_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

@pytest.mark.asyncio
async def test_owned_photo_requires_confirmation_and_keeps_listing_version(picker, monkeypatch):
    from contextlib import asynccontextmanager

    content = b"\xff\xd8\xfffixture"
    upload = AsyncMock(return_value=SimpleNamespace(row_version=2))

    async def download(file_id, *, destination):
        assert file_id == "test-file"
        destination.write(content)

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(replace_my_rental_photo=upload)

    picker.bot.download = AsyncMock(side_effect=download)
    monkeypatch.setattr(rental, "make_platform_bot_api_context", lambda **kwargs: object())
    monkeypatch.setattr(rental, "bot_application", lambda: object())
    monkeypatch.setattr(rental, "PlatformBotApiClient", client)
    monkeypatch.setattr(rental, "send_listing_photo", AsyncMock(return_value=None))
    picker.state.data[rental.FORM] = {
        "step": "owned_card", "menu": 10, "sender": 42, "language": "uk",
        "token": "1234567890abcdef", "pages": [None],
        "owned_item": {
            "id": str(identifier(12)), "country_name": "Португалія", "city_name": "Лісабон",
            "property_type": "room", "rental_term": "under_one_month", "description": None,
            "row_version": 1, "has_photo": False,
        },
    }
    await tap(picker, action(picker, "owned-photo"))
    source = message(content=None).model_copy(update={
        "message_id": 77,
        "photo": [PhotoSize(file_id="test-file", file_unique_id="test-unique", width=100, height=100)],
    })
    await rental.receive_rental_photo(source, picker.state, picker.bot, object())
    form = picker.state.data[rental.FORM]
    assert form["step"] == "owned_photo_review"
    assert form["photo_input"]["file_id"] == "test-file"
    upload.assert_not_awaited()
    confirm = action(picker, "owned-photo-save")
    menu = form["menu"]
    await tap(picker, confirm, message_id=menu)
    await tap(picker, confirm, message_id=menu)
    upload.assert_awaited_once_with(
        listing_id=identifier(12), expected_row_version=1, mime_type="image/jpeg", content=content,
    )
    picker.bot.download.assert_awaited_once()
    form = picker.state.data[rental.FORM]
    assert form["step"] == "owned_card" and form["photo_input"] is None
    assert form["owned_item"]["has_photo"] is True
    assert form["owned_item"]["row_version"] == 2

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_UPLOAD_V1

@pytest.mark.asyncio
async def test_publication_suggests_profile_city_after_confirmation(picker, monkeypatch):
    country = {"id": str(UUID(int=1)), "name": "Португалія"}
    city = {"id": str(UUID(int=2)), "name": "Сезімбра"}
    locale = AsyncMock(return_value=(country, city))
    monkeypatch.setattr(rental, "publication_locale", locale)
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "host"))
    await tap(picker, action(picker, "host-publish"))
    locale.assert_awaited_once_with(42, "uk", "uk")
    form = picker.state.data[rental.FORM]
    assert form["step"] == "city" and form["country"] == country and form["city"] is None
    await tap(picker, action(picker, "pub-default-city"))
    assert picker.state.data[rental.FORM]["step"] == "pub_type"
    assert picker.state.data[rental.FORM]["city"] == city


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_publication_accepts_country_and_city_in_one_message(picker, ambiguous):
    picker.load.side_effect = [
        page(1, "Portugal"), page(1, "Portugal", next_cursor="MQ" if ambiguous else None),
        *([page(1, "Portugal")] if ambiguous else []), page(2, "Sesimbra"),
    ]
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "host"))
    await tap(picker, action(picker, "host-publish"))
    await rental.rental_location_query(message(content="Portugal, Sesimbra"), picker.state, picker.bot, object())
    if ambiguous:
        assert picker.state.data[rental.FORM]["step"] == "country"
        await tap(picker, action(picker, "pick-0"))
    form = picker.state.data[rental.FORM]
    assert form["step"] == "city" and form["city"] is None
    assert picker.load.await_args.kwargs["q"] == "Sesimbra"
    assert picker.load.await_args.kwargs["country_id"] == UUID(int=1)
    await tap(picker, action(picker, "pick-0"))
    assert picker.state.data[rental.FORM]["city"]["name"] == "Sesimbra"


@pytest.mark.asyncio
async def test_publication_country_override_clears_suggested_city(picker, monkeypatch):
    country = {"id": str(UUID(int=1)), "name": "Portugal"}
    city = {"id": str(UUID(int=2)), "name": "Sesimbra"}
    monkeypatch.setattr(rental, "publication_locale", AsyncMock(return_value=(country, city)))
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "host"))
    await tap(picker, action(picker, "host-publish"))
    await tap(picker, action(picker, "pub-change-country"))
    form = picker.state.data[rental.FORM]
    assert form["step"] == "country" and form["country"] is None
    assert form["publication_default_city"] is None


@pytest.mark.asyncio
async def test_expired_rental_callback_is_ignored(picker):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import AnswerCallbackQuery

    event = callback("RL:stale:pub-default-city")
    event.answer.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="expired"),
        message="Bad Request: query is too old and response timeout expired",
    )
    await rental.rental_location_callback(event, picker.state, picker.bot, object())
    event.answer.assert_awaited_once()
    assert rental.FORM not in picker.state.data

# MARKETPLACE_RENTAL_PUBLISH_LOCALE_V1
