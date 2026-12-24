"""Listing details do not expose legacy rental contacts."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Update

from api.platform_bot_context import make_platform_bot_api_context
from api.platform_principal import get_platform_principal_service
from api.routes.marketplace_rental_listings import get_rental_photo_service
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from handlers import marketplace_rental as rental
from services import platform_bot_auth_proof
from services.marketplace_rental_publication import MarketplaceRentalPhotoService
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

    photo = b"\x89PNG\r\n\x1a\nfixture"
    listing = api.repository.listings
    key = f"marketplace/rental-listings/{identifier(30)}/{'a' * 32}.png"
    api.session.execute(listing.update().where(listing.c.id == identifier(30)).values(photo_storage_path=key))
    cities = api.repository.cities
    api.session.execute(cities.update().where(cities.c.id == identifier(3)).values(name_uk="Лісабон"))
    api.session.commit()
    storage = SimpleNamespace(download_private=AsyncMock(return_value=photo))
    identity = api.app.dependency_overrides[get_platform_principal_service]()
    api.app.dependency_overrides[get_rental_photo_service] = lambda: MarketplaceRentalPhotoService(
        api.adapter, repository=api.repository, identity=identity, storage=storage,
    )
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
            item = await client.rental_listing_detail(listing_id=identifier(30), language="uk")
            photo_response = await client.rental_listing_photo_content(listing_id=identifier(30))
    assert item.id == identifier(30) and item.has_photo and "public_contact" not in item.model_dump()
    assert (item.country_name, item.city_name) == ("Португалія", "Лісабон")
    assert photo_response == (photo, ".png")
    storage.download_private.assert_awaited_once()
    assert storage.download_private.await_args.kwargs["storage_path"] == key
    assert users.get_by_platform_account.await_count == users.get_by_id.await_count == 2
    users.get_by_platform_account.assert_awaited_with("telegram", "42")
    users.get_by_id.assert_awaited_with(person)
    assert api.rate.ensure_platform_user_allowed.await_count == 2
    api.rate.ensure_platform_user_allowed.assert_awaited_with(user_id=person)


@pytest.mark.asyncio
async def test_telegram_opens_exact_listing_from_results(picker, monkeypatch):
    listing = SimpleNamespace(
        id=identifier(30), country_id=identifier(1), city_id=identifier(2),
        property_type="room", rental_term="under_one_month",
        description="Quiet room", public_contact="@owner", price_text="90 EUR / день",
        has_confirmed_booking_today=True,
    )
    other = SimpleNamespace(**(vars(listing) | {
        "id": identifier(31), "description": "Another room", "price_text": "110 EUR",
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
    search.assert_awaited_once()
    first, second, controls = picker.bot.send_message.await_args_list[-3:]
    assert "Ціна: 90 EUR / добу" in first.args[1] and "Опис\nQuiet room" in first.args[1]
    assert "Another room" in second.args[1] and "Quiet room" not in second.args[1]
    assert "Ціна: Не вказано" in second.args[1] and "110 EUR" not in second.args[1]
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
    assert "Ціна: 90 EUR / добу" in picker.tracked.await_args.kwargs["text"]
    assert "Сьогодні є підтверджене бронювання" in picker.tracked.await_args.kwargs["text"]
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


@pytest.mark.parametrize(("price", "expected"), [
    ("650 EUR на місяць", "650 EUR / місяць"),
    ("90 EUR / день", "90 EUR / добу"),
    ("300", "Не вказано"),
    ("300 USD", "Не вказано"),
    ("300 ZZZ / month", "Не вказано"),
    ("300 $ / month", "Не вказано"),
])
def test_public_rental_price_only_displays_explicit_terms(price, expected):
    item = {"price_text": price}
    assert rental.rental_price_line(item, "uk", public=True) == f"Ціна: {expected}"
    assert rental.rental_price_line(item, "uk") == f"Ціна: {price}"


def test_public_legacy_price_uses_current_interface_language():
    item = {"price_text": "300 EUR/ місяць"}
    assert rental.rental_price_line(item, "ru", public=True) == "Цена: 300 EUR / месяц"

# MARKETPLACE_RENTAL_PUBLIC_PRICE_V1


@pytest.mark.asyncio
async def test_rental_photo_uses_card_buttons_and_falls_back_to_text(picker, monkeypatch):
    item = SimpleNamespace(
        id=identifier(30), country_id=identifier(1), city_id=identifier(2), has_photo=True,
        property_type="room", rental_term="under_one_month", description="Quiet room",
    )
    search = AsyncMock(return_value=SimpleNamespace(data=(item,), meta=SimpleNamespace(next_cursor=None)))
    load = AsyncMock(return_value=item)
    load_photo = AsyncMock(return_value=object())
    monkeypatch.setattr(rental, "load_listings", search)
    monkeypatch.setattr(rental, "load_listing_detail", load)
    monkeypatch.setattr(rental, "load_listing_photo", load_photo)
    picker.bot.send_photo = AsyncMock(side_effect=[SimpleNamespace(message_id=200), SimpleNamespace(message_id=201)])
    await tap(picker, "M_FIND_RENTAL")
    photo_card = picker.bot.send_photo.await_args
    assert "Quiet room" in photo_card.kwargs["caption"]
    card_id, = picker.state.data[rental.FORM]["result_card_message_ids"]
    assert card_id == 200
    open_card = photo_card.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await tap(picker, open_card, message_id=card_id)
    assert picker.state.data[rental.FORM]["booking_target"] == str(item.id)
    assert picker.state.data[rental.FORM]["booking_chat_message_ids"] == [201]
    assert "Quiet room" in picker.bot.send_message.await_args.args[1]
    assert load_photo.await_count == 2
    load_photo.side_effect = rental.ConstructionApiClientError(status_code=503, code="service_unavailable")
    await tap(picker, action(picker, "back"))
    assert "Quiet room" in picker.bot.send_message.await_args_list[-2].args[1]
    assert picker.state.data[rental.FORM]["step"] == "results"
    picker.bot.delete_message.assert_any_await(chat_id=42, message_id=200)
    picker.bot.delete_message.assert_any_await(chat_id=42, message_id=201)

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_DISPLAY_V1

# MARKETPLACE_RENTAL_CARD_LANGUAGE_V1


@pytest.mark.asyncio
@pytest.mark.parametrize("starts,ends,status,booked_today", [
    (0, 1, "confirmed", True),
    (-1, 1, "confirmed", True),
    (-1, 0, "confirmed", False),
    (1, 2, "confirmed", False),
    (0, 1, "pending", False),
    (0, 1, "cancelled", False),
])
async def test_listing_detail_exposes_only_the_current_confirmed_booking_flag(
    api, monkeypatch, starts, ends, status, booked_today,
):
    from services import marketplace_rental_search

    fixed_now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(marketplace_rental_search, "datetime", FixedClock)
    today = fixed_now.date()
    listing_id = identifier(30)
    booking_id = identifier(90)
    bookings = api.repository.bookings
    api.session.execute(bookings.insert(), [
        {"id": booking_id, "listing_id": listing_id, "status": status,
         "check_in": today + timedelta(days=starts), "check_out": today + timedelta(days=ends)},
        {"id": identifier(91), "listing_id": identifier(31), "status": "confirmed",
         "check_in": today, "check_out": today + timedelta(days=1)},
    ])
    api.session.commit()
    token = api.codec.issue_access_token(user_id=identifier(13), tenant_id=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app, raise_app_exceptions=False),
        base_url="http://test.local",
    ) as client:
        response = await client.get(
            f"/api/v1/marketplace/rental-listings/{listing_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["has_confirmed_booking_today"] is booked_today
    assert not {"booking_id", "check_in", "check_out", "guest_user_id", "owner_user_id"}.intersection(data)
    assert str(booking_id) not in response.text
