"""Telegram country and city selector for marketplace rentals."""
from contextlib import suppress
from datetime import date, datetime
from functools import lru_cache
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from api.marketplace_chat_notifications import CHAT_NOTICE_PREFIX, parse_chat_notice
from api.platform_bot_context import make_platform_bot_api_context
from api.telegram_auth import TelegramAuthenticationError
from database.session import get_session
from handlers import marketplace_job_application_ui, marketplace_jobs
from handlers.start import main_menu_transition_lock, normalize_language
from services.construction.construction_api_client import ConstructionApiClientError
from services.marketplace_rental_publication import RENTAL_PRICE_TEXT_LIMIT
from services.platform_bot_api_client import PlatformBotApiClient
from services.user_start import UserStartService
from ui.texts import t
from utils.telegram_cleanup import split_telegram_text
from utils.telegram_cleanup import (
    delete_telegram_messages, edit_or_replace_menu_message, edit_or_replace_tracked_menu_message,
)


router = Router(name="marketplace_rental")
FORM = "marketplace_rental_location"
OPEN = "M_RENTAL"
PREFIX = "RL:"
RENTAL_TEXT_FIELDS = {
    "description": ("description", 1000),
    "price": ("price_text", RENTAL_PRICE_TEXT_LIMIT),
}
PUBLICATION_TEXT_NEXT = {
    "pub_description": "pub_price", "pub_price": "pub_review",
}
OWNED_TEXT_STEPS = tuple(f"owned_{name}" for name in RENTAL_TEXT_FIELDS)


def rental_price_line(price, language):
    value = price or t("jobs_field_unspecified", language)
    return f"{t('rental_price_label', language)}: {value}"


@lru_cache(maxsize=1)
def bot_application():
    from api.platform_bot_application import create_platform_bot_application
    return create_platform_bot_application()


async def load_places(*, bot, event_update, country_id, q, cursor, language):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.rental_locations(country_id=country_id, q=q, cursor=cursor, language=language)


async def external_rental_city(*, bot, event_update, form, key=None):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    params = {
        "country_id": UUID(form["country"]["id"]),
        "query": form["query"],
        "language": form["language"],
    }
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        if key is None:
            return await client.discover_rental_cities(**params)
        return await client.confirm_rental_city(**params, key=key)


async def get_rental_language(telegram_user_id, fallback):
    async with get_session() as session:
        return await UserStartService(session).get_language(
            platform_user_id=telegram_user_id, fallback_language=fallback,
        )


def is_rental_entry(message, entry=OPEN):
    keyboard = message.reply_markup
    return keyboard is not None and any(
        button.callback_data == entry for row in keyboard.inline_keyboard for button in row
    )


def is_private(message, sender):
    return (
        isinstance(message, Message) and sender is not None and not sender.is_bot
        and message.chat.type == "private" and message.chat.id == sender.id
    )


def current_form(data, sender_id):
    form = data.get(FORM)
    if (
        isinstance(form, dict) and form.get("sender") == sender_id
        and form.get("menu") == data.get("last_menu_message_id") and form.get("menu") is not None
    ):
        return form
    return None


async def cleanup_rental_messages(bot, chat_id, message_ids):
    if bot is not None and message_ids:
        with suppress(TelegramAPIError):
            await delete_telegram_messages(bot=bot, chat_id=chat_id, message_ids=message_ids)


def result_card_ids(form):
    return form.get("result_card_message_ids", form.get("job_result_card_message_ids"))


def listing_card_message_ids(form):
    return [*form.get("owned_card_message_ids", []), *(result_card_ids(form) or [])]


async def rental_navigation_middleware(handler, event, data):
    state = data.get("state")
    if isinstance(event, Message):
        command = (event.text or "").split(maxsplit=1)
        leaving = bool(command and command[0].split("@", 1)[0] == "/start")
    else:
        value = getattr(event, "data", None) or ""
        leaving = value not in (OPEN, marketplace_jobs.ENTRY) and not value.startswith(PREFIX)
    if state is not None and leaving and (await state.get_data()).get(FORM):
        async with main_menu_transition_lock(state):
            current = await state.get_data()
            form = current.get(FORM)
            if form:
                if not isinstance(event, Message) and (
                    value in ("M_SUITES", "M_SUITE_CONSTRUCTION") or value.startswith(("CS_", "OC:"))
                ):
                    source = event.message
                    sender = event.from_user
                    if (
                        is_private(source, sender)
                        and current_form(current, sender.id) is not None
                        and source.message_id != form["menu"]
                    ):
                        await event.answer(t("construction_lead_form_stale", form["language"]), show_alert=True)
                        return
                await state.update_data(**{FORM: None})
                await clear_booking_chat_messages(
                    data.get("bot"), form["sender"], form.get("booking_chat_message_ids"),
                )
                await cleanup_rental_messages(
                    data.get("bot"), form["sender"], listing_card_message_ids(form),
                )
    return await handler(event, data)


def place_button(form, text, action):
    return InlineKeyboardButton(text=text, callback_data=f"{PREFIX}{form['token']}:{action}")


PROPERTY_TYPES = ("apartment", "house", "room")
RENTAL_TERMS = ("under_one_month", "one_to_under_three_months", "three_months_to_one_year")


async def load_listings(*, bot, event_update, form):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.search_rentals(
            country_id=UUID(form["country"]["id"]), city_id=UUID(form["city"]["id"]),
            property_type=form.get("property_type"), rental_term=form.get("rental_term"),
            cursor=form["pages"][-1],
        )


def filter_label(code, language):
    if code is None:
        return t("rental_any", language)
    if code in PROPERTY_TYPES or code in RENTAL_TERMS:
        return t("rental_" + code, language)
    return code.replace("_", " ")


async def load_listing_detail(*, bot, event_update, listing_id):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.rental_listing_detail(listing_id=listing_id)


async def render_rental_detail(form, *, bot, event_update):
    language = form["language"]
    form["booking_target"] = None
    place = f"{form['country']['name']} · {form['city']['name']}"
    try:
        item = await load_listing_detail(
            bot=bot, event_update=event_update, listing_id=UUID(form["listing_id"]),
        )
    except ConstructionApiClientError as error:
        if error.status_code == 404:
            return place + "\n\n" + t("rental_listing_unavailable", language), []
        return place + "\n\n" + t("rental_load_failed", language), [
            [place_button(form, t("search_geo_retry", language), "retry")],
        ]
    except TelegramAuthenticationError:
        return place + "\n\n" + t("rental_load_failed", language), []

    if str(item.country_id) != form["country"]["id"] or str(item.city_id) != form["city"]["id"]:
        return place + "\n\n" + t("rental_listing_unavailable", language), []
    text = place + "\n\n" + filter_label(item.property_type, language)
    text += " · " + filter_label(item.rental_term, language)
    text += "\n" + rental_price_line(getattr(item, "price_text", None), language)
    if item.description:
        text += "\n\n" + (item.description[:1000] + "…" if len(item.description) > 1000 else item.description)
    form["booking_target"] = str(item.id)
    return text, [[place_button(form, t("rental_booking_start", language), "booking-start")]]


async def render_rental_search(form, *, bot, event_update):
    if form["step"] == "detail":
        text, rows = await render_rental_detail(form, bot=bot, event_update=event_update)
        return text, rows, []
    language = form["language"]
    place = f"{form['country']['name']} · {form['city']['name']}"
    text = place
    kind = filter_label(form.get("property_type"), language)
    term = filter_label(form.get("rental_term"), language)
    text += f"\n{t('rental_filter_type', language)}: {kind}"
    text += f"\n{t('rental_filter_term', language)}: {term}"
    step = form["step"]

    if step == "selected":
        return text, [
            [place_button(form, t("rental_filter_type", language), "types")],
            [place_button(form, t("rental_filter_term", language), "terms")],
            [place_button(form, t("rental_search", language), "search")],
        ], []
    if step in ("types", "terms"):
        codes = PROPERTY_TYPES if step == "types" else RENTAL_TERMS
        label = "rental_filter_type" if step == "types" else "rental_filter_term"
        return text + "\n\n" + t(label, language), [
            [place_button(form, filter_label(code, language), f"{step}-{code or 'any'}")]
            for code in (None, *codes)
        ], []

    form["listing_ids"] = []
    try:
        page = await load_listings(bot=bot, event_update=event_update, form=form)
    except (ConstructionApiClientError, TelegramAuthenticationError):
        return text + "\n\n" + t("rental_load_failed", language), [
            [place_button(form, t("search_geo_retry", language), "retry")],
        ], []
    form["next"] = page.meta.next_cursor
    form["listing_ids"] = [str(item.id) for item in page.data]
    cards = []
    for index, item in enumerate(page.data):
        kind = filter_label(item.property_type, language)
        term = filter_label(item.rental_term, language)
        price = rental_price_line(getattr(item, "price_text", None), language)
        card = f"{kind} · {term}\n{place}\n{price}"
        summary = " ".join((item.description or "").split())
        if len(summary) > 180:
            summary = summary[:180].rstrip() + "…"
        if summary:
            card += f"\n\n{t('rental_description_label', language)}\n{summary}"
        button = place_button(form, t("rental_open_listing", language), f"listing-{index}")
        cards.append((card, InlineKeyboardMarkup(inline_keyboard=[[button]])))
    text += "\n\n" + t("rental_found_listings" if cards else "rental_listings_empty", language)
    navigation = []
    if len(form["pages"]) > 1:
        navigation.append(place_button(form, "←", "previous"))
    if form["next"] is not None:
        navigation.append(place_button(form, "→", "next"))
    return text, [navigation] if navigation else [], cards


def change_filters(form, action):
    step = form["step"]
    if step == "detail" and action == "back":
        return {**form, "step": "results", "listing_id": None}
    if step == "results" and action.startswith("listing-"):
        choices = form.get("listing_ids", [])
        index = action.removeprefix("listing-")
        if index in {str(position) for position in range(len(choices))}:
            return {**form, "step": "detail", "listing_id": choices[int(index)]}
    if step == "selected" and action == "publish":
        return {**form, "step": "pub_type", "draft": {}, "publication_notice": False}
    if step == "selected" and action in ("types", "terms", "search"):
        return {**form, "step": "results" if action == "search" else action, "pages": [None]}
    if step in ("types", "terms", "results") and action == "back":
        return {**form, "step": "selected", "pages": [None]}
    if step == "types" and action.startswith("types-"):
        value = action.removeprefix("types-")
        if value in ("any", *PROPERTY_TYPES):
            return {**form, "property_type": None if value == "any" else value, "step": "selected"}
    if step == "terms" and action.startswith("terms-"):
        value = action.removeprefix("terms-")
        if value in ("any", *RENTAL_TERMS):
            return {**form, "rental_term": None if value == "any" else value, "step": "selected"}
    return None


def publication_rows(form):
    language = form["language"]
    step = form["step"]
    draft = form["draft"]
    place = f"{form['country']['name']} · {form['city']['name']}"
    if step in ("pub_done", "pub_uncertain", "pub_pending"):
        key = "rental_published" if step == "pub_done" else "rental_publish_uncertain"
        next_label = "rental_mine" if form.get("publication_origin") else "back"
        return place + "\n\n" + t(key, language), [
            [place_button(form, t(next_label, language), "pub_return")],
        ]

    rows = []
    text = place
    if step == "pub_type":
        text += "\n\n" + t("rental_filter_type", language)
        rows = [[place_button(form, filter_label(code, language), "pub_type-" + code)] for code in PROPERTY_TYPES]
    elif step == "pub_term":
        text += "\n\n" + t("rental_filter_term", language)
        rows = [[place_button(form, filter_label(code, language), "pub_term-" + code)] for code in RENTAL_TERMS]
    elif step in PUBLICATION_TEXT_NEXT:
        text += "\n\n" + t("rental_" + step, language)
        rows = [[place_button(form, t("rental_pub_skip", language), "pub_skip")]]
    elif step == "pub_review":
        text += "\n\n" + t("rental_pub_review", language)
        text += "\n" + filter_label(draft["property_type"], language)
        text += " · " + filter_label(draft["rental_term"], language)
        text += "\n" + rental_price_line(draft.get("price_text"), language)
        if draft.get("description"):
            text += "\n\n" + draft["description"]
        if form.get("publication_notice"):
            text += "\n\n" + t("rental_pub_rejected", language)
        rows = [[place_button(form, t("rental_publish", language), "pub_save")]]
    rows.append([place_button(form, t("cancel", language), "pub_cancel")])
    return text, rows


def apply_publication_text(form, value):
    step = form["step"]
    field, _ = RENTAL_TEXT_FIELDS[step.removeprefix("pub_")]
    next_step = PUBLICATION_TEXT_NEXT[step]
    return {**form, "draft": {**form["draft"], field: value}, "step": next_step}


def change_publication(form, action):
    step = form["step"]
    if step == "pub_pending" and action == "pub_save":
        return {**form, "step": "pub_uncertain"}
    origin = form.get("publication_origin")
    if step in ("pub_done", "pub_uncertain", "pub_pending"):
        if action != "pub_return":
            return None
        if origin:
            return {
                **form, "draft": {}, "step": "mine", "publication_origin": None,
                "rental_mine_back": "rental_host", "country": None, "city": None, "query": None, "pages": [None],
            }
        return {**form, "draft": {}, "step": "selected"}
    if action == "pub_cancel":
        if origin:
            return {
                **form, "draft": {}, "step": origin, "publication_origin": None,
                "country": None, "city": None, "query": None, "pages": [None],
            }
        return {**form, "draft": {}, "step": "selected"}
    if action == "pub_skip":
        if step == "pub_contact":
            return {**form, "step": "pub_review"}
        if step in PUBLICATION_TEXT_NEXT:
            return apply_publication_text(form, None)
    if step == "pub_type" and action.startswith("pub_type-"):
        value = action.removeprefix("pub_type-")
        if value in PROPERTY_TYPES:
            return {**form, "draft": {"property_type": value}, "step": "pub_term"}
    if step == "pub_term" and action.startswith("pub_term-"):
        value = action.removeprefix("pub_term-")
        if value in RENTAL_TERMS:
            return {
                **form,
                "draft": {**form["draft"], "rental_term": value},
                "step": "pub_description",
            }
    return None


async def publish_listing(*, bot, event_update, form):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    draft = {field: value for field, value in form["draft"].items() if field != "public_contact"}
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.publish_rental(
            country_id=UUID(form["country"]["id"]), city_id=UUID(form["city"]["id"]),
            **draft,
        )


async def confirm_publication(callback, state, form, *, snapshot, bot, event_update):
    pending = {**form, "step": "pub_pending"}
    await state.update_data(**{FORM: pending})
    snapshot = {**snapshot, FORM: pending}
    try:
        result = await publish_listing(bot=bot, event_update=event_update, form=pending)
    except TelegramAuthenticationError:
        updated = {**form, "publication_notice": True}
    except ConstructionApiClientError as error:
        if error.status_code in (401, 403, 422, 429):
            updated = {**form, "publication_notice": True}
        else:
            updated = {**form, "step": "pub_uncertain", "draft": {}}
    else:
        updated = {**form, "step": "pub_done", "draft": {}, "published_id": str(result.id)}
    await render(callback, state, updated, snapshot=snapshot, bot=bot, event_update=event_update)


async def render_my_rental_listings(form, *, bot, event_update):
    language = form["language"]
    title = t("rental_mine", language)
    notice = form.pop("owned_notice", None)
    if notice:
        title += "\n\n" + t(notice, language)
    form["owned_items"] = []
    try:
        context = make_platform_bot_api_context(bot=bot, update=event_update)
        async with PlatformBotApiClient(application=bot_application(), context=context) as client:
            page = await client.my_rental_listings(language=language, cursor=form["pages"][-1])
    except (ConstructionApiClientError, TelegramAuthenticationError):
        return title + "\n\n" + t("rental_load_failed", language), [
            [place_button(form, t("search_geo_retry", language), "retry")],
        ]

    form["next"] = page.meta.next_cursor
    form["owned_items"] = [item.model_dump(mode="json") for item in page.data]
    navigation = []
    if len(form["pages"]) > 1:
        navigation.append(place_button(form, "←", "previous"))
    if form["next"] is not None:
        navigation.append(place_button(form, "→", "next"))
    if not page.data:
        title += "\n\n" + t("rental_mine_empty", language)
    return title, [navigation] if navigation else []


OWNED_LISTING_FIELDS = (
    "country_id", "city_id", "property_type", "rental_term", "description", "price_text",
)


def format_owned_listing(item, language):
    text = f"{item['country_name'][:150]} · {item['city_name'][:150]}"
    text += "\n" + filter_label(item["property_type"], language) + " · " + filter_label(item["rental_term"], language)
    text += "\n" + rental_price_line(item.get("price_text"), language)
    if item["description"]:
        text += "\n\n" + item["description"][:1000]
    return text


def owned_listing_screen(form):
    language = form["language"]
    step = form["step"]
    item = form.get("owned_draft") or form["owned_item"]
    text = format_owned_listing(item, language)
    if step == "owned_card":
        actions = [("rental_edit_mine", "owned-edit"), ("rental_delete_mine", "owned-delete")]
    elif step == "owned_delete":
        text += "\n\n" + t("rental_delete_confirm", language)
        actions = [("rental_delete_mine", "owned-withdraw")]
    elif step == "owned_edit":
        actions = [
            ("rental_edit_place", "owned-place"), ("rental_filter_type", "owned-type"),
            ("rental_filter_term", "owned-term"), ("rental_edit_description", "owned-description"),
            ("rental_price_label", "owned-price"),
        ]
        if item != form["owned_item"]:
            actions.append(("rental_save_mine", "owned-save"))
    elif step in ("owned_type", "owned_term"):
        is_type = step == "owned_type"
        choices = PROPERTY_TYPES if is_type else RENTAL_TERMS
        label = "rental_filter_type" if is_type else "rental_filter_term"
        return t(label, language), [
            [place_button(form, filter_label(code, language), f"owned-value-{code}")]
            for code in choices
        ]
    else:
        text = t("rental_pub_" + step.removeprefix("owned_"), language)
        actions = [("rental_clear_field", "owned-clear")]
    return text, [[place_button(form, t(label, language), action)] for label, action in actions]


def edit_owned_draft(form, **values):
    return {**form, "step": "owned_edit", "owned_draft": {**form["owned_draft"], **values}}


def change_owned_screen(form, action):
    step = form["step"]
    if step == "mine" and action.startswith("owned-open-"):
        index = action.removeprefix("owned-open-")
        items = form.get("owned_items", [])
        if index in {str(position) for position in range(len(items))}:
            return {**form, "step": "owned_card", "owned_item": items[int(index)], "owned_draft": None}
    if step == "owned_card":
        if action == "owned-edit":
            return {**form, "step": "owned_edit", "owned_draft": dict(form["owned_item"])}
        if action == "owned-delete":
            return {**form, "step": "owned_delete"}
        if action == "back":
            return {**form, "step": "mine", "owned_item": None, "owned_draft": None}
    if step == "owned_edit":
        if action == "back":
            return {**form, "step": "owned_card", "owned_draft": None}
        if action == "owned-place":
            return {
                **form, "step": "country", "owned_location": True, "country": None,
                "city": None, "query": None, "pages": [None],
            }
        fields = {
            "owned-type": "owned_type", "owned-term": "owned_term",
            "owned-description": "owned_description", "owned-price": "owned_price",
        }
        if action in fields:
            return {**form, "step": fields[action]}
    if step == "owned_delete" and action == "back":
        return {**form, "step": "owned_card"}
    if step == "owned_contact" and action in ("back", "owned-clear"):
        return {**form, "step": "owned_edit"}
    if step in ("owned_type", "owned_term", *OWNED_TEXT_STEPS):
        if action == "back":
            return {**form, "step": "owned_edit"}
        if action.startswith("owned-value-"):
            value = action.removeprefix("owned-value-")
            if step == "owned_type" and value in PROPERTY_TYPES:
                return edit_owned_draft(form, property_type=value)
            if step == "owned_term" and value in RENTAL_TERMS:
                return edit_owned_draft(form, rental_term=value)
        if action == "owned-clear" and step in OWNED_TEXT_STEPS:
            field, _ = RENTAL_TEXT_FIELDS[step.removeprefix("owned_")]
            return edit_owned_draft(form, **{field: None})
    return None


def select_rental_city(form, choice):
    if marketplace_jobs.has_jobs(form):
        return marketplace_jobs.choose_city(form, choice)
    if form.get("owned_location"):
        updated = edit_owned_draft(
            form, country_id=form["country"]["id"], country_name=form["country"]["name"],
            city_id=choice["id"], city_name=choice["name"],
        )
        return {**updated, "owned_location": False, "country": None, "city": None, "query": None, "pages": [None]}
    if form.get("publication_origin"):
        return {**form, "step": "pub_type", "city": choice, "query": None, "pages": [None], "draft": {}}
    return {**form, "step": "selected", "city": choice, "query": None, "pages": [None]}


async def change_owned_from_bot(*, bot, event_update, form):
    source = form["owned_item"]
    draft = form["owned_draft"] if form["step"] == "owned_edit" else None
    fields = None if draft is None else {field: draft[field] for field in OWNED_LISTING_FIELDS if field in draft}
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.change_my_rental_listing(
            listing_id=UUID(source["id"]), expected_row_version=source["row_version"], fields=fields,
        )


async def rental_snapshot_matches(state, snapshot):
    latest = await state.get_data()
    return all(latest.get(key) == snapshot.get(key) for key in (FORM, "last_menu_message_id"))


async def send_owned_listing_page(source, state, form, *, snapshot, bot, event_update):
    language = form["language"]
    chat_id = source.chat.id
    progress = None
    with suppress(TelegramAPIError):
        loading = "jobs_owned_loading" if marketplace_jobs.has_jobs(form) else "rental_mine_loading"
        progress = await bot.send_message(chat_id, t(loading, language))
    try:
        if marketplace_jobs.has_jobs(form):
            title, rows = await marketplace_jobs.load_owned_job_page(
                form, button=place_button, app=bot_application, bot=bot, event_update=event_update,
            )
        else:
            title, rows = await render_my_rental_listings(form, bot=bot, event_update=event_update)
    finally:
        await cleanup_rental_messages(bot, chat_id, [progress.message_id] if progress else [])
    if not await rental_snapshot_matches(state, snapshot):
        return

    cards = []
    navigation = None
    published = False
    try:
        for index, item in enumerate(form.get("owned_items", [])):
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [place_button(form, t("rental_open_listing", language), f"owned-open-{index}")],
            ])
            if marketplace_jobs.has_jobs(form):
                card = marketplace_jobs.format_owned_job(item, language)
            else:
                card = format_owned_listing(item, language) + "\n\n" + t("rental_status_" + item["status"], language)
            sent = await bot.send_message(chat_id, card, reply_markup=keyboard)
            cards.append(sent.message_id)
        rows.extend([
            [place_button(form, t("back", language), "back")],
            [InlineKeyboardButton(text=t("main_menu", language), callback_data="GLOBAL_MAIN_MENU")],
        ])
        sent = await bot.send_message(chat_id, title, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        navigation = sent.message_id
        if not await rental_snapshot_matches(state, snapshot):
            return
        await state.update_data(
            **{
                FORM: {**form, "menu": navigation, "owned_card_message_ids": cards},
                "last_menu_message_id": navigation,
            },
        )
        published = True
    except TelegramAPIError:
        return
    finally:
        if not published:
            await cleanup_rental_messages(bot, chat_id, [*cards, navigation])

    previous = snapshot.get(FORM) or {}
    await cleanup_rental_messages(
        bot, chat_id, [*listing_card_message_ids(previous), snapshot.get("last_menu_message_id")],
    )


def format_booking(item, language):
    return f"{item.check_in:%d.%m.%Y} — {item.check_out:%d.%m.%Y}\n" + t(
        "rental_booking_" + item.status, language,
    )


def booking_list_label(item, language):
    label = " ".join((item.listing_city_name or "").split())
    if not label:
        property_type = item.listing_property_type
        label = filter_label(property_type, language) if property_type else t("rental_title", language)
    if len(label) > 28:
        label = label[:27].rstrip() + "…"
    details = format_booking(item, language).replace("\n", " · ")
    return f"{label} · {details}"


async def render_booking_screen(form, *, bot, event_update):
    language = form["language"]
    step = form["step"]
    form["booking_ids"] = []
    form["booking_older"] = None
    form["booking_can_decide"] = False
    title = t("rental_bookings_incoming" if form["booking_role"] == "owner" else "rental_bookings", language)
    try:
        context = make_platform_bot_api_context(bot=bot, update=event_update)
        async with PlatformBotApiClient(application=bot_application(), context=context) as client:
            if step == "booking_list":
                page = await client.rental_bookings(
                    role=form["booking_role"], cursor=form["pages"][-1], language=language,
                )
                form["booking_ids"] = [str(item.id) for item in page.data]
                form["next"] = page.meta.get("next_cursor")
                rows = [
                    [place_button(form, booking_list_label(item, language), f"booking-open-{index}")]
                    for index, item in enumerate(page.data)
                ]
                if not page.data:
                    title += "\n\n" + t("rental_bookings_empty", language)
                navigation = []
                if len(form["pages"]) > 1:
                    navigation.append(place_button(form, "←", "previous"))
                if form["next"] is not None:
                    navigation.append(place_button(form, "→", "next"))
                if navigation:
                    rows.append(navigation)
                return title, rows, []
            booking = await client.rental_booking(booking_id=UUID(form["booking_id"]))
            title = format_booking(booking, language)
            form["booking_version"] = booking.row_version
            form["booking_can_decide"] = booking.viewer_role == "owner" and booking.status == "pending"
            if step == "booking_card":
                try:
                    listing = await client.rental_listing_detail(listing_id=booking.listing_id)
                except ConstructionApiClientError:
                    listing = None
                if listing is not None:
                    title += "\n\n" + filter_label(listing.property_type, language)
                    if listing.description:
                        title += "\n" + listing.description[:300]
                notice = form.pop("booking_notice", None)
                if notice:
                    title += "\n\n" + t(notice, language)
                rows = [[place_button(form, t("rental_booking_chat", language), "booking-chat")]]
                if form["booking_can_decide"]:
                    rows.append([
                        place_button(form, t("rental_booking_approve", language), "booking-approve"),
                        place_button(form, t("rental_booking_reject", language), "booking-reject"),
                    ])
                return title, rows, []
            page = await client.rental_booking_messages(
                booking_id=booking.id, before_id=form.get("booking_before"),
            )
    except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
        return title + "\n\n" + t("rental_load_failed", language), [
            [place_button(form, t("rental_booking_refresh", language), "retry")],
        ], []

    form["booking_older"] = page.meta.get("next_before_id")
    entries = []
    for message in page.data:
        label = "contact_chat_you_label" if message.sender_role == booking.viewer_role else (
            "rental_booking_reply_" + message.sender_role
        )
        entries.append(f"{t(label, language)}\n{message.body}")
    rows = [[place_button(form, t("rental_booking_refresh", language), "booking-refresh")]]
    if form["booking_older"] is not None:
        rows.insert(0, [place_button(form, t("rental_booking_older", language), "booking-older")])
    if form["booking_can_decide"]:
        rows.append([place_button(form, t("rental_booking_approve", language), "booking-approve")])
    for notice_key in ("booking_notice", "booking_chat_notice"):
        notice = form.pop(notice_key, None)
        if notice:
            title += "\n\n" + t(notice, language)
    if not entries:
        title += "\n\n" + t("rental_booking_chat_empty", language)
    title += "\n\n" + t("rental_booking_type_message", language)
    return title, rows, split_telegram_text("\n\n".join(entries), limit=3300)


def booking_request_screen(form):
    language, step = form["language"], form["step"]
    title = t("rental_booking_start", language)
    keys = {
        "request_booking_in": "rental_booking_enter_in",
        "request_booking_out": "rental_booking_enter_out",
        "request_booking_review": "rental_booking_review",
    }
    if form.get("booking_check_in"):
        title += "\n\n" + date.fromisoformat(form["booking_check_in"]).strftime("%d.%m.%Y")
    if form.get("booking_check_out"):
        title += " — " + date.fromisoformat(form["booking_check_out"]).strftime("%d.%m.%Y")
    notice = form.pop("booking_notice", None)
    if notice:
        title += "\n\n" + t(notice, language)
    rows = []
    if step == "request_booking_review":
        rows.append([place_button(form, t("rental_booking_submit", language), "booking-submit")])
    return title + "\n\n" + t(keys[step], language), rows


def change_booking_request(form, action):
    step = form["step"]
    if step == "detail" and action == "booking-start" and form.get("booking_target") == form.get("listing_id"):
        if form.get("booking_target") is None:
            return None
        return {
            **form, "step": "request_booking_in", "booking_request_id": str(uuid4()),
            "booking_check_in": None, "booking_check_out": None,
        }
    if action == "back" and step.startswith("request_booking_"):
        if step == "request_booking_review":
            return {**form, "step": "request_booking_out", "booking_check_out": None}
        if step == "request_booking_out":
            return {**form, "step": "request_booking_in", "booking_check_in": None, "booking_check_out": None}
        return {**form, "step": "detail", "booking_request_id": None}
    return None


async def booking_mutation(*, bot, event_update, form, action):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        if action == "booking-submit":
            return await client.request_rental_booking(
                booking_id=UUID(form["booking_request_id"]), listing_id=UUID(form["booking_target"]),
                check_in=form["booking_check_in"], check_out=form["booking_check_out"],
            )
        return await client.decide_rental_booking(
            booking_id=UUID(form["booking_id"]), expected_row_version=form["booking_version"],
            decision="confirmed" if action == "booking-approve" else "declined",
        )


def change_booking_screen(form, action):
    step = form["step"]
    booking_entries = {
        ("home", "booking-list"), ("home", "booking-incoming"),
        ("rental_seek", "booking-list"), ("rental_host", "booking-incoming"),
    }
    if (step, action) in booking_entries and not (form.get("publication_origin") or form.get("owned_location")):
        role = "owner" if action == "booking-incoming" else "guest"
        return {**form, "step": "booking_list", "booking_role": role, "booking_back": step, "pages": [None]}
    if step == "booking_list":
        if action == "back":
            return {**form, "step": form.get("booking_back", "home"), "pages": [None]}
        if action.startswith("booking-open-"):
            items = form.get("booking_ids", [])
            index = action.removeprefix("booking-open-")
            if index in {str(position) for position in range(len(items))}:
                return {**form, "step": "booking_card", "booking_id": items[int(index)]}
    if step == "booking_card":
        if action == "back":
            return {**form, "step": "booking_list", "booking_id": None}
        if action == "booking-chat":
            return {**form, "step": "booking_chat", "booking_before": None, "booking_older": None}
    if step == "booking_chat":
        if action == "back":
            return {**form, "step": "booking_card", "booking_before": None, "booking_older": None}
        if action == "booking-refresh":
            return {**form, "booking_before": None}
        if action == "booking-older" and form.get("booking_older"):
            return {**form, "booking_before": form["booking_older"]}
    return None


async def clear_booking_chat_messages(bot, chat_id, message_ids):
    if bot is not None and message_ids:
        try:
            await delete_telegram_messages(bot=bot, chat_id=chat_id, message_ids=message_ids)
        except TelegramAPIError:
            pass


async def replace_marketplace_screen(
    event, state, form, *, snapshot, bot, text, markup, transcript, result_cards=(), delete_input=True,
):
    source = event if isinstance(event, Message) else event.message
    sent_ids = []
    applied = False
    try:
        for chunk in transcript:
            sent = await bot.send_message(source.chat.id, chunk, parse_mode=None)
            sent_ids.append(sent.message_id)
        for card_text, card_markup in result_cards:
            sent = await bot.send_message(source.chat.id, card_text, reply_markup=card_markup, parse_mode=None)
            sent_ids.append(sent.message_id)
        sent = await bot.send_message(source.chat.id, text, reply_markup=markup)
        sent_ids.append(sent.message_id)
        live = await state.get_data()
        if any(live.get(key) != snapshot.get(key) for key in (FORM, "last_menu_message_id")):
            return
        await state.update_data(**{
            FORM: {
                **form, "menu": sent.message_id,
                "booking_chat_message_ids": sent_ids[:len(transcript)],
                "result_card_message_ids": sent_ids[len(transcript):-1],
            },
            "last_menu_message_id": sent.message_id,
        })
        applied = True
    except TelegramAPIError:
        return
    finally:
        if not applied:
            await clear_booking_chat_messages(bot, source.chat.id, sent_ids)
    previous = snapshot.get(FORM) or {}
    obsolete = [
        *previous.get("booking_chat_message_ids", []),
        *listing_card_message_ids(previous),
        snapshot.get("last_menu_message_id"),
    ]
    if delete_input and isinstance(event, Message):
        obsolete.append(event.message_id)
    await clear_booking_chat_messages(bot, source.chat.id, obsolete)


async def send_booking_message(*, bot, event_update, form, message, body):
    booking_id = UUID(form["booking_id"])
    message_id = uuid5(NAMESPACE_URL, f"sghr:rental:{booking_id}:{message.chat.id}:{message.message_id}")
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.send_rental_booking_message(
            booking_id=booking_id, message_id=message_id, body=body,
        )


async def render(event, state, form, *, snapshot, bot, event_update, input_error=None):
    language = form["language"]
    jobs = marketplace_jobs.has_jobs(form)
    text = t("menu_jobs" if jobs else "rental_title", language)
    send_uncertain = "rental_booking_send_uncertain" in (
        form.get("booking_chat_notice"), form.get("app_notice"),
    )
    rows = []
    transcript = []
    form = {**form, "token": uuid4().hex[:16], "options": [], "geo_keys": [], "next": None}
    source = event if isinstance(event, Message) else event.message
    result_cards = []
    form["owned_card_message_ids"] = []
    form.pop("job_result_card_message_ids", None)
    form["result_card_message_ids"] = []
    if form["step"] in ("mine", "job_mine"):
        await send_owned_listing_page(
            source, state, form, snapshot=snapshot, bot=bot, event_update=event_update,
        )
        return
    country = form.get("country")

    if jobs and form["step"] == "home":
        rows = [
            [place_button(form, t("jobs_seek_work", language), "job-seek")],
            [place_button(form, t("jobs_hire_people", language), "job-hire")],
            [InlineKeyboardButton(text=t("main_menu", language), callback_data="GLOBAL_MAIN_MENU")],
        ]
    elif jobs and form["step"].startswith("job_app_"):
        section, rows, transcript = await marketplace_job_application_ui.render_applications(
            form, button=place_button, app=bot_application, bot=bot, event_update=event_update,
        )
        text += "\n\n" + section
    elif jobs and form["step"].startswith("job_"):
        section, rows = await marketplace_jobs.render_job_screen(
            form, button=place_button, app=bot_application, bot=bot, event_update=event_update,
        )
        text += "\n\n" + section
        if form["step"] == "job_results":
            place = marketplace_jobs.job_location_label(form)
            for index, item in enumerate(form["job_results"]):
                card = marketplace_jobs.format_public_job_card(
                    item, place=place, language=language, preview=True,
                )
                button = place_button(form, t("jobs_open_vacancy", language), f"job-open-{index}")
                result_cards.append((card, InlineKeyboardMarkup(inline_keyboard=[[button]])))
    elif form["step"] == "home":
        rows = [
            [place_button(form, t("rental_seek_home", language), "seek")],
            [place_button(form, t("rental_host_home", language), "host")],
            [InlineKeyboardButton(text=t("main_menu", language), callback_data="GLOBAL_MAIN_MENU")],
        ]
    elif form["step"] == "rental_seek":
        text += "\n\n" + t("rental_seek_home", language)
        rows = [
            [place_button(form, t("rental_search_home", language), "find")],
            [place_button(form, t("rental_bookings", language), "booking-list")],
        ]
    elif form["step"] == "rental_host":
        text += "\n\n" + t("rental_host_home", language)
        rows = [
            [place_button(form, t("rental_bookings_incoming", language), "booking-incoming")],
            [place_button(form, t("rental_publish", language), "host-publish")],
            [place_button(form, t("rental_mine", language), "mine")],
        ]
    elif form["step"].startswith("request_booking_"):
        section, rows = booking_request_screen(form)
        text += "\n\n" + section
    elif form["step"].startswith("booking_"):
        section, rows, transcript = await render_booking_screen(form, bot=bot, event_update=event_update)
        text += "\n\n" + section
    elif form["step"].startswith("pub_"):
        section, rows = publication_rows(form)
        text += "\n\n" + section
    elif form["step"].startswith("owned_"):
        section, rows = owned_listing_screen(form)
        text += "\n\n" + section
    elif form["step"] in ("selected", "types", "terms", "results", "detail"):
        section, rows, result_cards = await render_rental_search(form, bot=bot, event_update=event_update)
        text += "\n\n" + section
    else:
        if not jobs and form.get("publication_origin"):
            text += "\n\n" + t("rental_publish", language)
        if country is not None:
            text += f"\n\n{country['name']}"
        text += "\n\n" + t("rental_choose_" + form["step"], language)
        try:
            page = await load_places(
                bot=bot, event_update=event_update,
                country_id=None if country is None else UUID(country["id"]),
                q=form["query"], cursor=form["pages"][-1], language=language,
            )
        except (ConstructionApiClientError, TelegramAuthenticationError):
            text += "\n\n" + t("rental_load_failed", language)
            rows.append([place_button(form, t("search_geo_retry", language), "retry")])
        else:
            form["options"] = [item.model_dump(mode="json") for item in page.data]
            form["next"] = page.meta.next_cursor
            if not form["options"]:
                candidates = ()
                failed = False
                if (
                    form["step"] == "city" and country is not None
                    and form["pages"] == [None] and len(form["query"] or "") >= 2
                ):
                    try:
                        candidates = await external_rental_city(
                            bot=bot, event_update=event_update, form=form,
                        )
                    except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                        failed = True
                        text += "\n\n" + t("rental_load_failed", language)
                        rows.append([place_button(form, t("search_geo_retry", language), "retry")])
                if candidates:
                    form["geo_keys"] = [item.key for item in candidates]
                    rows.extend(
                        [place_button(form, item.label, f"geo-{index}")]
                        for index, item in enumerate(candidates)
                    )
                    text += "\n\n© OpenStreetMap · ODbL"
                elif not failed:
                    text += "\n\n" + t("rental_place_empty", language)
            rows.extend(
                [place_button(form, item["name"], f"pick-{index}")]
                for index, item in enumerate(form["options"])
            )
            navigation = []
            if len(form["pages"]) > 1:
                navigation.append(place_button(form, "←", "previous"))
            if form["next"] is not None:
                navigation.append(place_button(form, "→", "next"))
            if navigation:
                rows.append(navigation)

    if form["step"] != "home":
        if not form["step"].startswith("pub_"):
            back_label = {
                "job_results": "jobs_change_search",
                "job_done": "jobs_my_vacancies_btn",
                marketplace_job_application_ui.APPLY_REVIEW: "jobs_edit_application_text",
            }.get(form["step"], "back")
            rows.append([place_button(form, t(back_label, language), "back")])
        rows.append([InlineKeyboardButton(text=t("main_menu", language), callback_data="GLOBAL_MAIN_MENU")])

    if input_error and not text.endswith(input_error):
        text += "\n\n" + input_error
    if jobs and len(text) > 4000:
        *overflow, text = split_telegram_text(text)
        transcript = [*transcript, *overflow]

    if not await rental_snapshot_matches(state, snapshot):
        return
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    previous_step = (snapshot.get(FORM) or {}).get("step", "")
    fresh_draft_prompt = isinstance(event, Message) and (
        form["step"] == "pub_price" or previous_step in ("pub_price", "owned_price", marketplace_job_application_ui.APPLY_TEXT)
    )
    fresh_text_prompt = isinstance(event, Message) and (
        previous_step in (
            "pub_description", "owned_description",
            "request_booking_in", "request_booking_out", "booking_chat", marketplace_job_application_ui.CHAT,
        )
        or previous_step in marketplace_jobs.PUBLICATION_STEPS
        or previous_step.startswith("job_owned_")
    )
    notice_opened = (getattr(event, "data", None) or "").startswith(CHAT_NOTICE_PREFIX)
    if result_cards or transcript or fresh_text_prompt or fresh_draft_prompt or input_error or notice_opened:
        await replace_marketplace_screen(
            event, state, form, snapshot=snapshot, bot=bot, text=text, markup=markup,
            transcript=transcript, result_cards=result_cards,
            delete_input=input_error is None and not send_uncertain,
        )
        return
    menu_id = snapshot.get("last_menu_message_id")
    if isinstance(event, Message) or source.message_id != menu_id:
        menu = await edit_or_replace_tracked_menu_message(
            message=source, menu_message_id=menu_id,
            delete_source_message=isinstance(event, Message), text=text, reply_markup=markup,
        )
    else:
        sent = await edit_or_replace_menu_message(callback=event, text=text, reply_markup=markup)
        menu = sent.message_id
    await state.update_data(**{
        FORM: {**form, "menu": menu, "booking_chat_message_ids": []},
        "last_menu_message_id": menu,
    })
    previous_chat = (snapshot.get(FORM) or {}).get("booking_chat_message_ids")
    chat_id = (event if isinstance(event, Message) else event.message).chat.id
    await clear_booking_chat_messages(bot, chat_id, previous_chat)
    previous = snapshot.get(FORM) or {}
    await cleanup_rental_messages(bot, source.chat.id, listing_card_message_ids(previous))


def change_selection(form, action):
    if form["step"] == "country" and form.get("job_edit_location") and action == "back":
        return {**form, "step": "job_owned_edit", "job_edit_location": False}
    if marketplace_jobs.has_jobs(form) and form["step"] == "country" and action == "back":
        return {**form, "step": "job_mode", "country": None, "city": None, "query": None, "pages": [None]}
    if marketplace_jobs.has_jobs(form) and marketplace_job_application_ui.routes_screen(form, action):
        return marketplace_job_application_ui.change_screen(form, action)
    if marketplace_jobs.has_jobs(form) and (
        form["step"] == "home" or form["step"].startswith("job_")
    ):
        return marketplace_jobs.change_job_screen(form, action)
    if form["step"].startswith("request_booking_") or (form["step"] == "detail" and action == "booking-start"):
        return change_booking_request(form, action)
    if form["step"].startswith("booking_") or action in ("booking-list", "booking-incoming"):
        updated = change_booking_screen(form, action)
        if updated is not None:
            return updated
    if form["step"].startswith("owned_") or (form["step"] == "mine" and action.startswith("owned-open-")):
        return change_owned_screen(form, action)
    if form["step"] == "country" and action == "back" and form.get("owned_location"):
        return {**form, "step": "owned_edit", "owned_location": False, "country": None,
                "city": None, "query": None, "pages": [None]}
    step = form["step"]
    if step == "rental_seek":
        if action == "find":
            return {
                **form, "step": "country", "rental_country_back": "rental_seek",
                "country": None, "city": None, "query": None, "pages": [None],
            }
        if action == "back":
            return {**form, "step": "home", "rental_country_back": "home"}
    if step == "rental_host" and action == "host-publish":
        return {
            **form, "step": "country", "publication_origin": step,
            "country": None, "city": None, "query": None, "pages": [None],
        }
    if step == "rental_host" and action == "mine":
        return {
            **form, "step": "mine", "rental_mine_back": "rental_host",
            "country": None, "city": None, "query": None, "pages": [None],
        }
    if step == "home":
        next_step = {"mine": "mine", "find": "country", "seek": "rental_seek", "host": "rental_host"}.get(action)
        if next_step is None:
            return None
        return {**form, "step": next_step, "query": None, "pages": [None]}
    if step in ("country", "mine", "rental_host") and action == "back":
        destination = "home"
        if step == "country":
            destination = form.get("publication_origin") or form.get("rental_country_back", "home")
        elif step == "mine":
            destination = form.get("rental_mine_back", "home")
        return {
            **form, "step": destination, "publication_origin": None,
            "country": None, "city": None, "query": None, "pages": [None],
        }
    if form["step"].startswith("pub_"):
        return change_publication(form, action)
    if action == "next" and form["next"] is not None:
        return {**form, "pages": [*form["pages"], form["next"]]}
    if action == "previous" and len(form["pages"]) > 1:
        return {**form, "pages": form["pages"][:-1]}
    if action == "retry":
        return form
    if action == "back" and form["step"] == "city":
        return {**form, "step": "country", "country": None, "city": None, "query": None, "pages": [None]}
    if action == "back" and form["step"] == "selected":
        return {**form, "step": "city", "city": None, "query": None, "pages": [None]}
    if action.startswith("pick-") and action[5:] in {str(i) for i in range(len(form["options"]))}:
        choice = form["options"][int(action[5:])]
        if form["step"] == "country":
            return {**form, "step": "city", "country": choice, "query": None, "pages": [None]}
        if form["step"] == "city":
            return select_rental_city(form, choice)
    return change_filters(form, action)


def is_rental_callback_source(form, message_id, action):
    if action.startswith("owned-open-"):
        return form["step"] in ("mine", "job_mine") and any(
            card_id == message_id and action == f"owned-open-{index}"
            for index, card_id in enumerate(form.get("owned_card_message_ids", []))
        )
    cards = result_card_ids(form)
    prefix = {"job_results": "job-open-", "results": "listing-"}.get(form["step"])
    if cards is not None and prefix and action.startswith(prefix):
        return any(
            card_id == message_id and action == f"{prefix}{index}"
            for index, card_id in enumerate(cards)
        )
    return message_id == form["menu"]


async def open_notified_chat(callback, *, bot, event_update, language):
    kind, thread_id = parse_chat_notice(callback.data)
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        if kind == "j":
            item = await client.job_application(application_id=thread_id)
            screen = {
                "marketplace_section": "jobs", "step": marketplace_job_application_ui.CHAT,
                "application_id": str(thread_id), "app_role": item.viewer_role,
            }
        else:
            item = await client.rental_booking(booking_id=thread_id)
            screen = {
                "marketplace_section": "rental", "step": "booking_chat",
                "booking_id": str(thread_id), "booking_role": item.viewer_role,
            }
    if item.id != thread_id:
        raise ValueError("Unexpected chat.")
    return {**screen, "sender": callback.from_user.id, "language": language, "pages": [None]}


@router.callback_query(F.data.in_((OPEN, marketplace_jobs.ENTRY)) | F.data.startswith(PREFIX))
async def rental_location_callback(callback: CallbackQuery, state, bot, event_update):
    language = normalize_language(callback.from_user.language_code)
    reopen = "jobs_reopen" if callback.data == marketplace_jobs.ENTRY else "rental_reopen"
    if not is_private(callback.message, callback.from_user):
        await callback.answer(t(reopen, language), show_alert=True)
        return
    reopen = "marketplace_screen_expired"
    async with main_menu_transition_lock(state):
        data = await state.get_data()
        menu = callback.message.message_id
        form = None
        if await state.get_state() is None:
            if callback.data.startswith(CHAT_NOTICE_PREFIX):
                language = await get_rental_language(callback.from_user.id, language)
                reopen = "rental_load_failed"
                try:
                    form = await open_notified_chat(callback, bot=bot, event_update=event_update, language=language)
                except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                    pass
            elif callback.data in (OPEN, marketplace_jobs.ENTRY):
                if menu == data.get("last_menu_message_id") and is_rental_entry(callback.message, callback.data):
                    language = await get_rental_language(callback.from_user.id, language)
                    form = {
                        "language": language, "sender": callback.from_user.id,
                        "step": "home", "country": None, "city": None, "query": None, "pages": [None],
                        "marketplace_section": "jobs" if callback.data == marketplace_jobs.ENTRY else "rental",
                    }
            else:
                existing = current_form(data, callback.from_user.id)
                parts = callback.data.split(":")
                if (
                    existing and len(parts) == 3 and parts[1] == existing["token"]
                    and is_rental_callback_source(existing, menu, parts[2])
                ):
                    application_ui = marketplace_job_application_ui
                    applying = existing["step"] == application_ui.APPLY_REVIEW and parts[2] == "job-apply-confirm"
                    decision = application_ui.decision_action(existing, parts[2])
                    if applying or decision is not None:
                        await callback.answer()
                        pending = {**existing, "step": application_ui.PENDING}
                        await state.update_data(**{FORM: pending})
                        context = {"app": bot_application, "bot": bot, "event_update": event_update}
                        if applying:
                            updated = await application_ui.submit_application(pending, **context)
                        else:
                            updated = await application_ui.decide_application(
                                pending, **context, decision=decision, return_step=existing["step"],
                            )
                        await render(
                            callback, state, updated, snapshot={**data, FORM: pending},
                            bot=bot, event_update=event_update,
                        )
                        return
                    job_edit = existing["step"] == "job_owned_review" and parts[2] == "job-edit-confirm"
                    job_withdraw = (
                        existing["step"] == "job_owned_withdraw" and parts[2] == "job-withdraw-confirm"
                    )
                    if job_edit or job_withdraw:
                        await callback.answer()
                        pending = {**existing, "step": "job_owned_pending"}
                        await state.update_data(**{FORM: pending})
                        updated = await marketplace_jobs.change_owned_job(
                            pending, app=bot_application, bot=bot, event_update=event_update, withdraw=job_withdraw,
                        )
                        await render(
                            callback, state, updated, snapshot={**data, FORM: pending},
                            bot=bot, event_update=event_update,
                        )
                        return
                    if existing["step"] == "job_review" and parts[2] == "job-save":
                        await callback.answer()
                        pending = {**existing, "step": "job_pending"}
                        await state.update_data(**{FORM: pending})
                        snapshot = {**data, FORM: pending}
                        updated = await marketplace_jobs.publish(
                            pending, app=bot_application, bot=bot, event_update=event_update,
                        )
                        await render(callback, state, updated, snapshot=snapshot, bot=bot, event_update=event_update)
                        return
                    booking_submit = existing["step"] == "request_booking_review" and parts[2] == "booking-submit"
                    booking_decision = existing.get("booking_can_decide") and (
                        (existing["step"] == "booking_card" and parts[2] in ("booking-approve", "booking-reject"))
                        or (existing["step"] == "booking_chat" and parts[2] == "booking-approve")
                    )
                    if booking_submit or booking_decision:
                        await callback.answer()
                        updated = dict(existing)
                        try:
                            booking = await booking_mutation(
                                bot=bot, event_update=event_update, form=existing, action=parts[2],
                            )
                        except ConstructionApiClientError as error:
                            updated["booking_notice"] = (
                                "rental_booking_dates_unavailable" if error.code == "booking_dates_unavailable"
                                else "rental_booking_action_unconfirmed"
                            )
                        except (TelegramAuthenticationError, ValueError):
                            updated["booking_notice"] = "rental_booking_action_unconfirmed"
                        else:
                            if existing["step"] != "booking_chat":
                                updated.update(
                                    step="booking_card", booking_id=str(booking.id), booking_role=booking.viewer_role,
                                    booking_request_id=None, booking_check_in=None, booking_check_out=None, pages=[None],
                                )
                        await render(callback, state, updated, snapshot=data, bot=bot, event_update=event_update)
                        return
                    if (
                        (existing["step"] == "owned_edit" and parts[2] == "owned-save"
                         and existing["owned_draft"] != existing["owned_item"])
                        or (existing["step"] == "owned_delete" and parts[2] == "owned-withdraw")
                    ):
                        await callback.answer()
                        try:
                            await change_owned_from_bot(bot=bot, event_update=event_update, form=existing)
                        except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                            notice = "rental_mine_refresh"
                        else:
                            notice = "rental_mine_saved" if existing["step"] == "owned_edit" else "rental_mine_deleted"
                        await render(
                            callback, state,
                            {**existing, "step": "mine", "pages": [None], "owned_item": None,
                             "owned_draft": None, "owned_notice": notice},
                            snapshot=data, bot=bot, event_update=event_update,
                        )
                        return
                    if existing["step"] == "pub_review" and parts[2] == "pub_save":
                        await callback.answer()
                        await confirm_publication(
                            callback, state, existing, snapshot=data, bot=bot, event_update=event_update,
                        )
                        return
                    if existing["step"] == "city" and parts[2].startswith("geo-"):
                        index = parts[2].removeprefix("geo-")
                        keys = existing.get("geo_keys", [])
                        if index not in {str(position) for position in range(len(keys))}:
                            await callback.answer(t(reopen, language), show_alert=True)
                            return
                        try:
                            city = await external_rental_city(
                                bot=bot, event_update=event_update, form=existing, key=keys[int(index)],
                            )
                        except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                            await callback.answer(
                                t("rental_load_failed", existing["language"]), show_alert=True,
                            )
                            return
                        form = select_rental_city(existing, city.model_dump(mode="json"))
                    else:
                        form = change_selection(existing, parts[2])
        if form is None:
            await callback.answer(t(reopen, language), show_alert=True)
            return
        await callback.answer()
        await render(callback, state, form, snapshot=data, bot=bot, event_update=event_update)


class RentalPlaceInput(BaseFilter):
    async def __call__(self, message: Message, state):
        if (
            not is_private(message, message.from_user) or not message.text
            or message.text.startswith("/") or await state.get_state() is not None
        ):
            return False
        form = current_form(await state.get_data(), message.from_user.id)
        if form is None:
            return False
        if form["step"] == marketplace_job_application_ui.CHAT:
            return bool(form.get("app_chat_ready"))
        if form["step"] == marketplace_job_application_ui.APPLY_TEXT:
            return True
        return form["step"] in (
            "country", "city", *PUBLICATION_TEXT_NEXT, *OWNED_TEXT_STEPS,
            "booking_chat", "request_booking_in", "request_booking_out",
            *marketplace_jobs.TEXT_STEPS,
        )


@router.message(RentalPlaceInput())
async def rental_location_query(message: Message, state, bot, event_update):
    async with main_menu_transition_lock(state):
        if not await RentalPlaceInput()(message, state):
            return
        data = await state.get_data()
        form = current_form(data, message.from_user.id)
        if form is None:
            return
        query = message.text.strip()
        if form["step"] == marketplace_job_application_ui.APPLY_TEXT:
            updated = marketplace_job_application_ui.accept_introduction(form, query)
            if updated is None:
                await render(
                    message, state, form, snapshot=data, bot=bot, event_update=event_update,
                    input_error=t("jobs_text_invalid", form["language"]).format(limit=4000),
                )
            else:
                await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        if form["step"] == marketplace_job_application_ui.CHAT:
            if not query or len(query) > 4000 or "\x00" in query:
                await message.answer(t("rental_booking_type_message", form["language"]))
                return
            updated = await marketplace_job_application_ui.send_message(
                form, app=bot_application, bot=bot, event_update=event_update, message=message, body=query,
            )
            await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        if form["step"] in marketplace_jobs.TEXT_STEPS:
            updated = marketplace_jobs.accept_text(form, query)
            if updated is None:
                await render(
                    message, state, form, snapshot=data, bot=bot, event_update=event_update,
                    input_error=marketplace_jobs.invalid_input_text(form),
                )
                return
            await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        if form["step"] in ("request_booking_in", "request_booking_out"):
            try:
                selected = datetime.strptime(query, "%d.%m.%Y").date()
                if form["step"] == "request_booking_out" and selected <= date.fromisoformat(form["booking_check_in"]):
                    raise ValueError("Invalid check-out date.")
            except ValueError:
                await message.answer(t("rental_booking_invalid_dates", form["language"]))
                return
            if form["step"] == "request_booking_in":
                updated = {**form, "step": "request_booking_out", "booking_check_in": selected.isoformat()}
            else:
                updated = {**form, "step": "request_booking_review", "booking_check_out": selected.isoformat()}
            await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        if form["step"] == "booking_chat":
            if not query or len(query) > 4000 or "\x00" in query:
                await message.answer(t("rental_booking_type_message", form["language"]))
                return
            updated = {**form, "booking_before": None}
            try:
                await send_booking_message(bot=bot, event_update=event_update, form=form, message=message, body=query)
            except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                updated["booking_chat_notice"] = "rental_booking_send_uncertain"
            await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        step = form["step"]
        if step in (*OWNED_TEXT_STEPS, *PUBLICATION_TEXT_NEXT):
            name = step.split("_", 1)[1]
            field, limit = RENTAL_TEXT_FIELDS[name]
            if not query or len(query) > limit or "\x00" in query:
                await message.answer(t("rental_pub_" + name, form["language"]))
                return
            updated = (
                apply_publication_text(form, query) if step in PUBLICATION_TEXT_NEXT
                else edit_owned_draft(form, **{field: query})
            )
            await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        if len(query) > 100:
            await message.answer(t("rental_query_length", form["language"]))
            return
        await render(
            message, state, {**form, "query": query or None, "pages": [None]},
            snapshot=data, bot=bot, event_update=event_update,
        )
