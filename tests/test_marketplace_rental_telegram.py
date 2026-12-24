"""Verify rental geography screen transitions without Telegram or database I/O."""
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram.types import Message

from handlers import marketplace_jobs
from handlers import marketplace_rental as rental
from handlers.marketplace_rental import load_marketplace_search, persist_marketplace_search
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
    keyboard = all_services_keyboard("uk") if value in ("M_RENTAL", "M_JOBS") else get_main_menu_keyboard("uk")
    owner_message = message(**kwargs).model_copy(update={"reply_markup": keyboard})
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
    monkeypatch.setattr(rental, "load_marketplace_search", AsyncMock(return_value=None))
    monkeypatch.setattr(rental, "persist_marketplace_search", AsyncMock())
    monkeypatch.setattr(rental, "edit_or_replace_menu_message", draw)
    monkeypatch.setattr(rental, "edit_or_replace_tracked_menu_message", tracked)
    message_ids = count(50)
    sent_keyboards = {}

    def send_message(*args, **kwargs):
        message_id = next(message_ids)
        sent_keyboards[message_id] = kwargs.get("reply_markup")
        return SimpleNamespace(message_id=message_id)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message), delete_message=AsyncMock())
    return SimpleNamespace(
        state=state, load=load, draw=draw, tracked=tracked, bot=bot, sent_keyboards=sent_keyboards,
    )


async def tap(picker, action, *, message_id=None):
    event = callback(action)
    if message_id is None:
        message_id = picker.state.data["last_menu_message_id"]
        form = picker.state.data.get(rental.FORM) or {}
        header_id = form.get("result_header_message_id")
        keyboard = picker.sent_keyboards.get(header_id)
        if keyboard and any(
            button.callback_data == action for row in keyboard.inline_keyboard for button in row
        ):
            message_id = header_id
    event.message = event.message.model_copy(update={"message_id": message_id})
    await rental.rental_location_callback(event, picker.state, picker.bot, object())
    return event


def action(picker, value):
    return rental.place_button(picker.state.data[rental.FORM], value, value).callback_data


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, accessor, screen", [
    ("r", "rental_booking", "booking_chat"),
    ("j", "job_application", rental.marketplace_job_application_ui.CHAT),
])
async def test_notice_opens_chat_only_for_current_participant(picker, monkeypatch, kind, accessor, screen):
    from contextlib import asynccontextmanager
    from services.construction.construction_api_client import ConstructionApiClientError

    thread_id = UUID(int=17)
    role = "owner" if kind == "r" else "employer"
    fetch = AsyncMock(return_value=SimpleNamespace(id=thread_id, viewer_role=role))

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(**{accessor: fetch})

    monkeypatch.setattr(rental, "make_platform_bot_api_context", lambda **kwargs: object())
    monkeypatch.setattr(rental, "bot_application", lambda: object())
    monkeypatch.setattr(rental, "PlatformBotApiClient", client)
    monkeypatch.setattr(rental, "render_booking_screen", AsyncMock(return_value=("Chat", [], [])))
    monkeypatch.setattr(rental.marketplace_job_application_ui, "render_applications",
                        AsyncMock(return_value=("Chat", [], [])))

    value = f"RL:notice:{kind}:{thread_id.hex}"
    await tap(picker, value, message_id=99)
    assert picker.state.data[rental.FORM]["step"] == screen
    assert picker.state.data["last_menu_message_id"] == 50
    field = "booking_id" if kind == "r" else "application_id"
    fetch.assert_awaited_once_with(**{field: thread_id})

    fetch.side_effect = ConstructionApiClientError(status_code=404, code="not_found")
    previous = picker.state.data.copy()
    denied = await tap(picker, value, message_id=99)
    assert denied.answer.await_args.kwargs["show_alert"] is True
    assert picker.state.data == previous
    assert picker.bot.send_message.await_count == 1


def test_booking_display_uses_dates_and_status_without_booking_id():
    from datetime import date

    booking = SimpleNamespace(id=UUID(int=17), check_in=date(2027, 1, 10),
                              check_out=date(2027, 1, 13), status="pending")
    assert rental.format_booking(booking, "uk") == (
        "10.01.2027 — 13.01.2027\n" + rental.t("rental_booking_pending", "uk")
    )


def test_direct_search_and_legacy_sections_have_separate_menu_entries():
    services = all_services_keyboard("uk").inline_keyboard
    assert {"M_RENTAL", "M_JOBS"} <= {button.callback_data for row in services for button in row}
    buttons = {btn.callback_data: btn.text for row in get_main_menu_keyboard("uk").inline_keyboard for btn in row}
    assert buttons["M_FIND_RENTAL"] == rental.t("marketplace_find_home", "uk")
    assert buttons["M_FIND_JOBS"] == rental.t("jobs_find_work_btn", "uk")
    assert "M_RENTAL" not in buttons and "M_JOBS" not in buttons


@pytest.mark.asyncio
async def test_picking_city_uses_selected_country_and_rejects_old_country_button(picker, monkeypatch):
    load = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(rental, "load_listings", load)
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
    assert selected["step"] == "results"
    load.assert_awaited_once()
    assert selected["country"]["id"] == str(UUID(int=1))
    assert selected["city"]["id"] == str(UUID(int=2))
    assert "Portugal · Lisbon" in picker.draw.await_args.kwargs["text"]
    assert picker.load.await_count == 2


@pytest.mark.asyncio
async def test_jobs_callback_after_state_loss_shows_generic_recovery(picker):
    await tap(picker, rental.marketplace_jobs.ENTRY)
    old = action(picker, "job-seek")
    picker.state.data.clear()
    outcome = await tap(picker, old, message_id=10)
    outcome.answer.assert_awaited_once_with(
        rental.t("marketplace_screen_expired", "uk"), show_alert=True,
    )
    assert rental.FORM not in picker.state.data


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
@pytest.mark.parametrize("entry, next_action", [(rental.OPEN, "find"), (rental.marketplace_jobs.ENTRY, "job-seek")])
@pytest.mark.parametrize("old_action", ["M_SUITES", "M_SUITE_CONSTRUCTION", "CS_ORGS", "OC:cancel:old:1"])
async def test_old_construction_button_preserves_current_marketplace_menu(picker, entry, next_action, old_action):
    await tap(picker, entry)
    current = picker.state.data.copy()
    stale = callback(old_action)
    stale.message = stale.message.model_copy(update={"message_id": 9})
    forward = AsyncMock()

    await rental.rental_navigation_middleware(
        forward, stale, {"state": picker.state, "bot": picker.bot},
    )

    forward.assert_not_awaited()
    stale.answer.assert_awaited_once_with(
        rental.t("construction_lead_form_stale", "uk"), show_alert=True,
    )
    assert picker.state.data == current
    picker.bot.delete_message.assert_not_awaited()
    await tap(picker, action(picker, next_action))
    assert picker.state.data[rental.FORM]["step"] != "home"


@pytest.mark.asyncio
async def test_old_jobs_entry_preserves_current_rental_menu(picker):
    await tap(picker, rental.OPEN)
    current = picker.state.data.copy()
    stale = callback(rental.marketplace_jobs.ENTRY)
    stale.message = stale.message.model_copy(update={"message_id": 9})

    async def dispatch(event, data):
        await rental.rental_location_callback(event, data["state"], picker.bot, object())

    await rental.rental_navigation_middleware(dispatch, stale, {"state": picker.state})
    stale.answer.assert_awaited_once_with(
        rental.t("marketplace_screen_expired", "uk"), show_alert=True,
    )
    assert picker.state.data == current


@pytest.mark.asyncio
@pytest.mark.parametrize("leave", ["menu", "start"])
async def test_current_main_menu_and_start_still_leave_marketplace(picker, leave):
    await tap(picker, rental.OPEN)
    event = callback("GLOBAL_MAIN_MENU") if leave == "menu" else message(content="/start")
    forward = AsyncMock()
    await rental.rental_navigation_middleware(forward, event, {"state": picker.state})
    forward.assert_awaited_once()
    assert picker.state.data[rental.FORM] is None


@pytest.mark.asyncio
async def test_missing_city_can_be_selected_in_rentals(picker, monkeypatch):
    load = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(rental, "load_listings", load)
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
    assert picker.state.data[rental.FORM]["step"] == "results"
    load.assert_awaited_once()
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
    menu = picker.draw.await_args.kwargs["reply_markup"]
    assert [[button.text for button in row] for row in menu.inline_keyboard] == [
        ["Шукаю житло"], ["Здаю житло"], [rental.t("main_menu", "uk")],
    ]
    await tap(picker, action(picker, "host"))
    menu = picker.draw.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in menu.inline_keyboard[:3]] == [
        "Вхідні бронювання", "Розмістити оголошення", "Мої оголошення",
    ]
    choice = action(picker, "mine")
    picker.load.assert_not_awaited()
    await tap(picker, choice)
    render.assert_awaited_once()
    assert picker.state.data[rental.FORM]["step"] == "mine"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "rental_host"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "home"
    await tap(picker, action(picker, "seek"))
    assert picker.state.data[rental.FORM]["step"] == "rental_seek"
    picker.load.assert_not_awaited()
    menu = picker.draw.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in menu.inline_keyboard[:2]] == ["Пошук житла", "Мої бронювання"]
    await tap(picker, action(picker, "find"))
    assert picker.state.data[rental.FORM]["step"] == "country"
    picker.load.assert_awaited_once()
    menu = picker.draw.await_args.kwargs["reply_markup"]
    assert all(button.text != "Мої бронювання" for row in menu.inline_keyboard for button in row)
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "rental_seek"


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
    await rental.rental_location_query(message(content="Updated description"), picker.state, picker.bot, object())
    await tap(picker, action(picker, "owned-price"))
    await rental.rental_location_query(message(content="720 EUR / місяць"), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["owned_draft"]["price_text"] == "720 EUR / місяць"
    await tap(picker, action(picker, "owned-price"))
    await tap(picker, action(picker, "owned-clear"))
    assert picker.state.data[rental.FORM]["owned_draft"]["price_text"] is None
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
    await tap(picker, action(picker, "seek"))
    menu = picker.draw.await_args.kwargs["reply_markup"]
    assert any(button.text == "Мої бронювання" for row in menu.inline_keyboard for button in row)
    await tap(picker, action(picker, "booking-list"))
    assert picker.state.data[rental.FORM]["booking_role"] == "guest"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "rental_seek"
    await tap(picker, action(picker, "back"))
    await tap(picker, action(picker, "host"))
    await tap(picker, action(picker, "booking-incoming"))
    assert picker.state.data[rental.FORM]["booking_role"] == "owner"
    await tap(picker, action(picker, "booking-open-0"))
    await tap(picker, action(picker, "booking-chat"))
    text = message(content="Вітаю, щодо бронювання").model_copy(update={"message_id": 41})
    await rental.rental_location_query(text, picker.state, picker.bot, object())
    picker.bot.delete_message.assert_any_await(chat_id=42, message_id=41)
    assert send.await_args.kwargs["form"]["booking_id"] == str(UUID(int=80))
    assert send.await_args.kwargs["body"] == "Вітаю, щодо бронювання"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "booking_card"


@pytest.mark.asyncio
@pytest.mark.parametrize("role, status, conflict", [
    ("owner", "pending", False),
    ("owner", "pending", True),
    ("guest", "pending", False),
    ("owner", "confirmed", False),
])
async def test_booking_chat_confirm_is_available_only_to_pending_owner(picker, monkeypatch, role, status, conflict):
    from contextlib import asynccontextmanager
    from datetime import date
    from services.construction.construction_api_client import ConstructionApiClientError

    booking = SimpleNamespace(
        id=UUID(int=80), check_in=date(2027, 2, 10), check_out=date(2027, 2, 12),
        viewer_role=role, status=status, row_version=7,
    )

    async def confirm(**kwargs):
        if conflict:
            raise ConstructionApiClientError(status_code=409, code="booking_dates_unavailable")
        booking.status = "confirmed"
        booking.row_version += 1
        return booking

    decide = AsyncMock(side_effect=confirm)
    messages = SimpleNamespace(
        data=[SimpleNamespace(sender_role="guest", body="Чи вільно на ці дати?")],
        meta={},
    )

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(
            rental_booking=AsyncMock(return_value=booking),
            rental_booking_messages=AsyncMock(return_value=messages),
            decide_rental_booking=decide,
        )

    monkeypatch.setattr(rental, "bot_application", lambda: object())
    monkeypatch.setattr(rental, "make_platform_bot_api_context", lambda **kwargs: object())
    monkeypatch.setattr(rental, "PlatformBotApiClient", client)
    await picker.state.update_data(**{rental.FORM: {
        "step": "booking_chat", "menu": 10, "token": "active", "sender": 42, "language": "uk",
        "booking_id": str(booking.id), "booking_role": role, "pages": [None],
    }})

    await tap(picker, action(picker, "booking-refresh"))
    button = action(picker, "booking-approve")
    markup = picker.bot.send_message.await_args.kwargs["reply_markup"]
    can_confirm = role == "owner" and status == "pending"
    assert any(item.callback_data == button for row in markup.inline_keyboard for item in row) == can_confirm

    await tap(picker, button)
    assert picker.state.data[rental.FORM]["step"] == "booking_chat"
    if not can_confirm:
        decide.assert_not_awaited()
        return

    decide.assert_awaited_once_with(booking_id=booking.id, expected_row_version=7, decision="confirmed")
    navigation = picker.bot.send_message.await_args
    if conflict:
        assert rental.t("rental_booking_dates_unavailable", "uk") in navigation.args[1]
    else:
        assert rental.t("rental_booking_confirmed", "uk") in navigation.args[1]
        assert all(
            not item.callback_data.endswith(":booking-approve")
            for row in navigation.kwargs["reply_markup"].inline_keyboard for item in row
        )
    assert "Чи вільно на ці дати?" in picker.bot.send_message.await_args_list[-2].args[1]
    await tap(picker, button)
    decide.assert_awaited_once()


@pytest.mark.asyncio
async def test_my_bookings_does_not_show_incoming_bookings(picker, monkeypatch):
    from contextlib import asynccontextmanager

    fetch = AsyncMock(return_value=SimpleNamespace(data=(), meta={}))

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(rental_bookings=fetch)

    monkeypatch.setattr(rental, "bot_application", lambda: object())
    monkeypatch.setattr(rental, "make_platform_bot_api_context", lambda **kwargs: object())
    monkeypatch.setattr(rental, "PlatformBotApiClient", client)
    form = {"language": "uk", "step": "booking_list", "booking_role": "guest", "pages": [None], "token": "test"}
    title, rows, _ = await rental.render_booking_screen(form, bot=picker.bot, event_update=object())
    assert rental.t("rental_bookings", "uk") in title
    assert rows == []
    assert rental.change_booking_screen(form, "booking-show-owner") is None


@pytest.mark.asyncio
async def test_booking_list_buttons_show_listing_identity(picker, monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import date

    base = dict(
        check_in=date(2027, 1, 10), check_out=date(2027, 1, 13), status="pending",
        listing_property_type="house",
    )
    items = (
        SimpleNamespace(**base, id=UUID(int=21), listing_city_name="Лісабон"),
        SimpleNamespace(**base, id=UUID(int=22), listing_city_name=None),
    )

    fetch_bookings = AsyncMock(return_value=SimpleNamespace(data=items, meta={}))

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(rental_bookings=fetch_bookings)

    monkeypatch.setattr(rental, "bot_application", lambda: object())
    monkeypatch.setattr(rental, "make_platform_bot_api_context", lambda **kwargs: object())
    monkeypatch.setattr(rental, "PlatformBotApiClient", client)
    form = {"language": "uk", "step": "booking_list", "booking_role": "owner", "pages": [None], "token": "test"}
    _, rows, _ = await rental.render_booking_screen(form, bot=picker.bot, event_update=object())
    fetch_bookings.assert_awaited_once_with(role="owner", cursor=None, language="uk")
    assert len(rows) == 2
    assert rental.change_booking_screen(form, "booking-show-guest") is None
    assert rows[0][0].text.startswith("Лісабон · 10.01.2027 — 13.01.2027")
    assert rows[1][0].text.startswith("Будинок · 10.01.2027 — 13.01.2027")
    assert rows[0][0].callback_data == "RL:test:booking-open-0"
    assert rows[1][0].callback_data == "RL:test:booking-open-1"
    assert form["booking_ids"] == [str(item.id) for item in items]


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
    await rental.rental_location_query(message(content="10.02.2027"), picker.state, picker.bot, object())
    await rental.rental_location_query(message(content="12.02.2027"), picker.state, picker.bot, object())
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
    markup = picker.draw.await_args.kwargs["reply_markup"]
    buttons = [button for row in markup.inline_keyboard for button in row if button.callback_data == "GLOBAL_MAIN_MENU"]
    assert [button.text for button in buttons] == [rental.t("main_menu", "ru")]
    await tap(picker, action(picker, "find"))
    assert picker.load.await_args.kwargs["language"] == "ru"
    assert picker.state.data[rental.FORM]["language"] == "ru"


@pytest.mark.asyncio
async def test_direct_entries_restore_search_independently(picker, monkeypatch):
    from handlers import marketplace_jobs

    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    jobs = AsyncMock(return_value=empty)
    listing = SimpleNamespace(
        id=UUID(int=30), property_type="room", rental_term="under_one_month",
        country_name="Португалія", city_name="Лісабон", description=None,
    )
    housing = AsyncMock(return_value=SimpleNamespace(data=(listing,), meta=empty.meta))
    monkeypatch.setattr(marketplace_jobs, "job_api", jobs)
    monkeypatch.setattr(rental, "load_listings", housing)

    await tap(picker, "M_FIND_JOBS")
    form = picker.state.data[rental.FORM]
    assert form["step"] == "job_results" and form["country"] is None
    assert jobs.await_args.kwargs["work_mode"] == "all"
    assert "country_id" not in jobs.await_args.kwargs
    assert "Усі доступні місця" in picker.draw.await_args.kwargs["text"]
    picker.load.assert_not_awaited()

    await tap(picker, action(picker, "job-filters"))
    await tap(picker, action(picker, "job-filter-mode"))
    await tap(picker, action(picker, "job-search-mode-on_site"))
    assert jobs.await_args.kwargs["work_mode"] == "on_site"
    assert "city_id" not in jobs.await_args.kwargs
    picker.load.assert_not_awaited()

    await tap(picker, action(picker, "job-filter-title"))
    await rental.rental_location_query(message(content="Електрик"), picker.state, picker.bot, object())
    await tap(picker, action(picker, "search-place"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    assert jobs.await_args.kwargs["role_query"] == "Електрик"
    assert jobs.await_args.kwargs["city_id"] == UUID(int=2)

    await tap(picker, action(picker, "job-filters"))
    await tap(picker, action(picker, "job-filter-mode"))
    await tap(picker, action(picker, "job-search-mode-remote"))
    assert jobs.await_args.kwargs["work_mode"] == "remote"
    assert jobs.await_args.kwargs["role_query"] == "Електрик"
    assert "country_id" not in jobs.await_args.kwargs and "city_id" not in jobs.await_args.kwargs
    assert "Країну кандидата не вибрано" in picker.draw.await_args.kwargs["text"]
    assert picker.state.data[rental.FORM]["city"]["id"] == str(UUID(int=2))
    await tap(picker, action(picker, "job-filters"))
    await tap(picker, action(picker, "job-filter-mode"))
    await tap(picker, action(picker, "job-search-mode-on_site"))
    assert jobs.await_args.kwargs["city_id"] == UUID(int=2)
    assert jobs.await_args.kwargs["role_query"] == "Електрик"

    await rental.rental_navigation_middleware(
        AsyncMock(), callback("GLOBAL_MAIN_MENU"), {"state": picker.state, "bot": picker.bot},
    )
    assert picker.state.data[rental.FORM] is None
    await tap(picker, "M_FIND_RENTAL")
    form = housing.await_args.kwargs["form"]
    assert form["step"] == "results" and form["country"] is None
    assert "job_title_query" not in form
    await tap(picker, action(picker, "types"))
    await tap(picker, action(picker, "types-room"))
    assert housing.await_args.kwargs["form"]["property_type"] == "room"

    await tap(picker, "M_FIND_JOBS")
    assert jobs.await_args.kwargs["city_id"] == UUID(int=2)
    assert jobs.await_args.kwargs["role_query"] == "Електрик"
    assert jobs.await_args.kwargs["work_mode"] == "on_site"
    await tap(picker, "M_FIND_RENTAL")
    assert housing.await_args.kwargs["form"]["property_type"] == "room"
    assert housing.await_args.kwargs["form"]["country"] is None

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_VACANCY_SEARCH_MODES_V1


@pytest.mark.asyncio
async def test_empty_rental_catalog_allows_setting_filters_from_first_screen(picker, monkeypatch):
    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    load = AsyncMock(return_value=empty)
    monkeypatch.setattr(rental, "load_listings", load)

    await tap(picker, "M_FIND_RENTAL")
    keyboard = picker.draw.await_args.kwargs["reply_markup"].inline_keyboard
    assert [[button.text for button in row] for row in keyboard[:2]] == [
        ["Обрати місто", "До € / місяць"],
        ["Тип нерухомості", "Ще"],
    ]
    for command in ("search-place", "pick-0", "pick-0", "types", "types-room", "rental-more",
                    "terms", "terms-under_one_month", "budget"):
        await tap(picker, action(picker, command))
    await rental.rental_location_query(message(content="700"), picker.state, picker.bot, object())
    form = picker.state.data[rental.FORM]
    assert form["city"]["id"] == str(UUID(int=2))
    assert form["property_type"] == "room" and form["rental_term"] == "under_one_month"
    assert form["max_monthly_eur"] == "700"
    keyboard = picker.tracked.await_args.kwargs["reply_markup"].inline_keyboard
    actions = {button.callback_data.split(":")[-1] for row in keyboard for button in row}
    assert {"clear-budget", "clear-type", "clear-term", "budget", "types", "rental-more"} <= actions

    await tap(picker, action(picker, "clear-budget"))
    form = load.await_args.kwargs["form"]
    assert form["max_monthly_eur"] is None and form["city"]["id"] == str(UUID(int=2))
    assert form["property_type"] == "room" and form["rental_term"] == "under_one_month"


@pytest.mark.asyncio
async def test_rental_empty_results_clear_only_the_chosen_filter(picker, monkeypatch):
    from services.construction.construction_api_client import ConstructionApiClientError

    item = SimpleNamespace(
        id=UUID(int=30), property_type="room", rental_term="under_one_month",
        country_name="Португалія", city_name="Лісабон", description=None,
    )
    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    positive = SimpleNamespace(data=(item,), meta=SimpleNamespace(next_cursor=None))
    load = AsyncMock(side_effect=[
        positive, positive, positive, empty, empty, empty,
        ConstructionApiClientError(status_code=503, code="service_unavailable"), empty,
    ])
    monkeypatch.setattr(rental, "load_listings", load)
    entry = await tap(picker, "M_FIND_RENTAL")
    entry.answer.assert_awaited_once_with(rental.t("marketplace_rent_loading", "uk"))
    await tap(picker, action(picker, "search-place"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "types"))
    await tap(picker, action(picker, "types-room"))

    def actions():
        keyboard = picker.draw.await_args.kwargs["reply_markup"].inline_keyboard
        return {button.callback_data.split(":")[-1] for row in keyboard for button in row}

    controls = picker.bot.send_message.await_args.kwargs["reply_markup"]
    filters = {button.callback_data.split(":")[-1] for row in controls.inline_keyboard for button in row}
    assert filters == {"search-place", "budget", "types", "rental-more", "GLOBAL_MAIN_MENU"}
    count = load.await_count
    await tap(picker, action(picker, "rental-more"))
    assert actions() == {"terms", "back", "GLOBAL_MAIN_MENU"}
    await tap(picker, action(picker, "terms"))
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "rental_more"
    assert load.await_count == count
    await tap(picker, action(picker, "terms"))
    await tap(picker, action(picker, "terms-under_one_month"))

    assert actions() == filters | {"clear-type", "clear-term"}
    assert rental.t("rental_listings_empty", "uk") in picker.draw.await_args.kwargs["text"]
    stale = action(picker, "clear-term")
    await tap(picker, action(picker, "clear-type"))
    form = load.await_args.kwargs["form"]
    assert form["property_type"] is None and form["rental_term"] == "under_one_month"
    assert form["city"]["id"] == str(UUID(int=2)) and form["pages"] == [None]
    assert actions() == filters | {"clear-term"}
    assert (await tap(picker, stale)).answer.await_args.kwargs["show_alert"] is True

    await tap(picker, action(picker, "clear-term"))
    assert load.await_args.kwargs["form"]["rental_term"] is None
    assert actions() == filters
    await tap(picker, "M_FIND_RENTAL")
    assert "retry" in actions() and "clear-type" not in actions()
    assert rental.t("rental_load_failed", "uk") in picker.draw.await_args.kwargs["text"]
    await tap(picker, action(picker, "retry"))
    assert actions() == filters

# MARKETPLACE_RENTAL_EMPTY_RESULTS_V1

# MARKETPLACE_VACANCY_ROLE_QUERY_V1


@pytest.mark.asyncio
async def test_direct_rental_city_conflict_preserves_suggestions_and_requires_a_choice(picker, monkeypatch):
    from services.marketplace_rental_geography import RentalCityAlternative

    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    listing = SimpleNamespace(
        id=UUID(int=30), property_type="room", rental_term="under_one_month",
        country_name="Португалія", city_name="Лісабон", description=None,
    )
    results = AsyncMock(return_value=SimpleNamespace(data=(listing,), meta=empty.meta))
    portuguese = RentalCityAlternative(
        country=RentalLocationItem(id=UUID(int=6), name="Португалія"),
        city=RentalLocationItem(id=UUID(int=7), name="Лісабон"),
    )
    picker.load.side_effect = [page(1, "Іспанія"), page(2, "Мадрид"), empty, page(2, "Мадрид"), empty]
    monkeypatch.setattr(rental, "load_listings", results)
    monkeypatch.setattr(rental, "load_city_alternatives", AsyncMock(return_value=(portuguese,)))
    external = AsyncMock()
    monkeypatch.setattr(rental, "external_rental_city", external)

    await tap(picker, "M_FIND_RENTAL")
    await tap(picker, action(picker, "types"))
    await tap(picker, action(picker, "types-room"))
    await tap(picker, action(picker, "search-place"))
    await tap(picker, action(picker, "pick-0"))

    async def type_lisbon():
        await rental.rental_location_query(message(content="Лісабон"), picker.state, picker.bot, object())
        selected = picker.state.data[rental.FORM]
        assert selected["step"] == "city"
        assert selected["country"]["name"] == "Іспанія"
        buttons = picker.tracked.await_args.kwargs["reply_markup"].inline_keyboard
        assert {row[0].text for row in buttons} >= {"Лісабон · Португалія", "Залишити країну", "Мадрид"}

    await type_lisbon()
    await tap(picker, action(picker, "city-stay"))
    assert picker.load.await_args.kwargs["q"] is None
    await type_lisbon()
    assert results.await_count == 2
    await tap(picker, action(picker, "city-alternative-0"))
    form = results.await_args.kwargs["form"]
    assert form["country"]["id"] == str(UUID(int=6)) and form["city"]["id"] == str(UUID(int=7))
    assert form["property_type"] == "room" and form["pages"] == [None]
    external.assert_not_awaited()

# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_direct_vacancy_phrase_applies_only_a_resolved_city(picker, monkeypatch, ambiguous):
    from handlers import marketplace_jobs
    from services.marketplace_rental_geography import RentalCityAlternative, VacancyPhrasePlace

    portugal = RentalCityAlternative(
        country=RentalLocationItem(id=UUID(int=1), name="Португалія"),
        city=RentalLocationItem(id=UUID(int=2), name="Кашкайш"),
    )
    other = RentalCityAlternative(
        country=RentalLocationItem(id=UUID(int=3), name="Іспанія"),
        city=RentalLocationItem(id=UUID(int=4), name="Кашкайш"),
    )
    match = VacancyPhrasePlace(role_query="eletricista", places=(portugal, other) if ambiguous else (portugal,))
    findings = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    resolve = AsyncMock(return_value=match)

    async def job_api(*, method, **kwargs):
        handler = resolve if method == "resolve_vacancy_phrase" else findings
        return await handler(**kwargs)

    monkeypatch.setattr(marketplace_jobs, "job_api", job_api)
    await tap(picker, "M_FIND_JOBS")
    await rental.rental_location_query(message(content="eletricista Cascais"), picker.state, picker.bot, object())
    assert resolve.await_args.kwargs["query"] == "eletricista Cascais"

    if ambiguous:
        assert picker.state.data[rental.FORM]["step"] == "job_phrase_places"
        assert picker.state.data[rental.FORM]["country"] is None
        assert findings.await_count == 1
        await tap(picker, action(picker, "job-phrase-city-0"))
    assert picker.state.data[rental.FORM]["step"] == "job_results"
    assert findings.await_args.kwargs["role_query"] == "eletricista"
    assert findings.await_args.kwargs["country_id"] == UUID(int=1)
    assert findings.await_args.kwargs["city_id"] == UUID(int=2)
    assert findings.await_args.kwargs["cursor"] is None

# MARKETPLACE_JOB_CITY_PHRASE_V1


@pytest.mark.asyncio
async def test_stale_direct_search_offers_read_only_recovery(picker, monkeypatch):
    from handlers import marketplace_jobs

    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    jobs = AsyncMock(return_value=empty)
    rentals = AsyncMock(return_value=empty)
    edit_markup = AsyncMock()
    picker.bot.edit_message_reply_markup = edit_markup
    monkeypatch.setattr(marketplace_jobs, "job_api", jobs)
    monkeypatch.setattr(rental, "load_listings", rentals)
    await picker.state.update_data(**{rental.MARKETPLACE_SEARCH_HISTORY: {"jobs": {
        "sender": 42, "job_title_query": "Електрик", "job_search_mode": "on_site", "pages": [None],
    }}})

    await tap(picker, "M_FIND_JOBS")
    previous_markup = picker.draw.await_args.kwargs["reply_markup"]
    old_button = next(
        button for row in previous_markup.inline_keyboard for button in row
        if button.callback_data.endswith(":job-filter-title")
    )
    assert old_button.callback_data.startswith("RLJ:")
    await tap(picker, "M_FIND_RENTAL")
    current = picker.state.data.copy()
    stale = callback(old_button.callback_data)
    stale.message = stale.message.model_copy(update={"message_id": 9, "reply_markup": previous_markup})

    async def dispatch(event, data):
        await rental.rental_location_callback(event, data["state"], picker.bot, object())

    await rental.rental_navigation_middleware(dispatch, stale, {"state": picker.state})
    stale.answer.assert_awaited_once_with(rental.t("marketplace_use_recovery_button", "uk"))
    assert picker.state.data == current
    assert jobs.await_count == 1
    assert edit_markup.await_args.kwargs["message_id"] == 9
    markup = edit_markup.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "RL:recover:jobs"

    invalid = await tap(picker, "RL:recover:jobs", message_id=9)
    assert invalid.answer.await_args.kwargs["show_alert"] is True
    assert picker.state.data == current

    recover = callback("RL:recover:jobs")
    recover.message = recover.message.model_copy(update={"message_id": 9, "reply_markup": markup})
    await rental.rental_location_callback(recover, picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "job_results"
    assert jobs.await_count == 2
    assert jobs.await_args.kwargs["role_query"] == "Електрик"
    assert jobs.await_args.kwargs["work_mode"] == "on_site"

# MARKETPLACE_STALE_SEARCH_RECOVERY_V1


@pytest.mark.asyncio
async def test_rental_budget_persists_and_clears_independently(picker, monkeypatch):
    listing = SimpleNamespace(
        id=UUID(int=30), property_type="room", rental_term="under_one_month",
        price_amount="550.00", price_currency="EUR", price_period="month",
        country_name="Португалія", city_name="Лісабон", description=None,
    )
    full = SimpleNamespace(data=(listing,), meta=SimpleNamespace(next_cursor=None))
    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    load = AsyncMock(side_effect=[full, full, empty, empty, full])
    monkeypatch.setattr(rental, "load_listings", load)
    await tap(picker, "M_FIND_RENTAL")
    heading, card, navigation = picker.bot.send_message.await_args_list[-3:]
    assert "Усі доступні місця" in heading.args[1] and "На цій сторінці: 1" in heading.args[1]
    assert "550 EUR / місяць" in card.args[1]
    assert navigation.args[1] == "Уточнити пошук"
    assert "reply_markup" not in heading.kwargs and navigation.kwargs["reply_markup"] is not None
    header_id = picker.state.data[rental.FORM]["result_header_message_id"]
    assert header_id not in picker.state.data[rental.FORM]["result_card_message_ids"]
    await tap(picker, action(picker, "types"))
    picker.bot.delete_message.assert_any_await(chat_id=42, message_id=header_id)
    await tap(picker, action(picker, "types-room"))
    await tap(picker, action(picker, "budget"))
    await rental.rental_location_query(message(content="500,50"), picker.state, picker.bot, object())
    assert load.await_args.kwargs["form"]["max_monthly_eur"] == "500.5"
    assert "500.5 €" in picker.tracked.await_args.kwargs["text"]
    await tap(picker, "M_FIND_RENTAL")
    assert load.await_args.kwargs["form"]["max_monthly_eur"] == "500.5"
    await tap(picker, action(picker, "clear-budget"))
    form = load.await_args.kwargs["form"]
    assert form["max_monthly_eur"] is None and form["property_type"] == "room"

# MARKETPLACE_RENTAL_BUDGET_TELEGRAM_V1

# MARKETPLACE_JOB_REMOTE_GEOGRAPHY_TELEGRAM_V1

# MARKETPLACE_RENTAL_SECONDARY_FILTERS_V1

# MARKETPLACE_JOB_SCHEDULE_TELEGRAM_V1

# MARKETPLACE_SEARCH_RESULTS_HEADER_V1


@pytest.fixture
def saved_marketplace_search(picker, monkeypatch):
    from contextlib import asynccontextmanager

    keys = rental.TELEGRAM_MARKETPLACE_SEARCH_KEYS
    metadata = {
        keys["jobs"]: {"job_title_query": "Електрик"},
        keys["rental"]: {"property_type": "room", "max_monthly_eur": "700"},
    }
    user = SimpleNamespace(id=UUID(int=1), tenant_id=UUID(int=2), status="active", extra_metadata=metadata)
    session = SimpleNamespace(commit=AsyncMock())

    async def write(*, user_id, tenant_id, section, preference):
        assert user_id == user.id and tenant_id == user.tenant_id
        metadata[keys[section]] = preference

    save = AsyncMock(side_effect=write)

    @asynccontextmanager
    async def get_session():
        yield session

    users = SimpleNamespace(
        get_user_by_telegram_id=AsyncMock(return_value=user),
        repository=SimpleNamespace(remember_marketplace_search=save),
    )
    monkeypatch.setattr(rental, "UserService", lambda _: users)
    monkeypatch.setattr(rental, "get_session", get_session)
    monkeypatch.setattr(rental, "load_marketplace_search", load_marketplace_search)
    monkeypatch.setattr(rental, "persist_marketplace_search", persist_marketplace_search)
    return metadata, keys, save


def marketplace_results_for_page(cursor, *, jobs=False):
    vacancy = {
        "id": str(UUID(int=30)), "title": "Електрик", "description": "Робота на об’єкті",
        "work_mode": "remote",
    }
    item = SimpleNamespace(model_dump=lambda **_: vacancy) if jobs else SimpleNamespace(
        id=UUID(int=31), property_type="room", rental_term="under_one_month", description=None,
    )
    next_cursor = {None: "MQ", "MQ": "Mg"}.get(cursor)
    return SimpleNamespace(data=(item,), meta=SimpleNamespace(next_cursor=next_cursor))


@pytest.mark.asyncio
async def test_jobs_and_housing_restore_separate_pages_after_restart(picker, monkeypatch, saved_marketplace_search):
    metadata, keys, save = saved_marketplace_search

    async def search_jobs(**query):
        assert query["role_query"] == "Електрик"
        return marketplace_results_for_page(query["cursor"], jobs=True)

    async def search_rentals(*, form, **_):
        assert form["property_type"] == "room" and form["max_monthly_eur"] == "700"
        return marketplace_results_for_page(form["pages"][-1])

    jobs = AsyncMock(side_effect=search_jobs)
    housing = AsyncMock(side_effect=search_rentals)
    monkeypatch.setattr(marketplace_jobs, "job_api", jobs)
    monkeypatch.setattr(rental, "load_listings", housing)

    await tap(picker, "M_FIND_JOBS")
    assert jobs.await_args.kwargs["cursor"] is None
    await tap(picker, action(picker, "next"))
    await tap(picker, action(picker, "next"))
    assert metadata[keys["jobs"]]["pages"] == [None, "MQ", "Mg"]
    await tap(picker, "M_FIND_RENTAL")
    assert housing.await_args.kwargs["form"]["pages"] == [None]
    await tap(picker, action(picker, "next"))
    assert metadata[keys["rental"]]["pages"] == [None, "MQ"]
    save.reset_mock()

    picker.state = State()
    await tap(picker, "M_FIND_JOBS")
    assert jobs.await_args.kwargs["cursor"] == "Mg"
    await tap(picker, "M_FIND_RENTAL")
    assert housing.await_args.kwargs["form"]["pages"] == [None, "MQ"]
    save.assert_not_awaited()

    await tap(picker, "M_FIND_JOBS")
    await tap(picker, action(picker, "previous"))
    assert jobs.await_args.kwargs["cursor"] == "MQ"
    assert metadata[keys["jobs"]]["pages"] == [None, "MQ"]
    await tap(picker, "M_FIND_RENTAL")
    await tap(picker, action(picker, "previous"))
    assert housing.await_args.kwargs["form"]["pages"] == [None]
    assert metadata[keys["rental"]]["pages"] == [None]
    assert metadata[keys["jobs"]]["pages"] == [None, "MQ"]


@pytest.mark.asyncio
@pytest.mark.parametrize("section", ["jobs", "rental"])
@pytest.mark.parametrize("problem", ["invalid_cursor", "empty", "offline"])
async def test_saved_page_falls_back_only_if_unavailable(picker, monkeypatch, saved_marketplace_search, section, problem):
    from services.construction.construction_api_client import ConstructionApiClientError

    metadata, keys, save = saved_marketplace_search
    metadata[keys[section]]["pages"] = [None, "MQ"]
    calls = []
    jobs_section = section == "jobs"

    def page_for(cursor):
        calls.append(cursor)
        if cursor is not None:
            if problem == "invalid_cursor":
                raise ConstructionApiClientError(status_code=422, code="invalid_cursor")
            if problem == "offline" and len(calls) == 1:
                raise ConstructionApiClientError(status_code=503, code="service_unavailable")
            if problem == "empty":
                return SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
        return marketplace_results_for_page(cursor, jobs=jobs_section)

    async def search_jobs(**query):
        assert query["role_query"] == "Електрик"
        return page_for(query["cursor"])

    async def search_rentals(*, form, **_):
        assert form["property_type"] == "room" and form["max_monthly_eur"] == "700"
        return page_for(form["pages"][-1])

    monkeypatch.setattr(marketplace_jobs, "job_api", search_jobs)
    monkeypatch.setattr(rental, "load_listings", search_rentals)
    await tap(picker, "M_FIND_JOBS" if jobs_section else "M_FIND_RENTAL")
    if problem == "offline":
        assert calls == ["MQ"]
        assert metadata[keys[section]]["pages"] == [None, "MQ"]
        save.assert_not_awaited()
        await tap(picker, action(picker, "retry"))
        assert calls == ["MQ", "MQ"]
        assert picker.state.data[rental.FORM]["pages"] == [None, "MQ"]
    else:
        assert calls == ["MQ", None]
        assert picker.state.data[rental.FORM]["pages"] == [None]
        assert metadata[keys[section]]["pages"] == [None]


@pytest.mark.parametrize("language,label", [
    ("uk", "Продукти Sivita"),
    ("ru", "Продукты Sivita"),
    ("en", "Sivita products"),
    ("pt", "Produtos Sivita"),
    ("pl", "Produkty Sivita"),
    ("de", "Sivita-Produkte"),
    ("nl", "Sivita-producten"),
])
def test_products_menu_uses_localized_label_and_existing_navigation(language, label):
    from handlers.start import suites_keyboard
    from ui.texts import t

    buttons = [button for row in all_services_keyboard(language).inline_keyboard for button in row]
    entry, = (button for button in buttons if button.callback_data == "M_SUITES")
    assert entry.text == f"📦 {label}"
    assert t("suites_title", language).splitlines()[0] == entry.text
    assert [row[0].callback_data for row in suites_keyboard(language).inline_keyboard] == [
        "M_SUITE_CONSTRUCTION", "M_ALL_SERVICES", "GLOBAL_MAIN_MENU",
    ]
