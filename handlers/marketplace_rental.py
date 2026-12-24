"""Telegram country and city selector for marketplace rentals."""
import logging
import re
from contextlib import suppress
from datetime import date, datetime
from functools import lru_cache
from io import BytesIO
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import BaseFilter
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiohttp import ClientError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from api.marketplace_chat_notifications import CHAT_NOTICE_PREFIX, parse_chat_notice
from api.platform_bot_context import make_platform_bot_api_context
from api.telegram_auth import TelegramAuthenticationError
from database.models import City, Country
from database.repositories.marketplace_rental_listings import rental_city_name, rental_country_allowed
from database.repositories.user import PlatformTelegramAccountUnlinkedError, TELEGRAM_MARKETPLACE_SEARCH_KEYS
from database.session import get_session
from handlers import marketplace_job_application_ui, marketplace_jobs
from handlers.marketplace_search_pagination import load_marketplace_result_page, restore_search_pages
from handlers.start import MARKETPLACE_SEARCH_HISTORY, main_menu_transition_lock, normalize_language
from services.construction.construction_api_client import ConstructionApiClientError
from services.marketplace_rental_geography import localized_country_options
from services.marketplace_rental_publication import RENTAL_PHOTO_TYPES, RENTAL_PRICE_TEXT_LIMIT
from services.marketplace_rental_search import (
    RENTAL_CHARACTERISTICS, RENTAL_PRICE_FIELDS, RentalListingFields, RentalPriceFields, rental_amount,
)
from services.platform_bot_api_client import PlatformBotApiClient
from services.platform_currency_catalog import require_platform_currency
from services.portfolio_storage import PHOTO_MAX_SIZE
from services.user import UserService
from services.user_start import UserStartService
from ui.texts import t
from utils.telegram_cleanup import split_telegram_text
from utils.telegram_cleanup import (
    delete_telegram_messages, edit_or_replace_menu_message, edit_or_replace_tracked_menu_message,
)


router = Router(name="marketplace_rental")
logger = logging.getLogger(__name__)
FORM = "marketplace_rental_location"
OPEN = "M_RENTAL"
DIRECT_ENTRIES = {"M_FIND_RENTAL": "rental", "M_FIND_JOBS": "jobs"}
ENTRY_ACTIONS = (OPEN, marketplace_jobs.ENTRY, *DIRECT_ENTRIES)
PREFIX = "RL:"
SEARCH_SCREEN_ENTRIES = {"RLJ:": "M_FIND_JOBS", "RLR:": "M_FIND_RENTAL"}
SEARCH_PREFIXES = (PREFIX, *SEARCH_SCREEN_ENTRIES)
SEARCH_RECOVERY_ENTRIES = {"RL:recover:jobs": "M_FIND_JOBS", "RL:recover:rental": "M_FIND_RENTAL"}
JOB_RESULTS_HEADER_ACTIONS = frozenset({
    "job-filter-title", "search-place", "job-candidate-country", "job-filters", "job-any",
})
RENTAL_TEXT_FIELDS = {
    "description": ("description", 1000),
    "district": ("district", 120), "room_count": ("room_count", 10), "area_m2": ("area_m2", 120),
    "price": ("price_text", RENTAL_PRICE_TEXT_LIMIT),
}
PUBLICATION_TEXT_NEXT = {
    "pub_description": "pub_price", "pub_price": "pub_review",
    **{f"pub_{field}": "pub_review" for field in RENTAL_CHARACTERISTICS},
}
OWNED_TEXT_STEPS = tuple(f"owned_{name}" for name in RENTAL_TEXT_FIELDS)


PRICE_PERIODS = {
    "day": frozenset("day daily доба добу день сутки dia diário dobę dzień tag dag día".split()),
    "month": frozenset("month monthly місяць месяц mes mês miesięcznie miesiąc monat maand".split()),
}


def rental_price_input(value):
    if value is None:
        return {"price_text": None, **dict.fromkeys(RENTAL_PRICE_FIELDS)}
    matched = re.fullmatch(
        r"([0-9]+(?:[.,][0-9]+)?)\s*([A-Za-z]{3}|€)"
        r"(?:\s*/\s*|\s+(?:(?:per|por|pro|na|za|w|на|за|в)\s+)?)(\S+)",
        value, flags=re.IGNORECASE,
    )
    if matched is None:
        raise ValueError("Enter amount, currency and billing period.")
    amount, currency, label = matched.groups()
    period = next((key for key, labels in PRICE_PERIODS.items() if label.casefold() in labels), None)
    if period is None:
        raise ValueError("Enter a daily or monthly price.")
    code = require_platform_currency("EUR" if currency == "€" else currency.upper()).code
    price = RentalPriceFields(price_amount=amount.replace(",", "."), price_currency=code, price_period=period)
    return {"price_text": value, **price.model_dump(mode="json")}


def display_rental_amount(value):
    text = format(rental_amount(value), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def rental_text_values(name, value):
    if name == "price":
        return rental_price_input(value)
    field, _ = RENTAL_TEXT_FIELDS[name]
    if field not in RENTAL_CHARACTERISTICS or value is None:
        return {field: value}
    if field == "room_count":
        if not value.isascii() or not value.isdecimal():
            raise ValueError("Enter a whole number of rooms.")
        value = int(value)
    elif field == "area_m2":
        value = value.replace(",", ".")
    fields = RentalListingFields.model_validate({field: value})
    return fields.model_dump(mode="json", include={field})


def rental_characteristic_lines(item, language):
    lines = []
    for field in RENTAL_CHARACTERISTICS:
        value = item.get(field) if isinstance(item, dict) else getattr(item, field, None)
        if value is None:
            continue
        if field == "area_m2":
            unit = "м²" if language in ("uk", "ru") else "m²"
            value = f"{display_rental_amount(value)} {unit}"
        lines.append(f"\n{t('rental_' + field, language)} · {value}")
    return "".join(lines)


def rental_price_line(item, language, *, public=False):
    def get(field):
        return item.get(field) if isinstance(item, dict) else getattr(item, field, None)

    amount, currency, period = (get(key) for key in ("price_amount", "price_currency", "price_period"))
    structured = amount is not None and bool(currency) and period in PRICE_PERIODS
    value = get("price_text")
    if public:
        try:
            if structured:
                require_platform_currency(currency)
            elif value:
                terms = rental_price_input(value.strip())
                amount, currency, period = (terms[key] for key in ("price_amount", "price_currency", "price_period"))
                structured = True
        except ValueError:
            value, structured = None, False
    if structured:
        value = f"{display_rental_amount(amount)} {currency} / {t('marketplace_price_' + period, language)}"
    value = value or t("jobs_field_unspecified", language)
    return f"{t('rental_price_label', language)}: {value}"


@lru_cache(maxsize=1)
def bot_application():
    from api.platform_bot_application import create_platform_bot_application
    return create_platform_bot_application()


async def load_places(*, bot, event_update, country_id, q, cursor, language):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.rental_locations(country_id=country_id, q=q, cursor=cursor, language=language)


async def load_city_alternatives(*, bot, event_update, form):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.rental_city_alternatives(
            country_id=UUID(form["country"]["id"]), query=form["query"], language=form["language"],
        )


def previous_city_options(form, snapshot):
    previous = snapshot.get(FORM) or {}
    if (
        form.get("direct_search") and form["step"] == previous.get("step") == "city"
        and form.get("query") and form.get("country") == previous.get("country")
    ):
        return previous.get("options", [])
    return []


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


async def publication_locale(telegram_id, locale, language):
    """Suggest the account's place or the country from the locale's region."""
    async with get_session() as session:
        user = await UserService(session).get_user_by_telegram_id(telegram_id)
        city = await session.get(City, user.city_id) if user and user.city_id else None
        country_id = user.country_id if user else None
        if country_id is None and city is not None and city.is_active:
            country_id = city.country_id

        countries = select(Country).where(Country.is_active.is_(True), rental_country_allowed(Country))
        country = await session.scalar(countries.where(Country.id == country_id)) if country_id is not None else None
        region = re.match(r"^[a-zA-Z]{2,3}(?:[-_][a-zA-Z]{4})?[-_]([a-zA-Z]{2})(?:[-_]|$)", locale or "")
        if country is None and region:
            country = await session.scalar(
                countries.where(func.upper(func.trim(Country.code)) == region[1].upper()).order_by(Country.id).limit(1)
            )
        if country is None:
            return None, None

        country_row = {
            "id": country.id, "name": country.name, "code": country.code,
            "translated_name": getattr(country, f"name_{language}", None),
        }
        label, = localized_country_options((country_row,), language=language, query=None, offset=0, limit=1)
        country_choice = {"id": str(country.id), "name": label["name"]}
        if city is None or not city.is_active or city.country_id != country.id:
            return country_choice, None
        city_name = await session.scalar(select(rental_city_name(City.__table__.c, language)).where(City.id == city.id))
        return country_choice, {"id": str(city.id), "name": city_name or city.name}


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
    photo = form.get("photo_input")
    input_ids = [photo["message_id"]] if photo else []
    header_id = form.get("result_header_message_id")
    header_ids = [header_id] if header_id is not None else []
    return [*header_ids, *form.get("owned_card_message_ids", []), *(result_card_ids(form) or []), *input_ids]


async def rental_navigation_middleware(handler, event, data):
    state = data.get("state")
    if isinstance(event, Message):
        command = (event.text or "").split(maxsplit=1)
        leaving = bool(command and command[0].split("@", 1)[0] == "/start")
    else:
        value = getattr(event, "data", None) or ""
        leaving = value not in ENTRY_ACTIONS and not value.startswith(SEARCH_PREFIXES)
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


def search_place_label(form):
    places = (form.get("country"), form.get("city"))
    return " · ".join(place["name"] for place in places if place) or t(
        "marketplace_all_places", form["language"],
    )


def listing_place_label(item, form):
    places = (getattr(item, "country_name", None), getattr(item, "city_name", None))
    return " · ".join(place for place in places if place) or (
        search_place_label(form) if form.get("city") else t("marketplace_place_unknown", form["language"])
    )


MARKETPLACE_SEARCH_FILTERS = {
    "rental": ("property_type", "rental_term", "max_monthly_eur"),
    "jobs": ("job_title_query", "job_search_mode", "job_schedule_query", "job_schedule_code", "job_salary_filter"),
}
MARKETPLACE_SEARCH_PLACES = {
    "rental": ("country", "city"),
    "jobs": ("country", "city", "job_candidate_country"),
}


def search_history_update(form, snapshot):
    if (
        not form.get("direct_search") or form["step"] not in ("results", "job_results")
        or form.get("search_page_failed")
    ):
        return {}
    section = form["marketplace_section"]
    history = snapshot.get(MARKETPLACE_SEARCH_HISTORY) or {}
    fields = (*MARKETPLACE_SEARCH_PLACES[section], *MARKETPLACE_SEARCH_FILTERS[section], "pages")
    entry = {key: form[key] for key in fields if key in form}
    return {MARKETPLACE_SEARCH_HISTORY: {**history, section: {**entry, "sender": form["sender"]}}}


def marketplace_search_preference(form, section):
    preference = {key: form[key] for key in MARKETPLACE_SEARCH_FILTERS[section] if key in form}
    preference["pages"] = restore_search_pages(form.get("pages"))
    for key in MARKETPLACE_SEARCH_PLACES[section]:
        place = form.get(key)
        if place and place.get("id"):
            preference[f"{key}_id"] = str(place["id"])
    return preference


async def persist_marketplace_search(form, snapshot):
    history = search_history_update(form, snapshot).get(MARKETPLACE_SEARCH_HISTORY)
    if not history:
        return
    section = form["marketplace_section"]
    previous = (snapshot.get(MARKETPLACE_SEARCH_HISTORY) or {}).get(section) or {}
    previous = previous if previous.get("sender") == form["sender"] else {}
    preference = marketplace_search_preference(form, section)
    if preference == marketplace_search_preference(previous, section):
        return
    try:
        async with get_session() as session:
            users = UserService(session)
            user = await users.get_user_by_telegram_id(form["sender"])
            if user is None or user.status != "active":
                return
            await users.repository.remember_marketplace_search(
                user_id=user.id, tenant_id=user.tenant_id, section=section, preference=preference,
            )
            await session.commit()
    except (SQLAlchemyError, PlatformTelegramAccountUnlinkedError) as error:
        logger.warning("marketplace_search_preference_write_failed type=%s", type(error).__name__)


async def load_marketplace_search(telegram_id, section, language):
    try:
        async with get_session() as session:
            user = await UserService(session).get_user_by_telegram_id(telegram_id)
            if user is None or user.status != "active":
                return None
            stored = (user.extra_metadata or {}).get(TELEGRAM_MARKETPLACE_SEARCH_KEYS[section])
            if not isinstance(stored, dict):
                return None

            entry = {key: stored[key] for key in MARKETPLACE_SEARCH_FILTERS[section] if key in stored}
            ids = {
                key: UUID(stored[f"{key}_id"])
                for key in MARKETPLACE_SEARCH_PLACES[section] if stored.get(f"{key}_id")
            }
            country_ids = [ids[key] for key in ("country", "job_candidate_country") if key in ids]
            if country_ids:
                translated_name = getattr(Country, f"name_{language}", Country.name)
                rows = (await session.execute(
                    select(Country.id, Country.code, Country.name, translated_name.label("translated_name"))
                    .where(Country.id.in_(country_ids), Country.is_active.is_(True), rental_country_allowed(Country))
                )).mappings().all()
                localized = localized_country_options(rows, language=language, query=None, offset=0, limit=len(rows))
                by_id = {row["id"]: {**row, "id": str(row["id"])} for row in localized}
                for key in ("country", "job_candidate_country"):
                    if ids.get(key) in by_id:
                        entry[key] = by_id[ids[key]]

            if "country" in entry and "city" in ids:
                city = (await session.execute(
                    select(City.id, rental_city_name(City.__table__.c, language).label("name"))
                    .where(City.id == ids["city"], City.country_id == ids["country"], City.is_active.is_(True))
                )).mappings().one_or_none()
                if city is not None:
                    entry["city"] = {"id": str(city["id"]), "name": city["name"]}

            if ids.keys() <= entry.keys():
                entry["pages"] = restore_search_pages(stored.get("pages"))
            else:
                entry["pages"] = [None]
            return {**entry, "sender": telegram_id}
    except (SQLAlchemyError, PlatformTelegramAccountUnlinkedError, TypeError, ValueError) as error:
        logger.warning("marketplace_search_preference_read_failed type=%s", type(error).__name__)
        return None


def direct_place_change(form, action):
    if not form.get("direct_search"):
        return None
    step = form["step"]
    results = "job_results" if marketplace_jobs.has_jobs(form) else "results"
    if step == results and action == "search-place":
        if marketplace_jobs.has_jobs(form) and form.get("job_search_mode") == "remote":
            return form
        previous = {name: form.get(name) for name in ("country", "city", "pages")}
        return {**form, "step": "country", "place_before": previous,
                "country": None, "city": None, "query": None, "pages": [None]}
    if step == "country" and form.get("place_before") is not None:
        if action == "back":
            return {**form, **form["place_before"], "step": results, "query": None, "place_before": None}
        if action == "search-all-places":
            return {**form, "step": results, "country": None, "city": None,
                    "query": None, "place_before": None, "pages": [None]}
    return None


def place_button(form, text, action):
    prefix = PREFIX
    if form.get("direct_search") and form["step"] in (
        "results", "detail", "country", "city", "types", "terms", "budget", "rental_more",
        "job_results", "job_detail", "job_search_title", "job_search_filters", "job_search_mode",
        "job_search_schedule", "job_search_salary", "job_phrase_places",
    ):
        prefix = "RLJ:" if marketplace_jobs.has_jobs(form) else "RLR:"
    return InlineKeyboardButton(text=text, callback_data=f"{prefix}{form['token']}:{action}")


PROPERTY_TYPES = ("apartment", "house", "room")
RENTAL_TERMS = ("under_one_month", "one_to_under_three_months", "three_months_to_one_year")


async def load_listings(*, bot, event_update, form):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.search_rentals(
            country_id=UUID(form["country"]["id"]) if form.get("country") else None,
            city_id=UUID(form["city"]["id"]) if form.get("city") else None,
            property_type=form.get("property_type"), rental_term=form.get("rental_term"),
            max_monthly_eur=form.get("max_monthly_eur"),
            language=form["language"],
            cursor=form["pages"][-1],
        )


def filter_label(code, language):
    if code is None:
        return t("rental_any", language)
    if code in PROPERTY_TYPES or code in RENTAL_TERMS:
        return t("rental_" + code, language)
    return code.replace("_", " ")


async def load_listing_detail(*, bot, event_update, listing_id, language):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.rental_listing_detail(listing_id=listing_id, language=language)


async def load_listing_photo(*, bot, event_update, listing_id):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        content, extension = await client.rental_listing_photo_content(listing_id=listing_id)
    return BufferedInputFile(content, filename=f"rental{extension}")


async def send_listing_photo(*, bot, chat_id, event_update, listing_id, caption=None, markup=None):
    try:
        photo = await load_listing_photo(bot=bot, event_update=event_update, listing_id=listing_id)
        if caption is not None:
            encoded_caption = caption.encode("utf-16-le")
            if len(encoded_caption) > 2048:
                caption = encoded_caption[:2046].decode("utf-16-le", errors="ignore").rstrip() + "…"
        return await bot.send_photo(
            chat_id, photo, caption=caption, reply_markup=markup, parse_mode=None,
        )
    except (ConstructionApiClientError, TelegramAuthenticationError, TelegramAPIError):
        return None


async def render_rental_detail(form, *, bot, event_update):
    language = form["language"]
    form["booking_target"] = None
    place = search_place_label(form)
    try:
        item = await load_listing_detail(
            bot=bot, event_update=event_update, listing_id=UUID(form["listing_id"]), language=language,
        )
    except ConstructionApiClientError as error:
        if error.status_code == 404:
            return place + "\n\n" + t("rental_listing_unavailable", language), []
        return place + "\n\n" + t("rental_load_failed", language), [
            [place_button(form, t("search_geo_retry", language), "retry")],
        ]
    except TelegramAuthenticationError:
        return place + "\n\n" + t("rental_load_failed", language), []

    if item.id != UUID(form["listing_id"]) or any(
        form.get(field) and str(getattr(item, f"{field}_id")) != form[field]["id"]
        for field in ("country", "city")
    ):
        return place + "\n\n" + t("rental_listing_unavailable", language), []
    text = listing_place_label(item, form) + "\n\n" + filter_label(item.property_type, language)
    text += " · " + filter_label(item.rental_term, language)
    text += rental_characteristic_lines(item, language)
    text += "\n" + rental_price_line(item, language, public=True)
    booking_today = getattr(item, "has_confirmed_booking_today", None)
    if booking_today is not None:
        key = "rental_booking_today_confirmed" if booking_today else "rental_booking_today_clear"
        text += "\n" + t(key, language)
    if item.description:
        text += "\n\n" + (item.description[:1000] + "…" if len(item.description) > 1000 else item.description)
    if getattr(item, "has_photo", False):
        form["detail_photo_id"] = item.id
    form["booking_target"] = str(item.id)
    return text, [[place_button(form, t("rental_booking_start", language), "booking-start")]]


async def render_rental_search(form, *, bot, event_update):
    if form["step"] == "detail":
        text, rows = await render_rental_detail(form, bot=bot, event_update=event_update)
        return text, rows, []
    language = form["language"]
    text = search_place_label(form)
    kind = filter_label(form.get("property_type"), language)
    term = filter_label(form.get("rental_term"), language)
    text += f"\n{t('rental_filter_type', language)}: {kind}"
    text += f"\n{t('rental_filter_term', language)}: {term}"
    step = form["step"]
    budget = form.get("max_monthly_eur")
    if budget is not None:
        text += f"\n{t('marketplace_budget', language)} · {budget} €"
    if step == "budget":
        rows = []
        if budget is not None:
            rows.append([place_button(form, t("marketplace_budget_clear", language), "clear-budget")])
        return text + "\n\n" + t("marketplace_budget_input", language), rows, []

    if step == "rental_more":
        return text + "\n\n" + t("marketplace_rent_more_filters", language), [
            [place_button(form, t("rental_filter_term", language), "terms")],
        ], []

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

    filters = [
        [place_button(form, t("rental_filter_type", language), "types"),
         place_button(form, t("rental_filter_term", language), "terms")],
    ]
    if form.get("direct_search"):
        filters = [
            [place_button(form, t("marketplace_choose_place", language), "search-place"),
             place_button(form, t("marketplace_budget", language), "budget")],
            [place_button(form, t("rental_filter_type", language), "types"),
             place_button(form, t("marketplace_rent_more", language), "rental-more")],
        ]
    form["listing_ids"] = []
    form["rental_empty"] = False
    form.pop("search_page_failed", None)
    try:
        page = await load_marketplace_result_page(
            form, lambda pages: load_listings(bot=bot, event_update=event_update, form={**form, "pages": pages}),
        )
    except (ConstructionApiClientError, TelegramAuthenticationError):
        form["search_page_failed"] = True
        form["next"] = None
        return text + "\n\n" + t("rental_load_failed", language), [
            [place_button(form, t("search_geo_retry", language), "retry")],
            *filters,
        ], []
    form["next"] = page.meta.next_cursor
    form["listing_ids"] = [str(item.id) for item in page.data]
    cards = []
    for index, item in enumerate(page.data):
        kind = filter_label(item.property_type, language)
        term = filter_label(item.rental_term, language)
        price = rental_price_line(item, language, public=True)
        card = f"{kind} · {term}\n{listing_place_label(item, form)}"
        card += rental_characteristic_lines(item, language) + "\n" + price
        summary = " ".join((item.description or "").split())
        if len(summary) > 180:
            summary = summary[:180].rstrip() + "…"
        if summary:
            card += f"\n\n{t('rental_description_label', language)}\n{summary}"
        button = place_button(form, t("rental_open_listing", language), f"listing-{index}")
        photo_id = item.id if getattr(item, "has_photo", False) else None
        cards.append((card, InlineKeyboardMarkup(inline_keyboard=[[button]]), photo_id))
    message_key = "rental_found_listings" if cards else "rental_listings_empty"
    if form.get("direct_search") and not cards and not any(
        form.get(key) is not None for key in ("country", "city", "property_type", "rental_term", "max_monthly_eur")
    ):
        message_key = "marketplace_rent_no_listings"
    if form.get("direct_search") and cards:
        text += "\n\n" + t("marketplace_results_page_count", language).format(count=len(cards))
    else:
        text += "\n\n" + t(message_key, language)
    if form.get("direct_search") and not cards:
        form["rental_empty"] = True
        place_label = "marketplace_rent_other_city" if form.get("city") else "marketplace_rent_choose_city"
        filters[0][0] = place_button(form, t(place_label, language), "search-place")
        if form.get("property_type") is not None:
            filters.append([place_button(form, t("marketplace_rent_any_type", language), "clear-type")])
        if form.get("rental_term") is not None:
            filters.append([place_button(form, t("marketplace_rent_clear_term", language), "clear-term")])
        if budget is not None:
            filters.append([place_button(form, t("marketplace_budget_clear", language), "clear-budget")])
    navigation = []
    if len(form["pages"]) > 1:
        navigation.append(place_button(form, "←", "previous"))
    if form["next"] is not None:
        navigation.append(place_button(form, "→", "next"))
    return text, filters + ([navigation] if navigation else []), cards


def change_filters(form, action):
    step = form["step"]
    if form.get("direct_search"):
        if step in ("budget", "results") and action == "clear-budget" and form.get("max_monthly_eur") is not None:
            return {**form, "step": "results", "max_monthly_eur": None, "pages": [None]}
        if step == "results" and action == "budget":
            return {**form, "step": "budget"}
        if step == "budget" and action == "back":
            return {**form, "step": "results"}
        if step == "results" and form.get("rental_empty"):
            field = {"clear-type": "property_type", "clear-term": "rental_term"}.get(action)
            if field is not None and form.get(field) is not None:
                return {**form, field: None, "pages": [None]}
        if step == "results" and action == "rental-more":
            return {**form, "step": "rental_more"}
        if step == "rental_more" and action == "terms":
            return {**form, "step": "terms"}
        if step == "terms" and action == "back":
            return {**form, "step": "rental_more"}
        if step in ("types", "rental_more") and action == "back":
            return {**form, "step": "results"}
    if step == "results" and action in ("types", "terms"):
        return {**form, "step": action}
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
    if step in ("types", "terms") and action == "back":
        return {**form, "step": "results"}
    if step == "results" and action == "back" and not form.get("direct_search"):
        return {**form, "step": "city", "city": None, "query": None, "pages": [None]}
    if step == "types" and action.startswith("types-"):
        value = action.removeprefix("types-")
        if value in ("any", *PROPERTY_TYPES):
            return {**form, "property_type": None if value == "any" else value, "step": "results", "pages": [None]}
    if step == "terms" and action.startswith("terms-"):
        value = action.removeprefix("terms-")
        if value in ("any", *RENTAL_TERMS):
            return {**form, "rental_term": None if value == "any" else value, "step": "results", "pages": [None]}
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
        prompt = "marketplace_structured_price_prompt" if step == "pub_price" else "rental_" + step
        text += "\n\n" + t(prompt, language)
        field = step.removeprefix("pub_")
        if field in RENTAL_CHARACTERISTICS:
            if draft.get(field) is not None:
                rows.append([place_button(form, t("rental_clear_field", language), "pub_skip")])
            rows.append([place_button(form, t("back", language), "pub-fact-back")])
        else:
            rows = [[place_button(form, t("rental_pub_skip", language), "pub_skip")]]
    elif step == "pub_review":
        text += "\n\n" + t("rental_pub_review", language)
        text += "\n" + filter_label(draft["property_type"], language)
        text += " · " + filter_label(draft["rental_term"], language)
        text += rental_characteristic_lines(draft, language)
        text += "\n" + rental_price_line(draft, language)
        if draft.get("description"):
            text += "\n\n" + draft["description"]
        if form.get("publication_notice"):
            text += "\n\n" + t("rental_pub_rejected", language)
        rows = [[place_button(form, t("rental_publish", language), "pub_save")]]
        rows.append([
            place_button(form, t("rental_" + field, language), f"pub-fact-{field}")
            for field in RENTAL_CHARACTERISTICS
        ])
    rows.append([place_button(form, t("cancel", language), "pub_cancel")])
    return text, rows


def apply_publication_text(form, value):
    step = form["step"]
    next_step = PUBLICATION_TEXT_NEXT[step]
    fields = rental_text_values(step.removeprefix("pub_"), value)
    return {**form, "draft": {**form["draft"], **fields}, "step": next_step}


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
    if step == "pub_review" and action.startswith("pub-fact-"):
        field = action.removeprefix("pub-fact-")
        if field in RENTAL_CHARACTERISTICS:
            return {**form, "step": f"pub_{field}"}
    if action == "pub-fact-back" and step.removeprefix("pub_") in RENTAL_CHARACTERISTICS:
        return {**form, "step": "pub_review"}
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
    text += rental_characteristic_lines(item, language)
    text += "\n" + rental_price_line(item, language)
    if item["description"]:
        text += "\n\n" + item["description"][:1000]
    return text


def owned_listing_screen(form):
    language = form["language"]
    step = form["step"]
    item = form.get("owned_draft") or form["owned_item"]
    text = format_owned_listing(item, language)
    if step == "owned_card":
        photo_label = "rental_photo_replace" if item.get("has_photo") else "rental_photo_add"
        actions = [("rental_edit_mine", "owned-edit"), (photo_label, "owned-photo"), ("rental_delete_mine", "owned-delete")]
    elif step == "owned_photo":
        text = t("rental_photo_input", language)
        actions = []
    elif step == "owned_photo_review":
        text = t("rental_photo_review", language)
        actions = [("rental_photo_save", "owned-photo-save")]
    elif step == "owned_photo_pending":
        text = t("rental_mine_refresh", language)
        actions = []
    elif step == "owned_delete":
        text += "\n\n" + t("rental_delete_confirm", language)
        actions = [("rental_delete_mine", "owned-withdraw")]
    elif step == "owned_edit":
        actions = [
            ("rental_edit_place", "owned-place"), ("rental_filter_type", "owned-type"),
            ("rental_filter_term", "owned-term"), ("rental_edit_description", "owned-description"),
            ("rental_price_label", "owned-price"),
        ]
        actions.extend((f"rental_{field}", f"owned-{field}") for field in RENTAL_CHARACTERISTICS)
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
        prompt = "marketplace_structured_price_prompt" if step == "owned_price" else "rental_pub_" + step.removeprefix("owned_")
        text = t(prompt, language)
        actions = [("rental_clear_field", "owned-clear")]
    if form.get("owned_photo_notice"):
        text += "\n\n" + t(form["owned_photo_notice"], language)
    return text, [[place_button(form, t(label, language), action)] for label, action in actions]


def edit_owned_draft(form, **values):
    return {**form, "step": "owned_edit", "owned_draft": {**form["owned_draft"], **values}}


def change_owned_screen(form, action):
    step = form["step"]
    form = {**form, "owned_photo_notice": None}
    if step == "mine" and action.startswith("owned-open-"):
        index = action.removeprefix("owned-open-")
        items = form.get("owned_items", [])
        if index in {str(position) for position in range(len(items))}:
            return {**form, "step": "owned_card", "owned_item": items[int(index)], "owned_draft": None}
    if step == "owned_card":
        if action == "owned-photo":
            return {**form, "step": "owned_photo", "photo_input": None, "owned_photo_notice": None}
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
            **{f"owned-{field}": f"owned_{field}" for field in RENTAL_CHARACTERISTICS},
            "owned-description": "owned_description", "owned-price": "owned_price",
        }
        if action in fields:
            return {**form, "step": fields[action]}
    if action == "back" and step in ("owned_photo", "owned_photo_review", "owned_photo_pending"):
        if step == "owned_photo_pending":
            return {**form, "step": "mine", "pages": [None], "owned_item": None, "photo_input": None}
        previous = "owned_photo" if step == "owned_photo_review" else "owned_card"
        return {**form, "step": previous, "photo_input": None, "owned_photo_notice": None}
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
            if step == "owned_price":
                return edit_owned_draft(form, **rental_price_input(None))
            field, _ = RENTAL_TEXT_FIELDS[step.removeprefix("owned_")]
            return edit_owned_draft(form, **{field: None})
    return None


def select_rental_city(form, choice):
    if form.get("direct_search"):
        step = "job_results" if marketplace_jobs.has_jobs(form) else "results"
        return {**form, "step": step, "city": choice, "query": None, "pages": [None], "place_before": None}
    if marketplace_jobs.has_jobs(form):
        return marketplace_jobs.choose_city(form, choice)
    if form.get("owned_location"):
        updated = edit_owned_draft(
            form, country_id=form["country"]["id"], country_name=form["country"]["name"],
            city_id=choice["id"], city_name=choice["name"],
        )
        return {**updated, "owned_location": False, "country": None, "city": None, "query": None, "pages": [None]}
    if form.get("publication_origin"):
        return {
            **form, "step": "pub_type", "city": choice, "query": None, "pages": [None], "draft": {},
            "publication_default_city": None, "publication_city_query": None,
        }
    return {**form, "step": "results", "city": choice, "query": None, "pages": [None]}


async def change_owned_from_bot(*, bot, event_update, form):
    source = form["owned_item"]
    draft = form["owned_draft"] if form["step"] == "owned_edit" else None
    fields = None if draft is None else {
        field: draft[field]
        for field in (*OWNED_LISTING_FIELDS, *sorted(RENTAL_PRICE_FIELDS), *RENTAL_CHARACTERISTICS)
        if field in draft
    }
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
    event_update=None, detail_photo_id=None,
):
    source = event if isinstance(event, Message) else event.message
    sent_ids = []
    applied = False
    try:
        if detail_photo_id is not None:
            photo = await send_listing_photo(
                bot=bot, chat_id=source.chat.id, event_update=event_update, listing_id=detail_photo_id,
            )
            if photo is not None:
                sent_ids.append(photo.message_id)
        for chunk in transcript:
            sent = await bot.send_message(source.chat.id, chunk, parse_mode=None)
            sent_ids.append(sent.message_id)
        transcript_count = len(sent_ids)
        header_id = None
        job_filter_message_id = None
        if result_cards and form.get("direct_search") and form["step"] in ("results", "job_results"):
            header_options = {"parse_mode": None}
            footer_key = "marketplace_results_controls"
            if form["step"] == "job_results":
                filter_rows, navigation_rows = [], []
                for row in markup.inline_keyboard:
                    if all(
                        (button.callback_data or "").rsplit(":", 1)[-1] in JOB_RESULTS_HEADER_ACTIONS
                        for button in row
                    ):
                        filter_rows.append(row)
                    else:
                        navigation_rows.append(row)
                header_options["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=filter_rows)
                markup = InlineKeyboardMarkup(inline_keyboard=navigation_rows)
                footer_key = "marketplace_vacancy_navigation"
            header = await bot.send_message(source.chat.id, text, **header_options)
            header_id = header.message_id
            if form["step"] == "job_results":
                job_filter_message_id = header_id
            sent_ids.append(header_id)
            text = t(footer_key, form["language"])
        cards_start = len(sent_ids)
        for card_text, card_markup, photo_id in result_cards:
            sent = None
            if photo_id is not None:
                sent = await send_listing_photo(
                    bot=bot, chat_id=source.chat.id, event_update=event_update, listing_id=photo_id,
                    caption=card_text, markup=card_markup,
                )
            if sent is None:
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
                "booking_chat_message_ids": sent_ids[:transcript_count],
                "result_header_message_id": header_id,
                "job_filter_message_id": job_filter_message_id,
                "result_card_message_ids": sent_ids[cards_start:-1],
            },
            "last_menu_message_id": sent.message_id,
            **search_history_update(form, snapshot),
        })
        applied = True
    except TelegramAPIError:
        return
    finally:
        if not applied:
            await clear_booking_chat_messages(bot, source.chat.id, sent_ids)
    await persist_marketplace_search(form, snapshot)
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
    if form.get("direct_search") and form["step"] in ("job_results", "results"):
        text = t("marketplace_vacancy_results" if jobs else "marketplace_rent_results", language)
    send_uncertain = "rental_booking_send_uncertain" in (
        form.get("booking_chat_notice"), form.get("app_notice"),
    )
    rows = []
    transcript = []
    form = {**form, "token": uuid4().hex[:16], "options": [], "geo_keys": [],
            "city_alternatives": [], "next": None}
    source = event if isinstance(event, Message) else event.message
    result_cards = []
    form["owned_card_message_ids"] = []
    form.pop("job_result_card_message_ids", None)
    form["result_card_message_ids"] = []
    form["result_header_message_id"] = None
    form.pop("job_filter_message_id", None)
    if form["step"] in ("mine", "job_mine"):
        await send_owned_listing_page(
            source, state, form, snapshot=snapshot, bot=bot, event_update=event_update,
        )
        return
    job_country_purpose = form.get("job_country_purpose") if jobs else None
    country = None if job_country_purpose else form.get("country")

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
            for index, item in enumerate(form["job_results"]):
                card = marketplace_jobs.format_public_job_card(
                    item, place=marketplace_jobs.job_card_place(item, form), language=language, preview=True,
                )
                button = place_button(form, t("jobs_open_vacancy", language), f"job-open-{index}")
                result_cards.append((card, InlineKeyboardMarkup(inline_keyboard=[[button]]), None))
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
        if form["step"] == "owned_card" and form["owned_item"].get("has_photo"):
            form["detail_photo_id"] = UUID(form["owned_item"]["id"])
        text += "\n\n" + section
    elif form["step"] in ("selected", "types", "terms", "results", "detail", "budget", "rental_more"):
        section, rows, result_cards = await render_rental_search(form, bot=bot, event_update=event_update)
        text += "\n\n" + section
    else:
        if not jobs and form.get("publication_origin"):
            text += "\n\n" + t("rental_publish", language) + "\n" + t("rental_pub_location_help", language)
            if form["step"] == "city":
                suggested = form.get("publication_default_city")
                if suggested and not form["query"]:
                    rows.append([place_button(form, suggested["name"], "pub-default-city")])
                rows.append([place_button(form, t("rental_pub_change_country", language), "pub-change-country")])
        if country is not None:
            text += f"\n\n{country['name']}"
        if job_country_purpose:
            label = "jobs_candidate_country" if job_country_purpose == "candidate" else "jobs_remote_one_country"
            text += "\n\n" + t(label, language)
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
                candidates, alternatives = (), ()
                failed = False
                discover = (
                    form["step"] == "city" and country is not None
                    and form["pages"] == [None] and len(form["query"] or "") >= 2
                )
                if discover and form.get("direct_search"):
                    try:
                        alternatives = await load_city_alternatives(bot=bot, event_update=event_update, form=form)
                    except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                        pass
                if discover and not alternatives:
                    try:
                        candidates = await external_rental_city(
                            bot=bot, event_update=event_update, form=form,
                        )
                    except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                        failed = True
                        text += "\n\n" + t("rental_load_failed", language)
                        rows.append([place_button(form, t("search_geo_retry", language), "retry")])
                if alternatives:
                    form["city_alternatives"] = [item.model_dump(mode="json") for item in alternatives]
                    text += "\n\n" + t("marketplace_city_other_country", language)
                    for index, item in enumerate(alternatives):
                        label = f"{item.city.name} · {item.country.name}"
                        rows.append([place_button(form, label, f"city-alternative-{index}")])
                    rows.append([place_button(form, t("marketplace_city_stay", language), "city-stay")])
                elif candidates:
                    form["geo_keys"] = [item.key for item in candidates]
                    rows.extend(
                        [place_button(form, item.label, f"geo-{index}")]
                        for index, item in enumerate(candidates)
                    )
                    text += "\n\n© OpenStreetMap · ODbL"
                elif not failed:
                    text += "\n\n" + t("rental_place_empty", language)
        if not form["options"]:
            form["options"] = previous_city_options(form, snapshot)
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

    if form.get("direct_search") and form["step"] == "country" and not job_country_purpose:
        rows.append([place_button(form, t("marketplace_all_places", language), "search-all-places")])
    if job_country_purpose == "candidate" and form.get("job_candidate_country"):
        rows.append([place_button(form, t("jobs_candidate_country_clear", language), "job-candidate-clear")])
    if form["step"] != "home":
        direct_results = form.get("direct_search") and form["step"] in ("job_results", "results")
        if not form["step"].startswith("pub_") and not direct_results:
            back_label = {
                "job_results": "jobs_change_search",
                "job_done": "jobs_my_vacancies_btn",
                marketplace_job_application_ui.APPLY_REVIEW: "jobs_edit_application_text",
            }.get(form["step"], "back")
            if form.get("direct_search"):
                back_label = {
                    "detail": "marketplace_back_listings", "job_detail": "marketplace_back_vacancies",
                }.get(form["step"], back_label)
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
    detail_photo_id = form.pop("detail_photo_id", None)
    photo_review = isinstance(event, Message) and form["step"] == "owned_photo_review"
    if (result_cards or transcript or detail_photo_id or fresh_text_prompt
            or fresh_draft_prompt or input_error or notice_opened or photo_review):
        await replace_marketplace_screen(
            event, state, form, snapshot=snapshot, bot=bot, text=text, markup=markup,
            transcript=transcript, result_cards=result_cards,
            event_update=event_update, detail_photo_id=detail_photo_id,
            delete_input=input_error is None and not send_uncertain and not photo_review,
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
        **search_history_update(form, snapshot),
    })
    await persist_marketplace_search(form, snapshot)
    previous_chat = (snapshot.get(FORM) or {}).get("booking_chat_message_ids")
    chat_id = (event if isinstance(event, Message) else event.message).chat.id
    await clear_booking_chat_messages(bot, chat_id, previous_chat)
    previous = snapshot.get(FORM) or {}
    await cleanup_rental_messages(bot, source.chat.id, listing_card_message_ids(previous))


def change_selection(form, action):
    if form["step"] == "country" and marketplace_jobs.has_jobs(form) and form.get("job_country_purpose"):
        updated = marketplace_jobs.change_job_country(form, action)
        if updated is not None:
            return updated
    direct = direct_place_change(form, action)
    if direct is not None:
        return direct
    if form.get("direct_search") and form["step"] == "city" and form.get("city_alternatives"):
        if action == "city-stay":
            return {**form, "query": None, "pages": [None]}
        for index, item in enumerate(form["city_alternatives"]):
            if action == f"city-alternative-{index}":
                return select_rental_city({**form, "country": item["country"]}, item["city"])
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
    if step == "city" and form.get("publication_origin"):
        if action == "pub-default-city" and form.get("publication_default_city") and not form["query"]:
            return select_rental_city(form, form["publication_default_city"])
        if action in ("pub-change-country", "back"):
            return {
                **form, "step": "country", "country": None, "city": None,
                "query": None, "pages": [None], "publication_default_city": None, "publication_city_query": None,
            }
    if step == "rental_host" and action == "host-publish":
        return {
            **form, "step": "country", "publication_origin": step,
            "country": None, "city": None, "query": None, "pages": [None],
            "publication_default_city": None, "publication_city_query": None,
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
            city_query = form.get("publication_city_query") if form.get("publication_origin") else None
            return {
                **form, "step": "city", "country": choice, "query": city_query, "pages": [None],
                "publication_default_city": None, "publication_city_query": None,
            }
        if form["step"] == "city":
            return select_rental_city(form, choice)
    return change_filters(form, action)


def is_rental_callback_source(form, message_id, action):
    filter_message_id = form.get("job_filter_message_id")
    if filter_message_id is not None and action in JOB_RESULTS_HEADER_ACTIONS:
        return message_id == filter_message_id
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


def marketplace_entry_view(data, sender_id, language, entry):
    section = DIRECT_ENTRIES.get(entry)
    view = {
        "language": language, "sender": sender_id,
        "step": "home", "country": None, "city": None, "query": None, "pages": [None],
        "marketplace_section": "jobs" if entry == marketplace_jobs.ENTRY else "rental",
    }
    if section is not None:
        saved = (data.get(MARKETPLACE_SEARCH_HISTORY) or {}).get(section, {})
        if saved.get("sender") == sender_id:
            view.update(saved)
        view.update(
            marketplace_section=section, direct_search=True,
            step="job_results" if section == "jobs" else "results",
        )
    return view


def recovery_entry(value):
    if value in DIRECT_ENTRIES:
        return value
    parts = value.split(":")
    if (
        len(parts) == 3 and len(parts[1]) == 16
        and all(char in "0123456789abcdef" for char in parts[1])
    ):
        return SEARCH_SCREEN_ENTRIES.get(parts[0] + ":")
    return None


async def offer_search_recovery(callback, bot, data, language):
    entry = recovery_entry(callback.data)
    if (
        entry is None or bot is None or not is_rental_entry(callback.message, callback.data)
        or callback.message.message_id == data.get("last_menu_message_id")
    ):
        return False
    section = DIRECT_ENTRIES[entry]
    label = "marketplace_reopen_jobs" if section == "jobs" else "marketplace_reopen_rentals"
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t(label, language), callback_data=f"RL:recover:{section}"),
    ]])
    try:
        await bot.edit_message_reply_markup(
            chat_id=callback.message.chat.id, message_id=callback.message.message_id, reply_markup=markup,
        )
    except TelegramAPIError:
        return False
    await callback.answer(t("marketplace_use_recovery_button", language))
    return True


@router.callback_query(F.data.in_(ENTRY_ACTIONS) | F.data.startswith(SEARCH_PREFIXES))
async def rental_location_callback(callback: CallbackQuery, state, bot, event_update):
    try:
        await handle_rental_location_callback(callback, state, bot, event_update)
    except TelegramBadRequest as error:
        if "query is too old" not in str(error).lower():
            raise


async def handle_rental_location_callback(callback, state, bot, event_update):
    language = normalize_language(callback.from_user.language_code)
    reopen = "jobs_reopen" if callback.data in (marketplace_jobs.ENTRY, "M_FIND_JOBS") else "rental_reopen"
    if not is_private(callback.message, callback.from_user):
        await callback.answer(t(reopen, language), show_alert=True)
        return
    reopen = "marketplace_screen_expired"
    async with main_menu_transition_lock(state):
        data = await state.get_data()
        menu = callback.message.message_id
        form = None
        callback_answered = False
        if await state.get_state() is None:
            if callback.data.startswith(CHAT_NOTICE_PREFIX):
                language = await get_rental_language(callback.from_user.id, language)
                reopen = "rental_load_failed"
                try:
                    form = await open_notified_chat(callback, bot=bot, event_update=event_update, language=language)
                except (ConstructionApiClientError, TelegramAuthenticationError, ValueError):
                    pass
            elif callback.data in ENTRY_ACTIONS or callback.data in SEARCH_RECOVERY_ENTRIES:
                recovery = callback.data in SEARCH_RECOVERY_ENTRIES
                if (recovery or menu == data.get("last_menu_message_id")) and is_rental_entry(callback.message, callback.data):
                    entry = SEARCH_RECOVERY_ENTRIES.get(callback.data, callback.data)
                    section = DIRECT_ENTRIES.get(entry)
                    if section is not None:
                        key = "marketplace_jobs_loading" if section == "jobs" else "marketplace_rent_loading"
                        await callback.answer(t(key, normalize_language(data.get("user_language") or language)))
                        callback_answered = True
                    language = await get_rental_language(callback.from_user.id, language)
                    sender_id = callback.from_user.id
                    history = data.get(MARKETPLACE_SEARCH_HISTORY) or {}
                    if section is not None and (history.get(section) or {}).get("sender") != sender_id:
                        saved_search = await load_marketplace_search(sender_id, section, language)
                        if saved_search is not None:
                            data = {**data, MARKETPLACE_SEARCH_HISTORY: {**history, section: saved_search}}
                    form = marketplace_entry_view(data, sender_id, language, entry)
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
                    if existing["step"] == "owned_photo_review" and parts[2] == "owned-photo-save":
                        await callback.answer()
                        await confirm_owned_photo(
                            callback, state, existing, snapshot=data, bot=bot, event_update=event_update,
                        )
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
                        if form is not None and existing["step"] == "rental_host" and parts[2] == "host-publish":
                            await callback.answer()
                            try:
                                country, city = await publication_locale(
                                    callback.from_user.id, callback.from_user.language_code, form["language"],
                                )
                            except SQLAlchemyError:
                                country, city = None, None
                            if country is not None:
                                form.update(step="city", country=country, publication_default_city=city)
                            await render(callback, state, form, snapshot=data, bot=bot, event_update=event_update)
                            return
        if form is None:
            if await state.get_state() is None and await offer_search_recovery(callback, bot, data, language):
                return
            await callback.answer(t(reopen, language), show_alert=True)
            return
        if not callback_answered:
            if form.get("direct_search") and form["step"] in {"results", "job_results"}:
                key = "marketplace_jobs_loading" if form["step"] == "job_results" else "marketplace_rent_loading"
                await callback.answer(t(key, form["language"]))
            else:
                await callback.answer()
        await render(callback, state, form, snapshot=data, bot=bot, event_update=event_update)


class RentalPhotoBuffer(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > PHOTO_MAX_SIZE:
            raise ValueError("Rental photo is too large.")
        return super().write(data)


async def upload_owned_photo(*, bot, event_update, form):
    photo, item = form["photo_input"], form["owned_item"]
    with RentalPhotoBuffer() as buffer:
        await bot.download(photo["file_id"], destination=buffer)
        content = buffer.getvalue()
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=bot_application(), context=context) as client:
        return await client.replace_my_rental_photo(
            listing_id=UUID(item["id"]), expected_row_version=item["row_version"],
            mime_type=photo["mime_type"], content=content,
        )


async def confirm_owned_photo(callback, state, form, *, snapshot, bot, event_update):
    pending = {**form, "step": "owned_photo_pending"}
    await state.update_data(**{FORM: pending})
    updated = {**form, "step": "owned_photo", "photo_input": None, "owned_photo_notice": "rental_photo_invalid"}
    try:
        result = await upload_owned_photo(bot=bot, event_update=event_update, form=pending)
    except (ClientError, TelegramAPIError, TimeoutError, ValueError):
        pass
    except (ConstructionApiClientError, TelegramAuthenticationError) as error:
        if getattr(error, "status_code", None) not in (413, 415, 422):
            updated.update(
                step="mine", pages=[None], owned_item=None, owned_draft=None,
                owned_notice="rental_mine_refresh", owned_photo_notice=None,
            )
    else:
        updated.update(
            step="owned_card",
            owned_item={**form["owned_item"], "has_photo": True, "row_version": result.row_version},
            owned_photo_notice="rental_photo_saved",
        )
    await render(callback, state, updated, snapshot={**snapshot, FORM: pending}, bot=bot, event_update=event_update)


class RentalPhotoInput(BaseFilter):
    async def __call__(self, message: Message, state):
        if (
            not is_private(message, message.from_user) or (message.text or "").startswith("/")
            or await state.get_state() is not None
        ):
            return False
        form = current_form(await state.get_data(), message.from_user.id)
        return form is not None and form["step"] == "owned_photo"


@router.message(RentalPhotoInput())
async def receive_rental_photo(message: Message, state, bot, event_update):
    async with main_menu_transition_lock(state):
        if not await RentalPhotoInput()(message, state):
            return
        data = await state.get_data()
        form = current_form(data, message.from_user.id)
        source = message.photo[-1] if message.photo else message.document
        mime_type = "image/jpeg" if message.photo else getattr(source, "mime_type", None)
        if (
            source is None or message.media_group_id is not None or mime_type not in RENTAL_PHOTO_TYPES
            or (source.file_size is not None and not 0 < source.file_size <= PHOTO_MAX_SIZE)
        ):
            await render(
                message, state, {**form, "owned_photo_notice": "rental_photo_invalid"},
                snapshot=data, bot=bot, event_update=event_update,
                input_error=t("rental_photo_invalid", form["language"]),
            )
            return
        updated = {
            **form, "step": "owned_photo_review", "owned_photo_notice": None,
            "photo_input": {"file_id": source.file_id, "mime_type": mime_type, "message_id": message.message_id},
        }
        await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)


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
        if form.get("direct_search") and form["step"] == "job_results":
            return True
        if form["step"] == marketplace_job_application_ui.CHAT:
            return bool(form.get("app_chat_ready"))
        if form["step"] == marketplace_job_application_ui.APPLY_TEXT:
            return True
        return form["step"] in (
            "country", "city", "budget", *PUBLICATION_TEXT_NEXT, *OWNED_TEXT_STEPS,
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
        if form.get("direct_search") and form["step"] == "job_results":
            form = {**form, "step": "job_search_title"}
        if form["step"] in marketplace_jobs.TEXT_STEPS:
            updated = marketplace_jobs.accept_text(form, query)
            if updated is None:
                await render(
                    message, state, form, snapshot=data, bot=bot, event_update=event_update,
                    input_error=marketplace_jobs.invalid_input_text(form),
                )
                return
            updated = await marketplace_jobs.resolve_job_phrase(
                form, updated, query, app=bot_application, bot=bot, event_update=event_update,
            )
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
        if step == "budget":
            try:
                budget = display_rental_amount(query.replace(",", "."))
            except ValueError:
                await message.answer(t("marketplace_budget_input", form["language"]))
                return
            await render(
                message, state, {**form, "step": "results", "max_monthly_eur": budget, "pages": [None]},
                snapshot=data, bot=bot, event_update=event_update,
            )
            return
        if step in (*OWNED_TEXT_STEPS, *PUBLICATION_TEXT_NEXT):
            name = step.split("_", 1)[1]
            _, limit = RENTAL_TEXT_FIELDS[name]
            if not query or len(query) > limit or "\x00" in query:
                await message.answer(t("rental_pub_" + name, form["language"]))
                return
            try:
                updated = (
                    apply_publication_text(form, query) if step in PUBLICATION_TEXT_NEXT
                    else edit_owned_draft(form, **rental_text_values(name, query))
                )
            except ValueError:
                prompt = "marketplace_structured_price_prompt" if name == "price" else "rental_pub_" + name
                await message.answer(t(prompt, form["language"]))
                return
            await render(message, state, updated, snapshot=data, bot=bot, event_update=event_update)
            return
        if len(query) > 100:
            await message.answer(t("rental_query_length", form["language"]))
            return
        if form.get("publication_origin") and step in ("country", "city"):
            country_query, separator, city_query = (part.strip() for part in query.partition(","))
            if separator and country_query and city_query:
                try:
                    countries = await load_places(
                        bot=bot, event_update=event_update, country_id=None, q=country_query, cursor=None,
                        language=form["language"],
                    )
                except (ConstructionApiClientError, TelegramAuthenticationError):
                    await message.answer(t("rental_load_failed", form["language"]))
                    return
                form = {**form, "city": None, "publication_default_city": None}
                if len(countries.data) == 1 and countries.meta.next_cursor is None:
                    form.update(
                        step="city", country=countries.data[0].model_dump(mode="json"), publication_city_query=None,
                    )
                    query = city_query
                else:
                    form.update(step="country", country=None, publication_city_query=city_query)
                    query = country_query
        await render(
            message, state, {**form, "query": query or None, "pages": [None]},
            snapshot=data, bot=bot, event_update=event_update,
        )

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_VACANCY_SEARCH_MODES_V1

# MARKETPLACE_RENTAL_EMPTY_RESULTS_V1

# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1

# MARKETPLACE_JOB_CITY_PHRASE_V1

# MARKETPLACE_STALE_SEARCH_RECOVERY_V1

# MARKETPLACE_RENTAL_BUDGET_TELEGRAM_V1

# MARKETPLACE_JOB_REMOTE_GEOGRAPHY_TELEGRAM_V1

# MARKETPLACE_RENTAL_SECONDARY_FILTERS_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

# MARKETPLACE_RENTAL_PUBLIC_PRICE_V1

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_DISPLAY_V1

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_UPLOAD_V1

# MARKETPLACE_JOB_SCHEDULE_TELEGRAM_V1

# MARKETPLACE_JOB_SALARY_FILTER_TELEGRAM_V1

# MARKETPLACE_RENTAL_CARD_LANGUAGE_V1

# MARKETPLACE_JOB_SCHEDULE_CHOICE_TELEGRAM_V1

# MARKETPLACE_SEARCH_RESULTS_HEADER_V1

# MARKETPLACE_RENTAL_PUBLISH_LOCALE_V1

# IZI_PRO_RENTAL_CITY_AND_VACANCY_PREVIEW_V1

# MARKETPLACE_VACANCY_HEADER_FILTERS_V1
