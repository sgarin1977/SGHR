"""Verify rental geography screen transitions without Telegram or database I/O."""
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram.types import Message

from handlers import marketplace_rental as rental
from handlers.start import all_services_keyboard, get_main_menu_keyboard
from services.marketplace_rental_geography import RentalLocationItem


class State:
    key = object()

    def __init__(self):
        self.data = {
            "last_menu_message_id": 10,
        }

    async def get_data(self):
        return self.data.copy()

    async def get_state(self):
        return None

    async def update_data(self, **values):
        self.data.update(values)


def message(*, chat_type="private", content="Port"):
    return Message.model_validate({
        "message_id": 10, "date": 1700000000,
        "chat": {"id": 42, "type": chat_type},
        "from": {"id": 42, "is_bot": False, "first_name": "User", "language_code": "uk"},
        "text": content,
    })


def callback(value, **kwargs):
    owner_message = message(**kwargs).model_copy(update={"reply_markup": get_main_menu_keyboard("uk")})
    return SimpleNamespace(
        data=value, message=owner_message, from_user=owner_message.from_user, answer=AsyncMock(),
    )


def page(number, name, *, next_cursor=None):
    item = RentalLocationItem(id=UUID(int=number), name=name)
    return SimpleNamespace(data=(item,), meta=SimpleNamespace(next_cursor=next_cursor))


@pytest.fixture
def picker(monkeypatch):
    state = State()
    load = AsyncMock(side_effect=[page(1, "Portugal", next_cursor="MQ"), page(2, "Lisbon")])
    draw = AsyncMock(return_value=SimpleNamespace(message_id=10))
    tracked = AsyncMock(return_value=10)
    monkeypatch.setattr(rental, "load_places", load)
    monkeypatch.setattr(rental, "get_rental_language", AsyncMock(return_value="uk"))
    monkeypatch.setattr(rental, "edit_or_replace_menu_message", draw)
    monkeypatch.setattr(rental, "edit_or_replace_tracked_menu_message", tracked)
    message_ids = count(50)
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=lambda *args, **kwargs: SimpleNamespace(message_id=next(message_ids))),
        delete_message=AsyncMock(),
    )
    return SimpleNamespace(state=state, load=load, draw=draw, tracked=tracked, bot=bot)


async def tap(picker, action, *, message_id=None):
    event = callback(action)
    if message_id is None:
        message_id = picker.state.data["last_menu_message_id"]
    event.message = event.message.model_copy(update={"message_id": message_id})
    await rental.rental_location_callback(event, picker.state, picker.bot, object())
    return event


def action(picker, value):
    return f"{rental.PREFIX}{picker.state.data[rental.FORM]['token']}:{value}"


def test_rental_button_is_in_main_menu():
    services = all_services_keyboard("uk").inline_keyboard
    assert all(button.callback_data != rental.OPEN for row in services for button in row)
    buttons = [button for row in get_main_menu_keyboard("uk").inline_keyboard for button in row]
    assert [(btn.text, btn.callback_data) for btn in buttons if btn.callback_data == rental.OPEN] == [
        ("\U0001F3E0 Нерухомість", rental.OPEN),
    ]


@pytest.mark.asyncio
async def test_picking_city_uses_selected_country_and_rejects_old_country_button(picker):
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "find"))
    country_button = action(picker, "pick-0")
    await tap(picker, country_button)
    assert picker.load.await_args.kwargs["country_id"] == UUID(int=1)

    stale = await tap(picker, country_button)
    assert stale.answer.await_args.kwargs["show_alert"] is True
    assert picker.load.await_count == 2

    await tap(picker, action(picker, "pick-0"))
    selected = picker.state.data[rental.FORM]
    assert selected["step"] == "selected"
    assert selected["country"]["id"] == str(UUID(int=1))
    assert selected["city"]["id"] == str(UUID(int=2))
    assert "Portugal · Lisbon" in picker.draw.await_args.kwargs["text"]
    assert picker.load.await_count == 2


@pytest.mark.asyncio
async def test_typed_name_and_paging_stay_bound_to_current_screen(picker):
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "find"))
    await rental.rental_location_query(message(content="  PORT  "), picker.state, object(), object())
    assert picker.load.await_args.kwargs["q"] == "PORT"
    assert picker.load.await_args.kwargs["cursor"] is None
    assert picker.tracked.await_args.kwargs["delete_source_message"]
    assert picker.state.data[rental.FORM]["query"] == "PORT"

    picker.load.side_effect = [page(3, "Porto", next_cursor="Mg"), page(4, "Portalegre")]
    await tap(picker, action(picker, "retry"))
    await tap(picker, action(picker, "next"))
    assert picker.load.await_args.kwargs["cursor"] == "Mg"
    assert picker.load.await_args.kwargs["q"] == "PORT"


@pytest.mark.asyncio
async def test_other_navigation_clears_picker_and_group_cannot_open(picker):
    group = callback(rental.OPEN, chat_type="group")
    await rental.rental_location_callback(group, picker.state, object(), object())
    picker.load.assert_not_awaited()
    await tap(picker, rental.OPEN)

    await rental.rental_navigation_middleware(
        AsyncMock(), callback("M_SUITES"), {"state": picker.state},
    )
    assert picker.state.data[rental.FORM] is None
    assert not await rental.RentalPlaceInput()(message(), picker.state)


@pytest.mark.asyncio
async def test_missing_city_can_be_selected_in_rentals(picker, monkeypatch):
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "find"))
    await tap(picker, action(picker, "pick-0"))
    external = AsyncMock(side_effect=[
        (SimpleNamespace(key="relation:123", label="Лондон"),),
        RentalLocationItem(id=UUID(int=3), name="Лондон"),
    ])
    monkeypatch.setattr(rental, "external_rental_city", external)
    picker.load.side_effect = [
        SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)),
    ]
    await rental.rental_location_query(message(content="Лондон"), picker.state, object(), object())
    external.assert_awaited_once()
    assert external.await_args.kwargs["form"]["query"] == "Лондон"
    button = action(picker, "geo-0")
    await tap(picker, button)
    assert external.await_args.kwargs["key"] == "relation:123"
    assert picker.state.data[rental.FORM]["city"]["id"] == str(UUID(int=3))
    assert "Лондон" in picker.draw.await_args.kwargs["text"]
    await tap(picker, button)
    assert external.await_count == 2


@pytest.mark.asyncio
async def test_my_listings_opens_without_selecting_a_country(picker, monkeypatch):
    async def render_mine(form, **kwargs):
        assert form["country"] is None
        assert form["pages"] == [None]
        return rental.t("rental_mine_empty", "uk"), []

    render = AsyncMock(side_effect=render_mine)
    monkeypatch.setattr(rental, "render_my_rental_listings", render)
    await tap(picker, rental.OPEN)
    choice = action(picker, "mine")
    menu = picker.draw.await_args.kwargs["reply_markup"]
    assert [[button.text for button in row] for row in menu.inline_keyboard] == [
        ["Мої оголошення"], ["Знайти оголошення"], ["Мої бронювання"],
    ]
    picker.load.assert_not_awaited()
    await tap(picker, choice)
    render.assert_awaited_once()
    assert picker.state.data[rental.FORM]["step"] == "mine"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "home"
    await tap(picker, action(picker, "find"))
    assert picker.state.data[rental.FORM]["step"] == "country"
    picker.load.assert_awaited_once()
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "home"


@pytest.mark.asyncio
async def test_owner_edits_and_confirms_withdrawal_from_my_listings(picker, monkeypatch):
    item = {
        "id": str(UUID(int=80)), "country_id": str(UUID(int=1)), "city_id": str(UUID(int=2)),
        "country_name": "Portugal", "city_name": "Lisbon", "property_type": "room",
        "rental_term": "under_one_month", "description": "Original", "public_contact": None,
        "status": "published", "row_version": 1,
    }

    async def render_mine(form, **kwargs):
        form["owned_items"] = [item]
        return "Мої оголошення", []

    change = AsyncMock()
    monkeypatch.setattr(rental, "render_my_rental_listings", render_mine)
    monkeypatch.setattr(rental, "change_owned_from_bot", change)
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "mine"))
    card_id = picker.state.data[rental.FORM]["owned_card_message_ids"][0]
    await tap(picker, action(picker, "owned-open-0"), message_id=card_id)
    await tap(picker, action(picker, "owned-edit"))
    await tap(picker, action(picker, "owned-description"))
    await rental.rental_location_query(message(content="Updated description"), picker.state, object(), object())
    change.assert_not_awaited()
    save = action(picker, "owned-save")
    await tap(picker, save)
    assert change.await_args.kwargs["form"]["owned_draft"]["description"] == "Updated description"
    await tap(picker, save)
    change.assert_awaited_once()

    card_id = picker.state.data[rental.FORM]["owned_card_message_ids"][0]
    await tap(picker, action(picker, "owned-open-0"), message_id=card_id)
    await tap(picker, action(picker, "owned-delete"))
    assert change.await_count == 1
    assert picker.state.data[rental.FORM]["step"] == "owned_delete"
    await tap(picker, action(picker, "owned-withdraw"))
    assert change.await_count == 2
    assert picker.state.data[rental.FORM]["step"] == "mine"


@pytest.mark.asyncio
async def test_my_listings_sends_progress_and_individual_cards(picker, monkeypatch):
    async def list_owned(form, **kwargs):
        assert picker.bot.send_message.await_args.args[1] == "Шукаємо ваші оголошення…"
        form["owned_items"] = [
            {
                "country_name": "Португалія", "city_name": city, "property_type": "room",
                "rental_term": "under_one_month", "description": city + " description",
                "public_contact": None, "status": "published",
            }
            for city in ("Лісабон", "Порту")
        ]
        return "Мої оголошення", []

    monkeypatch.setattr(rental, "render_my_rental_listings", list_owned)
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "mine"))
    calls = picker.bot.send_message.await_args_list
    assert calls[0].args[1] == "Шукаємо ваші оголошення…"
    assert "Лісабон description" in calls[1].args[1] and "Порту description" not in calls[1].args[1]
    assert "Порту description" in calls[2].args[1] and "Лісабон description" not in calls[2].args[1]
    assert calls[3].args[1] == "Мої оголошення"
    assert picker.state.data["last_menu_message_id"] == 53
    assert picker.state.data[rental.FORM]["owned_card_message_ids"] == [51, 52]
    denied = await tap(picker, action(picker, "owned-open-1"), message_id=51)
    assert denied.answer.await_args.kwargs["show_alert"] is True
    await tap(picker, action(picker, "owned-open-0"), message_id=51)
    assert picker.state.data[rental.FORM]["owned_item"]["city_name"] == "Лісабон"
    assert {call.kwargs["message_id"] for call in picker.bot.delete_message.await_args_list} >= {50, 51, 52}


@pytest.mark.asyncio
async def test_bookings_can_open_chat_and_route_private_text(picker, monkeypatch):
    async def booking_panel(form, **kwargs):
        if form["step"] == "booking_list":
            form["booking_ids"] = [str(UUID(int=80))]
        return "Booking view", [], []

    send = AsyncMock()
    monkeypatch.setattr(rental, "render_booking_screen", booking_panel)
    monkeypatch.setattr(rental, "send_booking_message", send)
    await tap(picker, rental.OPEN)
    await tap(picker, action(picker, "booking-list"))
    assert picker.state.data[rental.FORM]["booking_role"] == "guest"
    await tap(picker, action(picker, "booking-show-owner"))
    assert picker.state.data[rental.FORM]["booking_role"] == "owner"
    await tap(picker, action(picker, "booking-open-0"))
    await tap(picker, action(picker, "booking-chat"))
    text = message(content="Вітаю, щодо бронювання")
    await rental.rental_location_query(text, picker.state, object(), object())
    assert send.await_args.kwargs["form"]["booking_id"] == str(UUID(int=80))
    assert send.await_args.kwargs["body"] == "Вітаю, щодо бронювання"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "booking_card"


@pytest.mark.asyncio
async def test_booking_transcript_sends_content_before_navigation(picker):
    event = callback("RL:test:booking-chat")
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=[SimpleNamespace(message_id=50), SimpleNamespace(message_id=51)]),
        delete_message=AsyncMock(),
    )
    form = {"step": "booking_chat", "token": "test", "language": "uk", "sender": 42}
    await rental.replace_marketplace_screen(
        event, picker.state, form, snapshot=await picker.state.get_data(), bot=bot,
        text="Переписка", markup=get_main_menu_keyboard("uk"), transcript=["Власник\nВітаю"],
    )
    transcript, navigation = bot.send_message.await_args_list
    assert transcript.args[1] == "Власник\nВітаю"
    assert transcript.kwargs["parse_mode"] is None
    assert navigation.args[1] == "Переписка"
    assert picker.state.data["last_menu_message_id"] == 51
    assert picker.state.data[rental.FORM]["booking_chat_message_ids"] == [50]
    bot.delete_message.assert_awaited_once_with(chat_id=42, message_id=10)


@pytest.mark.asyncio
async def test_booking_dates_are_reviewed_before_submitting(picker, monkeypatch):
    reservation = SimpleNamespace(id=UUID(int=80), viewer_role="guest")
    mutate = AsyncMock(return_value=reservation)
    panel = AsyncMock(return_value=("Booking view", [], []))
    monkeypatch.setattr(rental, "booking_mutation", mutate)
    monkeypatch.setattr(rental, "render_booking_screen", panel)
    await tap(picker, rental.OPEN)
    current = picker.state.data[rental.FORM]
    listing_id = str(UUID(int=75))
    await picker.state.update_data(**{
        rental.FORM: {**current, "step": "detail", "listing_id": listing_id, "booking_target": listing_id},
    })
    await tap(picker, action(picker, "booking-start"))
    await rental.rental_location_query(message(content="10.02.2027"), picker.state, object(), object())
    await rental.rental_location_query(message(content="12.02.2027"), picker.state, object(), object())
    mutate.assert_not_awaited()
    assert picker.state.data[rental.FORM]["step"] == "request_booking_review"
    submit = action(picker, "booking-submit")
    await tap(picker, submit)
    assert mutate.await_args.kwargs["form"]["booking_check_in"] == "2027-02-10"
    assert mutate.await_args.kwargs["form"]["booking_check_out"] == "2027-02-12"
    assert picker.state.data[rental.FORM]["booking_id"] == str(reservation.id)
    await tap(picker, submit)
    mutate.assert_awaited_once()


@pytest.mark.asyncio
async def test_rental_opens_from_current_main_menu_and_uses_saved_language(picker, monkeypatch):
    language = AsyncMock(return_value="ru")
    monkeypatch.setattr(rental, "get_rental_language", language)

    not_a_menu = callback(rental.OPEN)
    not_a_menu.message = not_a_menu.message.model_copy(update={"reply_markup": None})
    await rental.rental_location_callback(not_a_menu, picker.state, object(), object())
    language.assert_not_awaited()
    picker.load.assert_not_awaited()

    await tap(picker, rental.OPEN)
    language.assert_awaited_once_with(42, "uk")
    picker.load.assert_not_awaited()
    await tap(picker, action(picker, "find"))
    assert picker.load.await_args.kwargs["language"] == "ru"
    assert picker.state.data[rental.FORM]["language"] == "ru"
