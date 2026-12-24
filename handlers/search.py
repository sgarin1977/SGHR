from base64 import b64decode, urlsafe_b64encode
from dataclasses import replace
import logging
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, UUID, uuid5
from aiogram import F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from database.session import get_session
from handlers.cabinet_orders import with_dialog_order
from handlers.start import (
    MARKETPLACE_SEARCH_HISTORY, main_menu_transition_lock, replace_main_menu_message, send_global_main_menu,
)
from services.contact_chat import (
    ContactChatError,
    ContactChatMessageReplay,
    ContactChatThreadNotFoundError,
)
from database.repositories.search import PublishedSpecialistService
from services.geo_search import SpecialistPublicCard
from services.specialist_service_delivery import ServiceDelivery, read_service_delivery
from services.geo_service import GeoServiceError
from services.moderation import ModerationError
from services.rate_limit import RateLimitError
from services.specialist import SpecialistRegistrationError
from ui.texts import service_formats_text, t
from utils.telegram_cleanup import (
    delete_telegram_messages,
    edit_or_replace_menu_message,
    edit_or_replace_tracked_menu_message,
    replace_callback_menu_message,
    send_telegram_attachment,
    split_telegram_text,
)
from services.reviews import ReviewServiceError
from services.portfolio import PortfolioServiceError
from services.translation import translate_public_profile_description

from services.user_dialogs import (
    UserDialogsAccessError,
    UserDialogsSelectionError,
    UserDialogsService,
    UserDialogsThreadError,
)
from services.user_complaints import (
    UserComplaintsAccessError,
    UserComplaintsSelectionError,
    UserComplaintsService,
)
from services.user_settings import (
    UserSettingsNotFoundError,
    UserSettingsService,
)
from services.user_search import (
    UserSearchAccessError,
    UserSearchQueryError,
    UserSearchSelectionError,
    UserSearchService,
)
from services.user_favorites import (
    UserFavoritesAccessError,
    UserFavoritesService,
)
from services.user_search_portfolio import (
    UserSearchPortfolioAccessError,
    UserSearchPortfolioSelectionError,
    UserSearchPortfolioService,
)
from services.user_search_reviews import (
    UserSearchReviewsAccessError,
    UserSearchReviewsSelectionError,
    UserSearchReviewsService,
)
from services.user_search_location import (
    UserSearchLocationError,
    UserSearchLocationService,
)
search_router = Router()
logger = logging.getLogger(__name__)

PER_PAGE = 5
DEFAULT_RADIUS_KM = 25
CATEGORY_PAGE_SIZE = 8
PUBLIC_REVIEW_PAGE_SIZE = 5

class SpecialistSearchFSM(StatesGroup):
    choosing_category = State()
    choosing_profession = State()
    choosing_quick_task = State()
    entering_text_query = State()
    entering_location_query = State()
    choosing_geo_place = State()
    waiting_geo = State()
    choosing_filters = State()
    viewing_results = State()
    viewing_history = State()
    entering_thread_message = State()
    entering_report_comment = State()
    confirming_report = State()
    choosing_review_rating = State()
    entering_review_text = State()

def normalize_language(language: str | None) -> str:
    return (
        language
        if language in {
            "ru",
            "en",
            "pt",
            "uk",
            "pl",
            "de",
            "nl",
        }
        else "ru"
    )

async def get_interface_language(
    telegram_id: int | str,
    fallback_language: str | None,
) -> str:
    language = normalize_language(
        fallback_language
    )

    try:
        async with get_session() as session:
            context = await (
                UserSettingsService(
                    session
                ).get_context(
                    platform_user_id=(
                        telegram_id
                    ),
                )
            )
    except UserSettingsNotFoundError:
        return language

    return normalize_language(
        context.interface_language
    )

async def get_search_language(
    state: FSMContext,
    event: CallbackQuery | Message,
) -> str:
    data = await state.get_data()
    stored_language = data.get(
        "user_language"
    )

    if stored_language in {
        "ru",
        "en",
        "pt",
        "uk",
        "pl",
        "de",
        "nl",
    }:
        return stored_language

    fallback_language = (
        event.from_user.language_code
        if event.from_user
        else None
    )
    telegram_id = (
        event.from_user.id
        if event.from_user
        else None
    )

    if telegram_id is None:
        return normalize_language(
            fallback_language
        )

    language = await get_interface_language(
        telegram_id,
        fallback_language,
    )
    await state.update_data(
        user_language=language
    )
    return language


def item_name(item, language: str = "ru") -> str:
    localized = getattr(item, f"name_{language}", None)
    return localized or getattr(item, "name_ru", None) or getattr(item, "name", None) or str(item.id)


def work_format_label(value: str | None, language: str) -> str:
    labels = {
        None: t("search_filter_any", language),
        "at_client": t("search_work_at_client", language),
        "at_specialist": t("search_work_at_specialist", language),
        "remote": t("search_work_remote", language),
        "mixed": t("search_work_mixed", language),
    }
    return labels.get(value, value or t("search_filter_any", language))


def language_filter_label(
    value: str | None,
    language: str,
) -> str:
    labels = {
        None: t(
            "search_filter_any",
            language,
        ),
        "ru": t(
            "search_language_ru",
            language,
        ),
        "en": t(
            "search_language_en",
            language,
        ),
        "pt": t(
            "search_language_pt",
            language,
        ),
        "uk": t(
            "search_language_uk",
            language,
        ),
        "pl": t(
            "search_language_pl",
            language,
        ),
        "de": t(
            "search_language_de",
            language,
        ),
        "nl": t(
            "search_language_nl",
            language,
        ),
    }

    return labels.get(
        value,
        value
        or t(
            "search_filter_any",
            language,
        ),
    )

def sort_label(value: str | None, language: str) -> str:
    labels = {
        "distance": t("search_sort_distance", language),
        "relevance": t("search_sort_relevance", language),
    }
    return labels.get(value or "distance", value or "distance")


# MARKETPLACE_SPECIALIST_GEO_02
SEARCH_GEO_PAGE_SIZE = 4


def geo_candidate_label(candidate: dict) -> str:
    name = candidate.get("name") or candidate.get("display_name") or "-"
    country = candidate.get("country_name") or candidate.get("country_code")
    return ", ".join(dict.fromkeys(part for part in (name, candidate.get("region_name"), country) if part))


def dedupe_geo_candidate_states(candidates: list[dict], limit: int = 8) -> list[dict]:
    unique_candidates = []
    seen = set()

    for candidate in candidates:
        name = str(candidate.get("name") or "").strip().lower()
        country_code = str(candidate.get("country_code") or "").strip().upper()
        country_name = str(candidate.get("country_name") or "").strip().lower()
        region = str(candidate.get("region_name") or "").strip().casefold()
        display_name = str(candidate.get("display_name") or "").strip().lower()

        human_key = (
            name,
            country_code or country_name,
            region,
        )

        fallback_key = (display_name,)

        dedupe_key = human_key if name else fallback_key

        if dedupe_key in seen:
            continue

        seen.add(dedupe_key)
        unique_candidates.append(candidate)

        if len(unique_candidates) >= limit:
            break

    return unique_candidates

async def show_callback_message(
    callback: CallbackQuery,
    text: str,
    reply_markup: (
        InlineKeyboardMarkup | None
    ) = None,
) -> Message:
    return await edit_or_replace_menu_message(
        callback=callback,
        text=text,
        reply_markup=reply_markup,
    )

# MARKETPLACE_SPECIALIST_NAV_01
SEARCH_INDEX_STATES = {
    "search_category": SpecialistSearchFSM.choosing_category.state,
    "search_categories_page": SpecialistSearchFSM.choosing_category.state,
    "search_profession": SpecialistSearchFSM.choosing_profession.state,
    "search_profession_toggle": SpecialistSearchFSM.choosing_profession.state,
    "search_professions_page": SpecialistSearchFSM.choosing_profession.state,
    "search_quick_task": SpecialistSearchFSM.choosing_quick_task.state,
    "search_geo_place": SpecialistSearchFSM.choosing_geo_place.state,
    "search_geo_use_point": SpecialistSearchFSM.choosing_geo_place.state,
    "search_history_repeat": SpecialistSearchFSM.viewing_history.state,
}
SEARCH_RESULT_ACTIONS = ("search_result:", "search_result_contact:", "search_result_favorite:", "search_result_report:")
SEARCH_FILTER_VALUES = ("search_radius:", "search_work:", "search_lang:", "search_availability:",
                        "search_verified:", "search_rating:", "search_sort:")
SEARCH_MENU_ACTIONS = {
    "search_filter_location", "search_location_city", "search_location_geo", "search_location_without",
    "search_geo_retry", "search_geo_other", "search_professions_select_all", "search_professions_reset",
    "search_history_resume", "search_location_back_to_start",
}


def result_service_title(data: dict, callback: CallbackQuery) -> str | None:
    message_id = getattr(getattr(callback, "message", None), "message_id", None)
    if message_id in (data.get("last_search_result_message_ids") or ()):
        return data.get("result_service_title_query")
    return None


def tracked_result_callback(value: str) -> bool:
    return value.startswith(SEARCH_RESULT_ACTIONS) or value.startswith("search_results_page:")


async def guard_search_navigation(handler, callback, context):
    value = callback.data or ""
    index_state = SEARCH_INDEX_STATES.get(value.partition(":")[0])
    if not (index_state or tracked_result_callback(value) or value in SEARCH_MENU_ACTIONS or value.startswith(SEARCH_FILTER_VALUES)):
        return await handler(callback, context)

    state = context.get("state")
    data = await state.get_data() if state else {}
    current = await state.get_state() if state else None
    message = callback.message
    message_id = message.message_id if message is not None else None
    active_search = bool(current and current.startswith("SpecialistSearchFSM:"))
    live_menu = message_id is not None and message_id == data.get("last_menu_message_id")
    live_result = message_id is not None and message_id in (data.get("last_search_result_message_ids") or [])
    if value.startswith(SEARCH_RESULT_ACTIONS):
        favorite_contact = value.startswith("search_result_contact:") and message_id in (
            data.get("cabinet_favorite_message_ids") or ()
        )
        allowed = (current == SpecialistSearchFSM.viewing_results.state and live_result) or favorite_contact
    elif value.startswith("search_results_page:"):
        allowed = active_search and (live_menu or live_result) and data.get("results_page") is not None
    elif value in {"search_filter_location", "search_location_without"}:
        allowed = active_search and (live_menu or live_result)
    else:
        allowed = active_search and live_menu and (not index_state or current == index_state)

    if allowed:
        return await handler(callback, context)

    language = normalize_language(data.get("user_language") or callback.from_user.language_code)
    await show_stale_search_action(callback, language)
    return None


async def show_stale_search_action(callback: CallbackQuery, language: str, *, replace_keyboard: bool = True):
    await callback.answer(t("marketplace_use_recovery_button", language))
    message = callback.message
    if replace_keyboard and isinstance(message, Message) and message.chat.type == "private":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t("search_open_current_screen", language), callback_data="search_recover"),
        ]])
        try:
            await message.edit_reply_markup(reply_markup=keyboard)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            if "message is not modified" not in str(exc).lower():
                await message.answer(t("marketplace_use_recovery_button", language), reply_markup=keyboard)


search_router.callback_query.middleware(guard_search_navigation)


@search_router.callback_query(F.data == "search_recover")
async def recover_search_screen(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return
    current = await state.get_state()
    data = await state.get_data()
    if current == SpecialistSearchFSM.viewing_results.state and data.get("results_page") is not None:
        await render_results(event=callback, state=state, page=int(data["results_page"]))
    elif current in {
        SpecialistSearchFSM.choosing_filters.state, SpecialistSearchFSM.choosing_category.state,
        SpecialistSearchFSM.choosing_profession.state, SpecialistSearchFSM.entering_location_query.state,
        SpecialistSearchFSM.choosing_geo_place.state, SpecialistSearchFSM.waiting_geo.state,
    }:
        if current == SpecialistSearchFSM.waiting_geo.state:
            await callback.answer()
            language = await get_search_language(state, callback)
            await replace_search_gps_prompt(
                callback.message, state,
                text=t("search_location_prompt", language),
                keyboard=search_location_keyboard(language, from_search_start=bool(data.get("search_location_from_start"))),
                delete_input=False,
            )
            await state.set_state(SpecialistSearchFSM.choosing_filters)
        else:
            await show_filters(callback, state)
    else:
        await resume_last_search(callback, state, open_start_if_missing=True)


async def show_tracked_search_menu(callback, state, text, keyboard):
    menu = await show_callback_message(callback, text, keyboard)
    await state.update_data(last_menu_message_id=menu.message_id)
    return menu


async def collapse_search_results_to_callback_message(
    *,
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    data = await state.get_data()
    current_message_id = (
        callback.message.message_id
    )

    stale_message_ids = [
        int(message_id)
        for message_id in (
            data.get(
                "last_search_result_message_ids"
            )
            or []
        )
        if (
            message_id
            and int(message_id)
            != current_message_id
        )
    ]

    await delete_telegram_messages(
        bot=callback.bot,
        chat_id=callback.message.chat.id,
        message_ids=stale_message_ids,
        clear_keyboard_on_failure=True,
    )

    await state.update_data(
        last_search_result_message_ids=[],
        last_menu_message_id=current_message_id,
    )



async def get_requester_context(
    platform_user_id: int | str,
) -> tuple[
    UUID | None,
    UUID | None,
]:
    try:
        async with get_session() as session:
            context = await (
                UserSettingsService(
                    session
                ).get_context(
                    platform_user_id=(
                        platform_user_id
                    ),
                )
            )
    except UserSettingsNotFoundError:
        return None, None

    return (
        context.user_id,
        context.tenant_id,
    )

async def store_post_auth_action(
    *,
    callback: CallbackQuery,
    state: FSMContext,
    action: str,
    language: str,
):
    await state.update_data(
        post_auth_action=action
    )

    menu_message = await show_callback_message(
        callback,
        t(
            "auth_required_start",
            language,
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

    await callback.answer()

async def resume_public_portfolio_after_auth(
    *,
    message: Message,
    state: FSMContext,
    language: str,
    tenant_id: UUID,
    user_id: UUID,
    specialist_id: str,
) -> None:
    data = await state.get_data()
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )
    results_page = int(
        data.get("results_page") or 0
    )

    try:
        async with get_session() as session:
            portfolio_page = await (
                UserSearchPortfolioService(
                    session
                ).open_portfolio(
                    platform_user_id=(
                        message.from_user.id
                    ),
                    specialist_id=(
                        specialist_id
                    ),
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                    page=0,
                )
            )

        language = (
            portfolio_page.actor.language
        )
        items = list(
            portfolio_page.items
        )
    except (
        PortfolioServiceError,
        UserSearchPortfolioAccessError,
        UserSearchPortfolioSelectionError,
        ValueError,
    ) as exc:
        logger.warning(
            "post_auth_public_portfolio_failed "
            "specialist_id=%s error=%s",
            specialist_id,
            exc,
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "public_portfolio_load_error",
                    language,
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_back",
                                    language,
                                ),
                                callback_data=(
                                    f"search_results_page:"
                                    f"{results_page}"
                                ),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_menu",
                                    language,
                                ),
                                callback_data="search_menu",
                            )
                        ],
                    ]
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=menu_message_id,
        )
        return

    if not items:
        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "public_portfolio_empty",
                    language,
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_back",
                                    language,
                                ),
                                callback_data=(
                                    f"search_result_back_to_card:"
                                    f"{results_page}"
                                ),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_menu",
                                    language,
                                ),
                                callback_data="search_menu",
                            )
                        ],
                    ]
                ),
            )
        )

        await state.set_state(
            SpecialistSearchFSM.viewing_results
        )
        await state.update_data(
            public_portfolio_page=0,
            public_portfolio_item_ids=[],
            last_menu_message_id=menu_message_id,
        )
        return

    view = items[0]

    keyboard = public_portfolio_keyboard(
        signed_url=view.signed_url,
        language=language,
        page=0,
        has_previous=False,
        has_next=len(items) > 1,
        results_page=results_page,
    )
    caption = public_portfolio_caption(
        view,
        language,
    )

    stale_message_ids = [
        int(message_id)
        for message_id in (
            data.get(
                "last_search_result_message_ids"
            )
            or []
        )
        if (
            message_id
            and str(message_id)
            != str(
                data.get("last_menu_message_id")
            )
        )
    ]

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=stale_message_ids,
    )

    menu_message_id: int

    if view.storage_object.file_type == "photo":
        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                data.get("last_menu_message_id")
            ],
        )

        try:
            portfolio_message = (
                await message.bot.send_photo(
                    chat_id=message.chat.id,
                    photo=view.signed_url,
                    caption=caption,
                    reply_markup=keyboard,
                )
            )
            menu_message_id = (
                portfolio_message.message_id
            )
        except Exception as exc:
            logger.warning(
                "post_auth_portfolio_photo_send_failed "
                "item_id=%s error=%s",
                view.item.id,
                exc,
            )
            menu_message_id = (
                await edit_or_replace_tracked_menu_message(
                    message=message,
                    menu_message_id=None,
                    text=caption,
                    reply_markup=keyboard,
                )
            )
    else:
        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=caption,
                reply_markup=keyboard,
            )
        )

    await state.set_state(
        SpecialistSearchFSM.viewing_results
    )
    await state.update_data(
        public_portfolio_page=0,
        public_portfolio_item_ids=[
            str(item.item.id)
            for item in items
        ],
        pending_report_target_type=(
            "portfolio_item"
        ),
        pending_report_target_id=str(
            view.item.id
        ),
        last_search_result_message_ids=[],
        last_menu_message_id=menu_message_id,
    )



async def resume_public_reviews_after_auth(
    *,
    message: Message,
    state: FSMContext,
    language: str,
    tenant_id: UUID,
    user_id: UUID,
    specialist_id: str,
) -> None:
    data = await state.get_data()
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )
    results_page = int(
        data.get("results_page") or 0
    )

    try:
        async with get_session() as session:
            reviews_result = await (
                UserSearchReviewsService(
                    session
                ).open_reviews(
                    platform_user_id=(
                        message.from_user.id
                    ),
                    specialist_id=specialist_id,
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                    page=0,
                    page_size=(
                        PUBLIC_REVIEW_PAGE_SIZE
                    ),
                )
            )

        review_page = (
            reviews_result.review_page
        )
        language = (
            reviews_result.actor.language
        )
    except (
        ReviewServiceError,
        UserSearchReviewsAccessError,
        UserSearchReviewsSelectionError,
        ValueError,
    ) as exc:
        logger.warning(
            "post_auth_public_reviews_failed "
            "specialist_id=%s error=%s",
            specialist_id,
            exc,
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "public_reviews_load_error",
                    language,
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_back",
                                    language,
                                ),
                                callback_data=(
                                    f"search_results_page:"
                                    f"{results_page}"
                                ),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_menu",
                                    language,
                                ),
                                callback_data="search_menu",
                            )
                        ],
                    ]
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=menu_message_id,
        )
        return

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=[
            int(message_id)
            for message_id in (
                data.get(
                    "last_search_result_message_ids"
                )
                or []
            )
            if (
                message_id
                and str(message_id)
                != str(
                    data.get("last_menu_message_id")
                )
            )
        ],
    )

    await state.update_data(
        public_reviews_page=review_page.page,
        public_review_ids=[
            str(review.id)
            for review in review_page.reviews
        ],
        last_search_result_message_ids=[],
    )

    menu_message_id = (
        await edit_or_replace_tracked_menu_message(
            message=message,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=format_public_reviews(
                review_page,
                language,
            ),
            reply_markup=public_reviews_keyboard(
                language=language,
                page=review_page.page,
                has_previous=(
                    review_page.has_previous
                ),
                has_next=review_page.has_next,
                reviews_count=len(
                    review_page.reviews
                ),
                results_page=results_page,
            ),
        )
    )

    await state.set_state(
        SpecialistSearchFSM.viewing_results
    )
    await state.update_data(
        last_menu_message_id=menu_message_id,
    )



async def resume_post_auth_action(
    *,
    message: Message,
    state: FSMContext,
    language: str,
) -> bool:
    data = await state.get_data()
    action = data.get("post_auth_action")
    specialist_id = data.get(
        "selected_specialist_id"
    )
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )
    profession_id = data.get("selected_profession_id")
    if not profession_id and not professional_cabinet_id:
        profession_id = data.get("profession_id")
    service_title_query = data.get("selected_service_title_query")

    if not action or not specialist_id:
        return False

    if (
        action == "favorite"
        and not professional_cabinet_id
    ):
        return False

    try:
        async with get_session() as session:
            actor_context = await (
                UserSettingsService(
                    session
                ).get_context(
                    platform_user_id=(
                        message.from_user.id
                    ),
                )
            )
    except UserSettingsNotFoundError:
        return False

    user_id = actor_context.user_id
    tenant_id = actor_context.tenant_id
    language = (
        actor_context.interface_language
    )

    await state.update_data(post_auth_action=None)

    if action == "contact":
        try:
            async with get_session() as session:
                contact_action = await (
                    UserDialogsService(
                        session
                    ).open_contact(
                        platform_user_id=(
                            message.from_user.id
                        ),
                        specialist_id=(
                            specialist_id
                        ),
                        profession_id=(
                            profession_id
                        ),
                        original_language=(
                            language
                        ),
                        professional_cabinet_id=professional_cabinet_id,
                        **({"service_title_query": service_title_query} if service_title_query else {}),
                    )
                )

            chat = contact_action.chat
            user_id = (
                contact_action.actor.user_id
            )

        except (
            ContactChatError,
            UserDialogsAccessError,
            UserDialogsSelectionError,
            ValueError,
        ) as exc:
            logger.warning(
                "post_auth_contact_chat_open_failed "
                "telegram_id=%s specialist_id=%s "
                "error=%s",
                message.from_user.id,
                specialist_id,
                exc,
            )

            menu_message_id = (
                await edit_or_replace_tracked_menu_message(
                    message=message,
                    menu_message_id=data.get(
                        "last_menu_message_id"
                    ),
                    text=t(
                        "contact_chat_error",
                        language,
                    ),
                    reply_markup=search_start_keyboard(
                        language
                    ),
                )
            )

            await state.update_data(
                last_menu_message_id=menu_message_id
            )
            return True

        await state.update_data(
            active_contact_request_id=str(
                chat.contact_request_id
            ),
            active_thread_id=str(chat.thread_id),
            notification_thread_id=None,
            active_thread_role="client",
            pending_contact_message=None,
        )
        await state.set_state(
            SpecialistSearchFSM.entering_thread_message,
        )

        messages_to_delete = [
            data.get("last_menu_message_id"),
            *(
                data.get(
                    "last_search_result_message_ids"
                )
                or []
            ),
        ]

        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                int(message_id)
                for message_id in messages_to_delete
                if message_id
            ],
        )

        await state.update_data(
            last_menu_message_id=None,
            last_search_result_message_ids=[],
        )

        await show_client_contact_chat(
            message=message,
            state=state,
            thread_id=str(chat.thread_id),
            user_id=user_id,
            language=language,
        )
        return True
    if action == "favorite":
        try:
            async with get_session() as session:
                favorite_action = await (
                    UserFavoritesService(
                        session
                    ).toggle_favorite(
                        platform_user_id=(
                            message.from_user.id
                        ),
                        professional_cabinet_id=(
                            professional_cabinet_id
                        ),
                    )
                )

            is_saved = bool(
                favorite_action.result
            )
            text_key = (
                "favorite_saved"
                if is_saved
                else "favorite_removed"
            )
            result_text = t(
                text_key,
                language,
            )
        except Exception:
            logger.exception(
                "post_auth_favorite_toggle_failed "
                "telegram_id=%s "
                "professional_cabinet_id=%s",
                message.from_user.id,
                professional_cabinet_id,
            )
            result_text = t(
                "favorite_action_error",
                language,
            )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=result_text,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_back_to_filters_btn",
                                    language,
                                ),
                                callback_data="search_filters",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_menu",
                                    language,
                                ),
                                callback_data="search_menu",
                            )
                        ],
                    ]
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=menu_message_id
        )
        return True

    if action == "report":
        await state.set_state(
            SpecialistSearchFSM.viewing_results
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "complaint_reason_prompt",
                    language,
                ),
                reply_markup=complaint_reason_keyboard(
                    language
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=menu_message_id
        )
        return True
    if action == "portfolio":
        await resume_public_portfolio_after_auth(
            message=message,
            state=state,
            language=language,
            tenant_id=tenant_id,
            user_id=user_id,
            specialist_id=specialist_id,
        )
        return True
    if action == "reviews":
        await resume_public_reviews_after_auth(
            message=message,
            state=state,
            language=language,
            tenant_id=tenant_id,
            user_id=user_id,
            specialist_id=specialist_id,
        )
        return True
    return False

def callback_index(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":", 1)[1])
    except (IndexError, TypeError, ValueError):
        return None

async def load_search_profession_options(
    *,
    category_id: UUID | str | None,
    language: str,
):
    async with get_session() as session:
        action = await UserSearchService(
            session
        ).list_professions(
            platform_user_id=None,
            category_id=category_id,
            fallback_language=language,
            limit=100,
        )

    return action.result

def telegram_message_identity(bot_id: int | None, chat_id: int, message_id: int) -> UUID | None:
    if not all(type(value) is int and value > 0 for value in (bot_id, chat_id, message_id)):
        return None
    return uuid5(NAMESPACE_URL, f"sghr:telegram:message:{bot_id}:{chat_id}:{message_id}")


def telegram_chat_id(platform_user_id: str | int | None) -> int | None:
    if platform_user_id is None:
        return None

    try:
        return int(str(platform_user_id).strip())
    except (TypeError, ValueError):
        return None

def paged_keyboard(
    *,
    items,
    item_prefix: str,
    page_prefix: str,
    page: int,
    language: str,
    back_callback: str = "search_filters",
    back_text_key: str = "search_back_to_filters_btn",
    page_size: int = PER_PAGE,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
    selected_item_id: str | None = None,
) -> InlineKeyboardMarkup:
    start = page * page_size
    end = start + page_size

    rows = []
    for index, item in enumerate(
        items[start:end],
        start=start,
    ):
        item_id = str(item.id)
        marker = (
            "✓ "
            if item_id == selected_item_id
            else ""
        )

        rows.append(
            [
                InlineKeyboardButton(
                    text=(
                        f"{marker}"
                        f"{item_name(item, language)}"
                    ),
                    callback_data=f"{item_prefix}:{index}",
                )
            ]
        )

    nav = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text=t(
                    "search_previous_categories",
                    language,
                ),
                callback_data=(
                    f"{page_prefix}:{page - 1}"
                ),
            )
        )
    if end < len(items):
        nav.append(
            InlineKeyboardButton(
                text=t(
                    "search_more_categories",
                    language,
                ),
                callback_data=(
                    f"{page_prefix}:{page + 1}"
                ),
            )
        )
    if nav:
        rows.append(nav)

    if extra_rows:
        rows.extend(extra_rows)

    rows.append(
        [
            InlineKeyboardButton(
                text=t(back_text_key, language),
                callback_data=back_callback,
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")])

    return InlineKeyboardMarkup(inline_keyboard=rows)

def category_selection_text(
    language: str,
    selected_names: list[str],
) -> str:
    screen_text = t(
        "search_choose_category",
        language,
    )

    if not selected_names:
        return screen_text

    selected_count_text = t(
        "search_selected_professions_count",
        language,
    ).format(
        count=len(selected_names),
    )

    return (
        f"{screen_text}\n\n"
        f"{selected_count_text}\n"
        f"{', '.join(selected_names)}"
    )


def category_selection_rows(
    language: str,
    selected_ids: list[str],
) -> list[list[InlineKeyboardButton]] | None:
    if not selected_ids:
        return None

    return [
        [
            InlineKeyboardButton(
                text=t(
                    "search_show_specialists_btn",
                    language,
                ),
                callback_data="search_professions_apply",
            )
        ]
    ]

def profession_keyboard(
    *,
    professions,
    page: int,
    language: str,
    selected_ids: set[str] | None = None,
    show_filters_back: bool = False,
    multiple: bool = False,
) -> InlineKeyboardMarkup:
    selected_ids = selected_ids or set()
    page_size = PER_PAGE
    start = page * page_size
    end = start + page_size

    rows = []
    if multiple:
        rows.append([InlineKeyboardButton(
            text=t("search_select_page_professions", language), callback_data="search_professions_select_all",
        )])

    for index, profession in enumerate(professions[start:end], start=start):
        profession_id = str(profession.id)
        label = item_name(profession, language)
        if multiple:
            marker = "☑" if profession_id in selected_ids else "☐"
            label = f"{marker} {label}"
        prefix = "search_profession_toggle" if multiple else "search_profession"
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"{prefix}:{index}",
                )
            ]
        )

    nav = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text=t(
                    "search_previous_professions",
                    language,
                ),
                callback_data=(
                    f"search_professions_page:{page - 1}"
                ),
            )
        )
    if end < len(professions):
        nav.append(
            InlineKeyboardButton(
                text=t(
                    "search_more_professions",
                    language,
                ),
                callback_data=(
                    f"search_professions_page:{page + 1}"
                ),
            )
        )
    if nav:
        rows.append(nav)

    if multiple:
        rows.extend([
            [InlineKeyboardButton(text=t("search_reset_directions_btn", language), callback_data="search_professions_reset")],
            [InlineKeyboardButton(text=t("search_show_specialists_btn", language), callback_data="search_professions_apply")],
        ])
    else:
        rows.append([InlineKeyboardButton(text=t("search_write_query_btn", language), callback_data="SEARCH_AI")])
    rows.append(
        [
            InlineKeyboardButton(
                text=t(
                    "search_back_to_categories_btn",
                    language,
                ),
                callback_data="search_filter_category",
            )
        ]
    )
    if show_filters_back:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(
                        "search_back_to_filters_btn",
                        language,
                    ),
                    callback_data="search_filters",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=t(
                    "search_menu",
                    language,
                ),
                callback_data="search_menu",
            )
        ]
    )

    return InlineKeyboardMarkup(
        inline_keyboard=rows,
    )

def profession_selection_text(
    language: str,
    selected_ids: list[str] | set[str] | None,
) -> str:
    selected_count = len(selected_ids or [])

    return (
        f"{t('search_choose_profession', language)}\n\n"
        f"{t('search_selected_professions_count', language).format(count=selected_count)}"
    )

def result_card_keyboard(
    index: int,
    language: str,
    *,
    is_saved: bool = False,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(
                        "search_result_details_btn",
                        language,
                    ),
                    callback_data=(
                        f"search_result:{index}"
                    ),
                ),
                InlineKeyboardButton(
                    text=t(
                        "search_result_message_btn",
                        language,
                    ),
                    callback_data=(
                        f"search_result_contact:"
                        f"{index}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        (
                            "search_result_saved_btn"
                            if is_saved
                            else "search_result_save_btn"
                        ),
                        language,
                    ),
                    callback_data=(
                        f"search_result_favorite:"
                        f"{index}"
                    ),
                )
            ],
        ]
    )

def results_navigation_keyboard(
    page: int,
    has_next: bool,
    language: str,
) -> InlineKeyboardMarkup:
    rows = []
    if page > 0:
        rows.append([InlineKeyboardButton(
            text=t("search_previous_specialists", language), callback_data=f"search_results_page:{page - 1}",
        )])

    if has_next:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("search_next_specialists", language),
                    callback_data=f"search_results_page:{page + 1}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_filters_btn", language),
                callback_data="search_filters",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_menu", language),
                callback_data="search_menu",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)

# MARKETPLACE_SPECIALIST_SRCH_02_CARD
def specialist_card_action(action: str, cabinet_id: UUID | None) -> str:
    return f"{action}:{cabinet_id.hex}" if cabinet_id is not None else action


async def allow_specialist_card_action(callback: CallbackQuery, data: dict, action: str) -> bool:
    current_message_id = getattr(callback.message, "message_id", None)
    live_menu = current_message_id is not None and current_message_id == data.get("last_menu_message_id")
    cabinet_id = data.get("selected_professional_cabinet_id")
    try:
        current_cabinet = UUID(str(cabinet_id)) if cabinet_id else None
    except ValueError:
        current_cabinet = None

    if live_menu and current_cabinet and callback.data == specialist_card_action(action, current_cabinet):
        return True

    language = normalize_language(data.get("user_language") or callback.from_user.language_code)
    await show_stale_search_action(callback, language, replace_keyboard=not live_menu)
    return False


def card_keyboard(
    language: str, results_page: int = 0, *, is_saved: bool = False,
    has_portfolio: bool = False, favorites_page: int | None = None,
    translation_button: InlineKeyboardButton | None = None,
    linked_card: bool = False,
    professional_cabinet_id: UUID | None = None,
) -> InlineKeyboardMarkup:
    bookmark_key = "search_result_saved_btn" if is_saved else "search_result_save_btn"
    bookmark_callback = "search_favorite_pending"
    back_callback = f"search_results_page:{results_page}"
    menu_callback = "search_menu"
    if favorites_page is not None and is_saved:
        bookmark_key = "favorite_remove_btn"
        bookmark_callback = "CAB_FAV_REMOVE"
    if favorites_page is not None:
        back_callback = f"CAB_FAVORITES:{favorites_page}"
        menu_callback = "BILL_MENU"
    rows = [[
        InlineKeyboardButton(
            text=t("search_result_message_btn", language),
            callback_data=specialist_card_action("search_contact_pending", professional_cabinet_id),
        ),
    ]]
    if has_portfolio:
        rows.append([InlineKeyboardButton(
            text=t("specialist_profile_portfolio_btn", language), callback_data="search_portfolio_pending",
        )])
    rows.append([InlineKeyboardButton(
        text=t(bookmark_key, language),
        callback_data=specialist_card_action(bookmark_callback, professional_cabinet_id),
    )])
    if translation_button is not None:
        rows.append([translation_button])
    rows.append([InlineKeyboardButton(text=t("search_card_more", language), callback_data="search_card_more")])
    if not linked_card:
        rows.append([InlineKeyboardButton(text=t("search_back", language), callback_data=back_callback)])
    rows.append([InlineKeyboardButton(text=t("search_menu", language), callback_data=menu_callback)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def public_portfolio_caption(view, language: str) -> str:
    is_photo = view.storage_object.file_type == "photo"
    label = t(
        (
            "portfolio_photo_label"
            if is_photo
            else "portfolio_pdf_label"
        ),
        language,
    )

    title = view.item.title or label
    description = (view.item.description or "").strip()

    lines = [
        t("public_portfolio_title", language),
        f"{label}: {title}",
    ]

    if description:
        lines.append(description)

    return "\n".join(lines)


def public_portfolio_keyboard(
    *,
    signed_url: str,
    language: str,
    page: int,
    has_previous: bool,
    has_next: bool,
    results_page: int,
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=t("portfolio_open_button", language),
                url=signed_url,
            )
        ]
    ]

    nav = []
    if has_previous:
        nav.append(
            InlineKeyboardButton(
                text=t("prev_btn", language),
                callback_data=f"search_portfolio_page:{page - 1}",
            )
        )
    if has_next:
        nav.append(
            InlineKeyboardButton(
                text=t("next_btn", language),
                callback_data=f"search_portfolio_page:{page + 1}",
            )
        )
    if nav:
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton(
                text=t("public_portfolio_report_btn", language),
                callback_data="search_portfolio_report",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_back", language),
                callback_data=f"search_result_back_to_card:{results_page}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_menu", language),
                callback_data="search_menu",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)

def format_public_reviews(review_page, language: str) -> str:
    if review_page.reputation and review_page.reputation.review_count:
        score = float(review_page.reputation.score or 0)
        rating_line = t("public_reviews_summary", language).format(
            rating=f"{score:.1f}",
            count=review_page.reputation.review_count,
        )
    else:
        rating_line = t("public_reviews_summary", language).format(
            rating=t("search_no_reviews", language),
            count=0,
        )

    lines = [
        t("public_reviews_title", language),
        rating_line,
        "",
    ]

    if not review_page.reviews:
        lines.append(t("public_reviews_empty", language))
        return "\n".join(lines)

    start_number = review_page.page * review_page.page_size + 1

    for index, review in enumerate(review_page.reviews, start=start_number):
        text = (review.text or "").strip() or t("public_review_without_text", language)
        lines.append(
            t("public_review_item", language).format(
                number=index,
                rating=review.rating,
                text=text,
            )
        )

        if review.specialist_reply:
            lines.append(
                t("public_review_specialist_reply", language).format(
                    reply=review.specialist_reply,
                )
            )

        lines.append("")

    return "\n".join(lines).strip()


def public_reviews_keyboard(
    *,
    language: str,
    page: int,
    has_previous: bool,
    has_next: bool,
    reviews_count: int,
    results_page: int,
) -> InlineKeyboardMarkup:
    rows = []

    nav = []
    if has_previous:
        nav.append(
            InlineKeyboardButton(
                text=t("prev_btn", language),
                callback_data=f"search_reviews_page:{page - 1}",
            )
        )
    if has_next:
        nav.append(
            InlineKeyboardButton(
                text=t("next_btn", language),
                callback_data=f"search_reviews_page:{page + 1}",
            )
        )
    if nav:
        rows.append(nav)

    for index in range(reviews_count):
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("public_review_report_btn", language).format(
                        number=index + 1,
                    ),
                    callback_data=f"search_review_report:{index}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_back", language),
                callback_data=f"search_result_back_to_card:{results_page}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_menu", language),
                callback_data="search_menu",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)

async def render_public_portfolio(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    page: int = 0,
) -> None:
    data = await state.get_data()
    language = await get_search_language(state, callback)

    specialist_id = data.get("selected_specialist_id")
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )
    if not specialist_id:
        await callback.answer(t("search_contact_no_specialist", language), show_alert=True)
        return

    try:
        async with get_session() as session:
            portfolio_page = await (
                UserSearchPortfolioService(
                    session
                ).open_portfolio(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    specialist_id=(
                        specialist_id
                    ),
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                    page=page,
                )
            )

        language = (
            portfolio_page.actor.language
        )
        items = list(
            portfolio_page.items
        )
        await callback.answer()

    except UserSearchPortfolioAccessError:
        await store_post_auth_action(
            callback=callback,
            state=state,
            action="portfolio",
            language=language,
        )
        return

    except (
        PortfolioServiceError,
        UserSearchPortfolioSelectionError,
    ) as exc:
        logger.warning(
            "public_portfolio_load_failed "
            "specialist_id=%s error=%s",
            specialist_id,
            exc,
        )
        menu_message = await show_callback_message(
            callback,
            t(
                "public_portfolio_load_error",
                language,
            ),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=t(
                                "search_back",
                                language,
                            ),
                            callback_data=(
                                "search_result_back_to_card:"
                                f"{int(data.get('results_page') or 0)}"
                            ),
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=t(
                                "search_menu",
                                language,
                            ),
                            callback_data="search_menu",
                        )
                    ],
                ]
            ),
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message.message_id
            ),
        )
        return

    if not items:
        await state.update_data(
            public_portfolio_page=0,
            public_portfolio_item_ids=[],
        )
        await show_callback_message(
            callback,
            t("public_portfolio_empty", language),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=t("search_back", language),
                            callback_data=f"search_result_back_to_card:{int(data.get('results_page') or 0)}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=t("search_menu", language),
                            callback_data="search_menu",
                        )
                    ],
                ]
            ),
        )
        return

    normalized_page = (
        portfolio_page.page
    )
    view = portfolio_page.selected

    if view is None:
        return

    await state.update_data(
        public_portfolio_page=normalized_page,
        public_portfolio_item_ids=[str(item.item.id) for item in items],
        pending_report_target_type="portfolio_item",
        pending_report_target_id=str(view.item.id),
    )

    keyboard = public_portfolio_keyboard(
        signed_url=view.signed_url,
        language=language,
        page=normalized_page,
        has_previous=normalized_page > 0,
        has_next=normalized_page + 1 < len(items),
        results_page=int(data.get("results_page") or 0),
    )

    caption = public_portfolio_caption(view, language)

    if view.storage_object.file_type == "photo":
        await delete_telegram_messages(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            message_ids=[
                callback.message.message_id
            ],
        )

        try:
            menu_message = await callback.bot.send_photo(
                chat_id=callback.message.chat.id,
                photo=view.signed_url,
                caption=caption,
                reply_markup=keyboard,
            )
        except Exception as exc:
            logger.warning(
                "public_portfolio_photo_send_failed "
                "item_id=%s error=%s",
                view.item.id,
                exc,
            )
            menu_message = await show_callback_message(
                callback,
                caption,
                keyboard,
            )
    else:
        menu_message = await show_callback_message(
            callback,
            caption,
            keyboard,
        )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

async def store_complaint_target_summary(
    state: FSMContext,
    language: str,
    telegram_id: int | str,
) -> None:
    data = await state.get_data()

    specialist_id = data.get(
        "selected_specialist_id"
    )
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )
    target_type = (
        data.get("pending_report_target_type")
        or "specialist"
    )

    target_labels = {
        "specialist": t(
            "complaint_target_specialist",
            language,
        ),
        "professional_cabinet": t(
            "complaint_target_professional_cabinet",
            language,
        ),
        "review": t(
            "complaint_target_review",
            language,
        ),
        "portfolio_item": t(
            "complaint_target_portfolio",
            language,
        ),
        "thread": t(
            "complaint_target_dialog",
            language,
        ),
        "message": t(
            "complaint_target_message",
            language,
        ),
    }
    target_label = target_labels.get(
        target_type,
        target_type,
    )

    target_name = None

    if (
        target_type
        in {
            "specialist",
            "professional_cabinet",
        }
        and specialist_id
    ):
        try:
            async with get_session() as session:
                card_action = await (
                    UserSearchService(
                        session
                    ).get_selected_card(
                        platform_user_id=(
                            telegram_id
                        ),
                        specialist_id=(
                            specialist_id
                        ),
                        professional_cabinet_id=(
                            professional_cabinet_id
                        ),
                        fallback_language=(
                            language
                        ),
                    )
                )

            card = card_action.result

        except (
            UserSearchAccessError,
            UserSearchSelectionError,
            ValueError,
        ):
            card = None

        if card:
            if (
                target_type
                == "professional_cabinet"
            ):
                target_parts = [
                    part
                    for part in {
                        "display_name": (
                            card.display_name
                        ),
                        "profession_name": (
                            card.profession_name
                        ),
                    }.values()
                    if part
                ]
                target_name = " / ".join(
                    target_parts
                )
            else:
                target_name = (
                    card.display_name
                )

    target_summary = (
        f"{target_label}: {target_name}"
        if target_name
        else target_label
    )

    await state.update_data(
        pending_report_target_summary=(
            target_summary
        ),
    )
def complaint_reason_label(reason: str, language: str) -> str:
    labels = {
        "fake": t("complaint_reason_fake", language),
        "contact": t("complaint_reason_contact", language),
        "abuse": t("complaint_reason_abuse", language),
        "other": t("complaint_reason_other", language),
    }
    return labels.get(reason, reason)


def complaint_draft_text(
    data: dict,
    language: str,
) -> str:
    target_type = (
        data.get(
            "pending_report_target_type"
        )
        or "specialist"
    )

    target_labels = {
        "specialist": t(
            "complaint_target_specialist",
            language,
        ),
        "professional_cabinet": t(
            "complaint_target_professional_cabinet",
            language,
        ),
        "user": t(
            "complaint_target_user",
            language,
        ),
        "review": t(
            "complaint_target_review",
            language,
        ),
        "portfolio_item": t(
            "complaint_target_portfolio",
            language,
        ),
        "thread": t(
            "complaint_target_dialog",
            language,
        ),
        "message": t(
            "complaint_target_message",
            language,
        ),
        "contact_request": t(
            "complaint_target_contact_request",
            language,
        ),
    }

    reason = (
        data.get("pending_report_reason")
        or "-"
    )
    comment = (
        data.get("pending_report_comment")
        or t(
            "complaint_comment_not_set",
            language,
        )
    )

    target_summary = (
        data.get(
            "pending_report_target_summary"
        )
        or target_labels.get(
            target_type,
            target_type.replace(
                "_",
                " ",
            ).title(),
        )
    )

    return t(
        "complaint_draft",
        language,
    ).format(
        target=target_summary,
        reason=complaint_reason_label(
            reason,
            language,
        ),
        comment=comment,
    )
def complaint_draft_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("complaint_add_comment_btn", language),
                    callback_data="search_report_comment",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("complaint_send_btn", language),
                    callback_data="search_report_send",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("complaint_cancel_btn", language),
                    callback_data="search_report_cancel",
                )
            ],
        ]
    )

def complaint_comment_keyboard(
    language: str,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(
                        "complaint_cancel_btn",
                        language,
                    ),
                    callback_data="search_report_cancel",
                )
            ],
        ]
    )

def complaint_reason_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("complaint_reason_fake", language),
                    callback_data="search_report_reason:fake",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("complaint_reason_contact", language),
                    callback_data="search_report_reason:contact",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("complaint_reason_abuse", language),
                    callback_data="search_report_reason:abuse",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("complaint_reason_other", language),
                    callback_data="search_report_reason:other",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back", language),
                    callback_data="search_report_cancel",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )


CONTACT_TRANSLATION_CALLBACK_PREFIXES = {
    "original": "contact_show_original",
    "translation": "contact_show_translation",
}


def build_contact_translation_callback(
    *,
    action: str,
    thread_id: UUID | str,
    role: str,
) -> str:
    prefix = (
        CONTACT_TRANSLATION_CALLBACK_PREFIXES.get(
            action
        )
    )
    role_code = {
        "client": "c",
        "specialist": "s",
    }.get(role.strip().lower())

    if not prefix or not role_code:
        raise ValueError(
            "Invalid contact translation callback."
        )

    normalized_thread_id = str(
        UUID(str(thread_id))
    )
    callback_data = (
        f"{prefix}:{normalized_thread_id}:"
        f"{role_code}"
    )

    if len(callback_data.encode("utf-8")) > 64:
        raise ValueError(
            "Contact translation callback is too long."
        )

    return callback_data


def parse_contact_translation_callback(
    callback_data: str | None,
    *,
    action: str,
) -> tuple[str, str] | None:
    prefix = (
        CONTACT_TRANSLATION_CALLBACK_PREFIXES.get(
            action
        )
    )

    if not prefix or not callback_data:
        return None

    parts = callback_data.split(":")

    if (
        len(parts) != 3
        or parts[0] != prefix
    ):
        return None

    try:
        thread_id = str(UUID(parts[1]))
    except (TypeError, ValueError):
        return None

    role = {
        "c": "client",
        "s": "specialist",
    }.get(parts[2])

    if not role:
        return None

    return thread_id, role


def contact_thread_keyboard(
    language: str,
    *,
    show_original: bool = False,
    thread_id: UUID | str | None = None,
) -> InlineKeyboardMarkup:
    return contact_thread_keyboard_for_role(
        language,
        "client",
        show_original=show_original,
        thread_id=thread_id,
    )


def contact_thread_keyboard_for_role(
    language: str,
    role: str | None,
    *,
    show_original: bool = False,
    thread_id: UUID | str | None = None,
) -> InlineKeyboardMarkup:
    normalized_role = (
        "specialist"
        if role == "specialist"
        else "client"
    )
    back_callback = (
        "SPEC_DIALOGS"
        if normalized_role == "specialist"
        else "CLIENT_DIALOGS"
    )
    report_callback = (
        "SPEC_THREAD_REPORT"
        if normalized_role == "specialist"
        else "search_report_thread_pending"
    )

    rows = [
        [
            InlineKeyboardButton(
                text=t(
                    "contact_chat_attach_btn",
                    language,
                ),
                callback_data="CONTACT_ATTACH_FILE",
            )
        ],
        [
            InlineKeyboardButton(
                text=t(
                    "contact_chat_finish_btn",
                    language,
                ),
                callback_data="SPEC_THREAD_COMPLETE",
            )
        ],
    ]

    if (
        show_original
        and thread_id is not None
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(
                        "contact_show_original_btn",
                        language,
                    ),
                    callback_data=(
                        build_contact_translation_callback(
                            action="original",
                            thread_id=thread_id,
                            role=normalized_role,
                        )
                    ),
                )
            ]
        )

    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text=t(
                        "contact_chat_report_btn",
                        language,
                    ),
                    callback_data=report_callback,
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "contact_chat_back_btn",
                        language,
                    ),
                    callback_data=back_callback,
                )
            ],
        ]
    )

    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


def contact_original_keyboard(
    language: str,
    *,
    role: str,
    thread_id: UUID | str,
) -> InlineKeyboardMarkup:
    keyboard = contact_thread_keyboard_for_role(
        language,
        role,
        thread_id=thread_id,
    )
    rows = list(keyboard.inline_keyboard)

    rows.insert(
        2,
        [
            InlineKeyboardButton(
                text=t(
                    "contact_show_translation_btn",
                    language,
                ),
                callback_data=(
                    build_contact_translation_callback(
                        action="translation",
                        thread_id=thread_id,
                        role=role,
                    )
                ),
            )
        ],
    )

    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


def contact_message_notification_keyboard(
    *,
    thread_id: UUID,
    receiver_role: str,
    language: str,
) -> InlineKeyboardMarkup:
    back_callback = (
        "SPEC_DIALOGS"
        if receiver_role == "specialist"
        else "CLIENT_DIALOGS"
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(
                        "messages_open_chat",
                        language,
                    ),
                    callback_data=(
                        f"CONTACT_THREAD_OPEN:{thread_id}"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "contact_chat_back_btn",
                        language,
                    ),
                    callback_data=back_callback,
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "main_menu",
                        language,
                    ),
                    callback_data="GLOBAL_MAIN_MENU",
                )
            ],
        ]
    )


def contact_completed_keyboard(contact_request_id: str, language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("review_leave_btn", language),
                    callback_data=f"review_start:{contact_request_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back_to_filters_btn", language),
                    callback_data="search_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )


def review_rating_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1", callback_data="review_rating:1"),
                InlineKeyboardButton(text="2", callback_data="review_rating:2"),
                InlineKeyboardButton(text="3", callback_data="review_rating:3"),
                InlineKeyboardButton(text="4", callback_data="review_rating:4"),
                InlineKeyboardButton(text="5", callback_data="review_rating:5"),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )


def review_skip_text_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("review_skip_text_btn", language),
                    callback_data="review_text_skip",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )

def review_completed_keyboard(
    *,
    language: str,
    role: str,
) -> InlineKeyboardMarkup:
    back_callback = (
        "CLIENT_DIALOGS"
        if role == "client"
        else "SPEC_DIALOGS"
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("contact_chat_back_btn", language),
                    callback_data=back_callback,
                )
            ]
        ]
    )

def format_chat_message_body(
    item,
    language: str,
) -> str:
    text = str(item.text or "").strip()
    attachment = (
        item.attachment
        if isinstance(item.attachment, dict)
        else None
    )

    if not attachment:
        return text

    attachment_type = attachment.get("type")
    file_name = str(
        attachment.get("file_name") or ""
    ).strip()

    if file_name:
        attachment_label = file_name
    elif attachment_type == "photo":
        attachment_label = t(
            "contact_attachment_photo_label",
            language,
        )
    else:
        attachment_label = t(
            "contact_attachment_file_label",
            language,
        )

    fallback_texts = {
        "📎 Attachment",
    }
    if file_name:
        fallback_texts.add(file_name)

    lines: list[str] = []

    if text and text not in fallback_texts:
        lines.append(text)

    lines.append(f"📎 {attachment_label}")

    return "\n".join(lines)

def contact_chat_status_text(
    status: str | None,
    *,
    viewer_role: str,
    language: str,
) -> str:
    if status in {"completed", "closed"}:
        return t(
            "messages_card_status_completed",
            language,
        )

    waiting_for_viewer = (
        "waiting_client"
        if viewer_role == "client"
        else "waiting_specialist"
    )

    if status == waiting_for_viewer:
        return t(
            "messages_card_status_waiting_you",
            language,
        )

    if status in {
        "waiting_client",
        "waiting_specialist",
    }:
        return t(
            "messages_card_status_waiting_other",
            language,
        )

    return t(
        "messages_card_status_in_progress",
        language,
    )


def format_contact_chat_header(
    detail,
    *,
    counterpart_name: str,
    viewer_role: str,
    language: str,
) -> list[str]:
    lines = [f"💬 {counterpart_name}"]
    topic = getattr(detail, "service_title", None) or detail.profession_name
    if topic:
        lines.append(f"💼 {topic[:200]}")

    if viewer_role == "specialist":
        identity = getattr(detail, "cabinet_label", None) or detail.profession_name
        if identity:
            lines.append(t("notification_reply_as", language).format(profession=identity))

    return lines


def format_empty_contact_chat(*, thread_status: str, viewer_role: str, language: str) -> str:
    if viewer_role == "client" and thread_status in {"open", "waiting_specialist"}:
        return t("contact_chat_first_prompt", language)
    return t("client_thread_no_messages", language)


def format_contact_chat_text(
    detail,
    *,
    viewer_role: str,
    language: str,
) -> str:
    counterpart_name = (
        detail.specialist_name
        if viewer_role == "client"
        else detail.client_name
    )
    history_lines = []

    for item in detail.messages:
        if item.is_system:
            history_lines.append(
                format_chat_message_body(
                    item,
                    language,
                )
            )
            continue

        sender_name = (
            t("contact_chat_you_label", language)
            if item.is_sent_by_viewer
            else counterpart_name
        )
        sent_at = item.created_at.strftime(
            "%d.%m %H:%M"
        )

        history_lines.append(
            f"{sender_name} · {sent_at}\n"
            f"{format_chat_message_body(item, language)}"
        )

    lines = format_contact_chat_header(
        detail,
        counterpart_name=counterpart_name,
        viewer_role=viewer_role,
        language=language,
    )
    lines.append(
        contact_chat_status_text(
            detail.thread_status,
            viewer_role=viewer_role,
            language=language,
        )
    )

    if history_lines:
        lines.extend(
            [
                "",
                "\n\n".join(history_lines),
            ]
        )
    else:
        lines.extend(("", format_empty_contact_chat(
            thread_status=detail.thread_status,
            viewer_role=viewer_role,
            language=language,
        )))

    return "\n".join(lines)


def format_client_contact_chat_text(
    detail,
    language: str,
) -> str:
    return format_contact_chat_text(
        detail,
        viewer_role="client",
        language=language,
    )


def format_specialist_contact_chat_text(
    detail,
    language: str,
) -> str:
    return format_contact_chat_text(
        detail,
        viewer_role="specialist",
        language=language,
    )


def client_contact_chat_keyboard(
    language: str,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(
                        "contact_chat_attach_btn",
                        language,
                    ),
                    callback_data="CONTACT_ATTACH_FILE",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("contact_chat_finish_btn", language),
                    callback_data="SPEC_THREAD_COMPLETE",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("contact_chat_report_btn", language),
                    callback_data="search_report_thread_pending",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("contact_chat_back_btn", language),
                    callback_data="CLIENT_DIALOGS",
                )
            ],
        ]
    )

@search_router.callback_query(
    F.data == "CONTACT_ATTACH_FILE"
)
async def prompt_contact_attachment(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )
    data = await state.get_data()

    if not data.get("active_thread_id"):
        await callback.answer(
            t("contact_thread_not_found", language),
            show_alert=True,
        )
        return

    await state.set_state(
        SpecialistSearchFSM.entering_thread_message
    )

    menu_message = await show_callback_message(
        callback,
        t(
            "contact_chat_attach_prompt",
            language,
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

    await callback.answer()

def notification_thread_keyboard(
    keyboard: InlineKeyboardMarkup, data: dict, thread_id: str | None,
) -> InlineKeyboardMarkup:
    if thread_id and data.get("notification_thread_id") == thread_id:
        back = "CONTACT_NOTIFICATION_BACK"
    elif thread_id and data.get("specialist_dialog_return_thread") == thread_id:
        back = "SPEC_DIALOGS_BACK"
    else:
        return keyboard

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            button.model_copy(update={"callback_data": back})
            if button.callback_data in {"SPEC_DIALOGS", "CLIENT_DIALOGS"} else button
            for button in row
        ]
        for row in keyboard.inline_keyboard
    ])


async def show_contact_chat_screen(
    *,
    message: Message,
    state: FSMContext,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    data = await state.get_data()

    current_menu_message_id = data.get(
        "last_menu_message_id"
    )

    messages_to_delete = [
        *(
            data.get(
                "last_contact_chat_message_ids"
            )
            or []
        ),
        (
            message.message_id
            if (
                message.from_user
                and not message.from_user.is_bot
            )
            else None
        ),
    ]

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=[
            int(message_id)
            for message_id in messages_to_delete
            if (
                message_id
                and str(message_id)
                != str(current_menu_message_id)
            )
        ],
    )

    menu_message_id = (
        await edit_or_replace_tracked_menu_message(
            message=message,
            menu_message_id=current_menu_message_id,
            text=text,
            reply_markup=notification_thread_keyboard(
                reply_markup, data, data.get("active_thread_id"),
            ),
        )
    )

    await state.update_data(
        last_contact_chat_message_ids=[
            menu_message_id
        ],
        last_menu_message_id=menu_message_id,
    )



async def show_contact_chat(
    *,
    message: Message,
    state: FSMContext,
    thread_id: str,
    user_id: UUID,
    viewer_role: str,
    language: str,
    include_attachments: bool = True,
    notice: str | None = None,
    show_originals: bool = False,
    platform_user_id: int | None = None,
    preserve_previous_screen: bool = False,
    source_message_id: int | None = None,
) -> bool:
    normalized_role = (
        "specialist"
        if viewer_role == "specialist"
        else "client"
    )

    try:
        async with get_session() as session:
            contact_detail = await (
                UserDialogsService(
                    session
                ).get_contact_chat(
                    platform_user_id=(
                        platform_user_id if platform_user_id is not None else message.from_user.id
                    ),
                    thread_id=thread_id,
                    viewer_role=(
                        normalized_role
                    ),
                )
            )

        detail = contact_detail.detail
        language = (
            contact_detail.actor.language
        )

    except (
        ContactChatError,
        UserDialogsAccessError,
        UserDialogsThreadError,
        ValueError,
    ):
        logger.exception(
            "contact_chat_open_failed thread_id=%s",
            thread_id,
        )

        if not preserve_previous_screen:
            await show_contact_chat_screen(
                message=message,
                state=state,
                text=t("contact_chat_error", language),
                reply_markup=contact_thread_keyboard_for_role(language, normalized_role),
            )
        return False

    if not detail:
        if not preserve_previous_screen:
            await show_contact_chat_screen(
                message=message,
                state=state,
                text=t("contact_chat_error", language),
                reply_markup=contact_thread_keyboard_for_role(language, normalized_role),
            )
        return False

    if show_originals:
        for item in detail.messages:
            item.text = item.original_text

    state_data = await state.get_data()

    messages_to_delete = [
        *(
            state_data.get(
                "last_contact_chat_message_ids"
            )
            or []
        ),
        *(
            state_data.get(
                "last_search_result_message_ids"
            )
            or []
        ),
        state_data.get("last_menu_message_id"),
        message.message_id,
        source_message_id,
    ]
    previous_ids = list(dict.fromkeys(int(message_id) for message_id in messages_to_delete if message_id))

    if not preserve_previous_screen:
        await delete_telegram_messages(bot=message.bot, chat_id=message.chat.id, message_ids=previous_ids)
        await state.update_data(
            last_contact_chat_message_ids=[],
            last_search_result_message_ids=[],
            last_menu_message_id=None,
        )

    rendered_message_ids: list[int] = []

    async def track_rendered_message(message_id: int) -> None:
        rendered_message_ids.append(message_id)
        if preserve_previous_screen:
            await state.update_data(last_contact_chat_message_ids=[*previous_ids, *rendered_message_ids])

    counterpart_name = (
        detail.client_name
        if normalized_role == "specialist"
        else detail.specialist_name
    )
    keyboard = (
        contact_original_keyboard(
            language,
            role=normalized_role,
            thread_id=thread_id,
        )
        if show_originals
        else contact_thread_keyboard_for_role(
            language,
            normalized_role,
            show_original=(
                detail.show_original_button
            ),
            thread_id=thread_id,
        )
    )
    keyboard = with_dialog_order(keyboard, detail, language)
    keyboard = notification_thread_keyboard(keyboard, state_data, thread_id)
    attachment_items = (
        [
            item
            for item in detail.messages
            if item.attachment
        ]
        if include_attachments
        else []
    )
    chat_text = format_contact_chat_text(
        detail,
        viewer_role=normalized_role,
        language=language,
    )

    if notice:
        chat_text = (
            f"{chat_text}\n\n"
            f"{notice}"
        )

    chat_chunks = split_telegram_text(
        chat_text
    )

    for index, chunk in enumerate(chat_chunks):
        is_last_chunk = (
            index == len(chat_chunks) - 1
        )

        chat_message = await message.answer(
            chunk,
            reply_markup=(
                keyboard
                if (
                    is_last_chunk
                    and not attachment_items
                )
                else None
            ),
        )

        await track_rendered_message(chat_message.message_id)

    for index, item in enumerate(
        attachment_items
    ):
        is_last_attachment = (
            index == len(attachment_items) - 1
        )
        sender_name = (
            t("contact_chat_you_label", language)
            if item.is_sent_by_viewer
            else counterpart_name
        )
        sent_at = item.created_at.strftime(
            "%d.%m %H:%M"
        )
        attachment_caption = (
            f"{sender_name} · {sent_at}\n"
            f"{format_chat_message_body(item, language)}"
        )

        attachment_message = (
            await send_telegram_attachment(
                bot=message.bot,
                chat_id=message.chat.id,
                attachment=item.attachment,
                caption=attachment_caption,
                reply_markup=(
                    keyboard
                    if is_last_attachment
                    else None
                ),
            )
        )

        if attachment_message:
            await track_rendered_message(attachment_message.message_id)

    await state.update_data(
        last_contact_chat_message_ids=rendered_message_ids,
        last_search_result_message_ids=[],
        last_menu_message_id=rendered_message_ids[-1] if rendered_message_ids else None,
    )
    if preserve_previous_screen:
        try:
            await delete_telegram_messages(bot=message.bot, chat_id=message.chat.id, message_ids=previous_ids)
        except (TelegramNetworkError, TelegramServerError) as error:
            logger.warning("contact_previous_screen_cleanup_failed error_type=%s", type(error).__name__)
    return True


async def show_client_contact_chat(
    *,
    message: Message,
    state: FSMContext,
    thread_id: str,
    user_id: UUID,
    language: str,
    platform_user_id: int | None = None,
) -> None:
    await show_contact_chat(
        message=message,
        state=state,
        thread_id=thread_id,
        user_id=user_id,
        viewer_role="client",
        platform_user_id=platform_user_id,
        language=language,
    )

@search_router.callback_query(
    F.data.startswith("CONTACT_THREAD_OPEN:")
)
async def open_contact_thread_from_notification(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return

    language = await get_search_language(
        state,
        callback,
    )

    try:
        thread_id = (
            callback.data or ""
        ).split(
            ":",
            1,
        )[1]

        async with get_session() as session:
            notification = await (
                UserDialogsService(
                    session
                ).open_thread_notification(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    thread_id=thread_id,
                )
            )

        context = notification.context
        receiver_user_id = (
            notification.actor.user_id
        )
        language = (
            notification.actor.language
        )

    except (
        IndexError,
        TypeError,
        ContactChatError,
        SpecialistRegistrationError,
        UserDialogsAccessError,
        UserDialogsThreadError,
        ValueError,
    ):
        logger.exception(
            "contact_notification_open_failed "
            "telegram_id=%s",
            callback.from_user.id,
        )
        await callback.answer(
            t(
                "contact_thread_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        active_contact_request_id=(
            str(context.contact_request_id)
            if context.contact_request_id
            else None
        ),
        active_thread_id=str(
            context.thread_id
        ),
        active_thread_role=(
            context.receiver_role
        ),
        pending_contact_message=None,
        notification_thread_id=str(context.thread_id),
        dialog_order_form=None,
    )
    await state.set_state(
        SpecialistSearchFSM
        .entering_thread_message
    )

    await callback.answer()

    await show_contact_chat(
        message=callback.message,
        state=state,
        thread_id=str(
            context.thread_id
        ),
        user_id=receiver_user_id,
        platform_user_id=callback.from_user.id,
        viewer_role=context.receiver_role,
        language=language,
    )


def has_search_radius(data: dict) -> bool:
    return (
        data.get("location_state") != "without"
        and data.get("work_format") != "remote"
        and data.get("latitude") is not None
        and data.get("longitude") is not None
    )


# MARKETPLACE_SPECIALIST_GEO_03
def has_search_country(data: dict) -> bool:
    return bool(data.get("country_id") and data.get("location_state") != "without" and data.get("work_format") != "remote")


def search_country_radius_label(data: dict, language: str) -> str:
    country = data.get("country_name")
    if country:
        return t("search_radius_named_country", language).format(country=country)
    return t("search_radius_country", language)


def search_radius_unavailable(data: dict, language: str) -> str:
    key = "search_radius_remote" if data.get("work_format") == "remote" else "search_radius_needs_location"
    return t(key, language)


def format_search_filters_summary(data: dict, language: str) -> str:
    category = (
        data.get("category_name")
        or t("search_filter_category_not_selected", language)
    )
    professions = (
        data.get("profession_name")
        or ", ".join(data.get("selected_profession_names") or [])
        or t("search_filter_professions_not_selected", language)
    )

    has_place = data.get("location_state") != "without" and data.get("work_format") != "remote"
    location = t("search_location_without", language)
    if has_place:
        names = [data.get("city_name"), data.get("country_name")]
        location = ", ".join(dict.fromkeys(name for name in names if name)) or location
        if data.get("location_state") == "gps" and data.get("search_active_gps_point"):
            location = f"{t('search_geo_point_scope', language)} · {location}"
    if data.get("country_wide") and has_search_country(data):
        location = search_country_radius_label(data, language)
    elif has_search_radius(data):
        location += f" · {data.get('radius_km') or DEFAULT_RADIUS_KM} km"

    lines = [
        t("search_filters_title", language),
        "",
        f"{t('search_filter_category_label', language)}: {category}",
        f"{t('search_filter_profession_label', language)}: {professions}",
        f"{t('search_filter_location_label', language)}: {location}",
    ]
    if has_place and data.get("city_id") and not (data.get("country_wide") or has_search_radius(data)):
        lines.append(search_radius_unavailable(data, language))

    sort_by = data.get("sort_by") or "distance"
    sort_text = sort_label(sort_by, language)
    has_coordinates = data.get("latitude") is not None and data.get("longitude") is not None
    if sort_by == "distance":
        if data.get("work_format") == "remote" or not (has_coordinates or data.get("city_id")):
            sort_text = sort_label("relevance", language)
        elif not has_coordinates:
            sort_text = t("search_filter_rating_label", language)
    if data.get("service_title_query"):
        lines.append(f"{t('search_services_label', language)}: {data['service_title_query']}")
    if data.get("work_format"):
        lines.append(f"{t('search_filter_work_label', language)}: {work_format_label(data['work_format'], language)}")
    if data.get("language_code"):
        lines.append(f"{t('search_filter_language_label', language)}: {language_filter_label(data['language_code'], language)}")
    if data.get("verified_only"):
        lines.append(t("search_filter_verified_label", language))
    if data.get("available_only"):
        lines.append(t("search_filter_available_now", language))
    if data.get("premium_only"):
        lines.append(t("search_filter_premium_only", language))
    if data.get("rating_min") is not None:
        lines.append(f"{t('search_filter_rating_label', language)} ≥ {data['rating_min']}")
    lines.append(f"{t('search_filter_sort_label', language)}: {sort_text}")
    return "\n".join(lines)


# MARKETPLACE_SPECIALIST_SRCH_01_CATALOG
QUICK_SEARCH_TASKS = {
    "plumbing": ("сантехник", "сантехнік", "canalizador", "plumber"),
    "electrical": ("электрик", "електрик", "eletricista", "electrician"),
    "cleaning": ("уборка", "прибирання", "limpeza", "cleaning"),
    "laminate": ("ламинат", "ламінат", "laminado", "укладчик напольных покрытий"),
    "pest": ("дезинсек", "дезінсек", "desinsetização", "pest control"),
}


@search_router.callback_query(F.data == "search_quick_tasks")
async def open_quick_search_tasks(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    rows = [
        [InlineKeyboardButton(text=t(f"search_quick_{key}", language), callback_data=f"search_quick_task:{key}")]
        for key in QUICK_SEARCH_TASKS
    ]
    rows.extend([
        [InlineKeyboardButton(text=t("search_write_query_btn", language), callback_data="SEARCH_AI")],
        [InlineKeyboardButton(text=t("search_choose_category_btn", language), callback_data="search_filter_category")],
        [InlineKeyboardButton(text=t("search_back", language), callback_data="search_return_to_start")],
        [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
    ])
    menu = await show_callback_message(
        callback, t("search_quick_tasks", language), InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await state.update_data(search_profession_multi=False, last_menu_message_id=menu.message_id)
    await state.set_state(SpecialistSearchFSM.choosing_quick_task)
    await callback.answer()


@search_router.callback_query(F.data == "search_return_to_start")
async def return_to_search_start(callback: CallbackQuery, state: FSMContext):
    await show_search_start(callback, state, await get_search_language(state, callback))
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_quick_task:"))
async def choose_quick_search_task(callback: CallbackQuery, state: FSMContext):
    key = (callback.data or "").partition(":")[2]
    terms = QUICK_SEARCH_TASKS.get(key)
    if not terms or await state.get_state() != SpecialistSearchFSM.choosing_quick_task.state:
        await callback.answer()
        return
    language = await get_search_language(state, callback)
    async with get_session() as session:
        action = await UserSearchService(session).suggest_professions(
            platform_user_id=callback.from_user.id, terms=terms, fallback_language=language,
        )
    language = action.actor.language
    if not action.result:
        await callback.answer(t("search_professions_missing", language), show_alert=True)
        return

    choices = action.result[:5]
    await state.update_data(
        category_id=None, category_name=None, search_profession_multi=False,
        profession_ids=[str(item.id) for item in choices],
    )
    await state.set_state(SpecialistSearchFSM.choosing_profession)
    if len(choices) == 1:
        await open_single_profession_result(callback, state, str(choices[0].id), None, language)
        return
    menu = await show_callback_message(
        callback, t("search_choose_profession", language),
        profession_keyboard(professions=choices, page=0, language=language),
    )
    await state.update_data(last_menu_message_id=menu.message_id)
    await callback.answer()


def search_start_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("search_filter_location", language), callback_data="search_filter_location")],
            [
                InlineKeyboardButton(
                    text=t("search_quick_tasks", language),
                    callback_data="search_quick_tasks",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_history_btn", language),
                    callback_data="SEARCH_HISTORY",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_favorites_btn", language),
                    callback_data="CAB_FAVORITES",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                ),
            ],
        ]
    )
def search_filters_keyboard(data: dict, language: str) -> InlineKeyboardMarkup:
    page = data.get("results_page")
    back = [] if page is None else [[InlineKeyboardButton(
        text=t("search_back_to_results", language), callback_data=f"search_results_page:{page}",
    )]]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("search_filter_category", language),
                    callback_data="search_filter_category",
                ),
                InlineKeyboardButton(
                    text=t("search_filter_profession", language),
                    callback_data="search_filter_profession",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_location", language),
                    callback_data="search_filter_location",
                ),
                InlineKeyboardButton(
                    text=t("search_filter_radius", language),
                    callback_data="search_filter_radius",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_sort", language),
                    callback_data="search_filter_sort",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_advanced_filters",
                        language,
                    ),
                    callback_data=(
                        "search_advanced_filters"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_show_specialists_btn",
                        language,
                    ),
                    callback_data="search_professions_apply",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_reset_filters", language),
                    callback_data="search_reset_filters",
                )
            ],
            *back,
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )

def search_advanced_filters_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text=t("search_multiple_professions", language), callback_data="search_profession_multi",
            )],
            [
                InlineKeyboardButton(
                    text=t("search_filter_radius", language),
                    callback_data="search_filter_radius",
                ),
                InlineKeyboardButton(
                    text=t("search_filter_work_format", language),
                    callback_data="search_filter_work_format",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_language", language),
                    callback_data="search_filter_language",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_availability", language),
                    callback_data="search_filter_availability",
                ),
                InlineKeyboardButton(
                    text=t("search_filter_verified_label", language),
                    callback_data="search_filter_verified",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_rating_label", language),
                    callback_data="search_filter_rating",
                ),
                InlineKeyboardButton(
                    text=t("search_filter_sort", language),
                    callback_data="search_filter_sort",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_reset_filters", language),
                    callback_data="search_reset_filters",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back_to_filters_btn", language),
                    callback_data="search_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )

def search_location_keyboard(language: str, *, from_search_start: bool = False) -> InlineKeyboardMarkup:
    back = InlineKeyboardButton(
        text=t("search_back" if from_search_start else "search_back_to_filters_btn", language),
        callback_data="search_location_back_to_start" if from_search_start else "search_filters",
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("search_location_geo", language), callback_data="search_location_geo")],
            [InlineKeyboardButton(text=t("search_location_city", language), callback_data="search_location_city")],
            [InlineKeyboardButton(text=t("search_location_without", language), callback_data="search_location_without")],
            [back],
            [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
        ]
    )

def search_radius_keyboard(language: str, data: dict) -> InlineKeyboardMarkup:
    country_option = [InlineKeyboardButton(text=search_country_radius_label(data, language),
                                          callback_data="search_radius:country")] if data.get("country_id") else []
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="5 km", callback_data="search_radius:5"),
                InlineKeyboardButton(text="10 km", callback_data="search_radius:10"),
                InlineKeyboardButton(text="25 km", callback_data="search_radius:25"),
            ],
            [
                InlineKeyboardButton(text="50 km", callback_data="search_radius:50"),
                InlineKeyboardButton(text="100 km", callback_data="search_radius:100"),
                *country_option,
            ],
            [InlineKeyboardButton(text=t("search_back_to_filters_btn", language), callback_data="search_filters")],
            [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
        ]
    )


def search_work_format_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("search_filter_any", language), callback_data="search_work:any")],
            [InlineKeyboardButton(text=t("search_work_at_client", language), callback_data="search_work:at_client")],
            [InlineKeyboardButton(text=t("search_work_at_specialist", language), callback_data="search_work:at_specialist")],
            [InlineKeyboardButton(text=t("search_work_remote", language), callback_data="search_work:remote")],
            [InlineKeyboardButton(text=t("search_work_mixed", language), callback_data="search_work:mixed")],
            [InlineKeyboardButton(text=t("search_back_to_filters_btn", language), callback_data="search_filters")],
            [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
        ]
    )


def search_language_keyboard(
    language: str,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(
                        "search_filter_any",
                        language,
                    ),
                    callback_data=(
                        "search_lang:any"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_language_ru",
                        language,
                    ),
                    callback_data=(
                        "search_lang:ru"
                    ),
                ),
                InlineKeyboardButton(
                    text=t(
                        "search_language_en",
                        language,
                    ),
                    callback_data=(
                        "search_lang:en"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_language_pt",
                        language,
                    ),
                    callback_data=(
                        "search_lang:pt"
                    ),
                ),
                InlineKeyboardButton(
                    text=t(
                        "search_language_uk",
                        language,
                    ),
                    callback_data=(
                        "search_lang:uk"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_language_pl",
                        language,
                    ),
                    callback_data=(
                        "search_lang:pl"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_language_de",
                        language,
                    ),
                    callback_data=(
                        "search_lang:de"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_language_nl",
                        language,
                    ),
                    callback_data=(
                        "search_lang:nl"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_back_to_filters_btn",
                        language,
                    ),
                    callback_data=(
                        "search_filters"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_menu",
                        language,
                    ),
                    callback_data="search_menu",
                )
            ],
        ]
    )


def search_availability_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("search_filter_any", language),
                    callback_data="search_availability:any",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_available_now", language),
                    callback_data="search_availability:now",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back_to_filters_btn", language),
                    callback_data="search_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )


def search_verified_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("search_filter_verified_all", language),
                    callback_data="search_verified:any",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_verified_only", language),
                    callback_data="search_verified:only",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back_to_filters_btn", language),
                    callback_data="search_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )


def search_rating_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("search_filter_rating_any", language),
                    callback_data="search_rating:any",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_filter_rating_4", language),
                    callback_data="search_rating:4",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back_to_filters_btn", language),
                    callback_data="search_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )

def search_sort_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("search_sort_distance", language), callback_data="search_sort:distance")],
            [InlineKeyboardButton(text=t("search_sort_relevance", language), callback_data="search_sort:relevance")],
            [InlineKeyboardButton(text=t("search_back_to_filters_btn", language), callback_data="search_filters")],
            [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
        ]
    )

# MARKETPLACE_SPECIALIST_GEO_04
def search_history_keyboard(language: str, items=()) -> InlineKeyboardMarkup:
    repeat_rows = [
        [InlineKeyboardButton(
            text=t("search_history_repeat", language).format(number=index),
            callback_data=f"search_history_repeat:{item['id']}",
        )]
        for index, item in enumerate(items, start=1)
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            *([[InlineKeyboardButton(
                text=t("search_history_resume", language), callback_data="search_history_resume",
            )]] if repeat_rows else []),
            *repeat_rows,
            [
                InlineKeyboardButton(
                    text=t("search_write_query_btn", language),
                    callback_data="SEARCH_AI",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_choose_category_btn", language),
                    callback_data="search_filter_category",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_back", language),
                    callback_data="search_return_to_start",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )


def format_search_history_item(payload: dict, language: str) -> str:
    data = payload["filters"]
    service = (
        data.get("service_title_query") or data["profession_name"] or data["category_name"]
        or t("search_history_generic_item", language)
    )
    if data["country_wide"]:
        place = search_country_radius_label(data, language)
    else:
        names = (data["city_name"], data["country_name"])
        place = ", ".join(dict.fromkeys(name for name in names if name))
    parts = [service]
    if place:
        parts.append(place)
    if data["use_city_center"] and not data["country_wide"]:
        parts.append(f"{data['radius_km']:g} km")
    return " · ".join(parts)


def search_geo_candidates_keyboard(
    candidates: list[dict], language: str, *, offset: int = 0, use_gps_point: bool = False,
) -> InlineKeyboardMarkup:
    end = offset + SEARCH_GEO_PAGE_SIZE
    rows = [
        [InlineKeyboardButton(text=geo_candidate_label(candidate), callback_data=f"search_geo_place:{index}")]
        for index, candidate in enumerate(candidates[offset:end], start=offset)
    ]
    if use_gps_point:
        rows.insert(0, [InlineKeyboardButton(text=t("search_geo_use_point", language), callback_data="search_geo_use_point")])
    actions = []
    if end < len(candidates):
        actions.append(InlineKeyboardButton(text=t("search_geo_other", language), callback_data="search_geo_other"))
    actions.append(InlineKeyboardButton(text=t("search_geo_retry", language), callback_data="search_geo_retry"))
    rows.append(actions)
    rows.append([InlineKeyboardButton(text=t("search_back", language), callback_data="search_filter_location")])
    rows.append([InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def search_geo_empty_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("search_geo_retry", language),
                    callback_data="search_geo_retry",
                ),
                InlineKeyboardButton(
                    text=t("search_location_without", language),
                    callback_data="search_location_without",
                ),
            ],
            [InlineKeyboardButton(text=t("search_back", language), callback_data="search_filter_location")],
            [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
        ]
    )

def next_empty_radius_suggestion(data: dict) -> tuple[int | None, bool]:
    if data.get("country_wide"):
        return None, True

    radius = int(data.get("radius_km") or DEFAULT_RADIUS_KM)

    if radius < 25:
        return 25, False

    if radius < 50:
        return 50, False

    if radius < 100:
        return 100, False

    return None, True


def empty_results_keyboard(data: dict, language: str) -> InlineKeyboardMarkup:
    place_key = "search_empty_change_city" if data.get("city_id") else "search_filter_location"
    rows = [[InlineKeyboardButton(text=t(place_key, language), callback_data="search_filter_location")]]

    if data.get("search_text_query"):
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("search_write_query_btn", language),
                    callback_data="SEARCH_AI",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text=t("search_choose_category_btn", language),
                callback_data="search_filter_category",
            )
        ]
    )

    has_location_filter = (
        data.get("location_state") != "without"
        and (
            data.get("city_id")
            or data.get("latitude") is not None
            or data.get("country_wide")
        )
    )

    if has_search_radius(data):
        next_radius, next_country_wide = next_empty_radius_suggestion(data)

        if next_radius is not None:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=t("search_empty_increase_radius_to", language).format(
                            radius=next_radius,
                        ),
                        callback_data="search_empty_increase_radius",
                    )
                ]
            )
        elif next_country_wide and data.get("country_id") and not data.get("country_wide"):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=search_country_radius_label(data, language),
                        callback_data="search_empty_increase_radius",
                    )
                ]
            )

    if has_location_filter:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("search_location_without", language),
                    callback_data="search_location_without",
                )
            ]
        )

    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text=t("search_back_to_filters_btn", language),
                    callback_data="search_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_empty_reset_all", language),
                    callback_data="search_reset_filters",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="search_menu",
                )
            ],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)

def format_empty_results_text(data: dict, language: str) -> str:
    title = t("search_empty_summary", language)
    task = (data.get("service_title_query") or data.get("profession_name")
            or ", ".join(data.get("selected_profession_names") or []))
    city = data.get("city_name")
    if (task and city and data.get("location_state") != "without"
            and data.get("work_format") != "remote" and not data.get("country_wide")):
        title = t("search_empty_task_city", language).format(task=task, city=city)
    return f"{title}\n\n{format_search_filters_summary(data, language)}"

# MARKETPLACE_SPECIALIST_SRCH_02_RESULTS
def format_results_header(
    *,
    data: dict,
    language: str,
    page: int,
    visible_count: int,
    total_count: int,
) -> str:
    key = "search_results_header"
    if total_count == 1 or (language in {"ru", "uk"} and total_count % 10 == 1 and total_count % 100 != 11):
        key = "search_results_header_one"
    elif language in {"ru", "uk"} and 2 <= total_count % 10 <= 4 and not 12 <= total_count % 100 <= 14:
        key = "search_results_header_few"

    title = t(key, language).format(found=total_count)
    context = "\n\n" + format_search_filters_summary(data, language) if data else ""
    if total_count <= 1 or not visible_count:
        return title + context
    start = page * PER_PAGE + 1
    end = page * PER_PAGE + visible_count
    shown = str(start) if start == end else f"{start}–{end}"
    return title + "\n" + t("search_results_range", language).format(range=shown) + context

def search_result_badge(specialist) -> str:
    metadata = specialist.extra_metadata or {}

    if metadata.get("boost_enabled") or metadata.get("is_boosted"):
        return "🔥"

    if specialist.is_premium:
        return "⭐"

    if metadata.get("partner") or metadata.get("is_partner"):
        return "🤝"

    return ""


def compact_rating(specialist, language: str) -> str:
    reviews_count = specialist.reviews_count or 0

    if reviews_count > 0 and specialist.rating is not None:
        return f"⭐{float(specialist.rating):.1f}"

    return f"⭐{t('search_no_reviews', language)}"


def format_approximate_distance(distance_km: float, language: str) -> str:
    if distance_km < 1:
        return t("search_distance_under_one_km", language)
    return t("search_approximate_distance", language).format(distance=f"{distance_km:.0f}")


def compact_distance(result, language: str) -> str:
    specialist = result.specialist

    if getattr(specialist, "work_format", None) == "remote":
        return f"📍{work_format_label('remote', language)}"

    if result.distance_km is not None:
        return f"📍 {format_approximate_distance(result.distance_km, language)}"

    return f"📍{result.city_name or t('search_filter_not_set', language)}"

def public_safe_description(text: str | None, limit: int = 300) -> str:
    if not text:
        return ""

    clean = " ".join(str(text).split())
    lowered = clean.lower()
    test_description_markers = (
        "beta testing",
        "seed",
        "test automation",
        "тестовый профиль",
        "ручной проверки",
    )
    if any(marker in lowered for marker in test_description_markers):
        return ""
    if (
        "http://" in lowered
        or "https://" in lowered
        or "www." in lowered
        or "@" in clean
    ):
        return ""

    digits_count = sum(1 for char in clean if char.isdigit())
    if digits_count >= 7:
        return ""

    return clean[:limit].rstrip()

def public_availability_label(status: str | None, language: str) -> str:
    keys = {
        "busy": "spec_availability_busy",
        "vacation": "spec_availability_vacation",
        "temporarily_unavailable": "spec_availability_unavailable",
    }
    return t(keys.get(status, "search_availability_ask"), language)


def public_moderation_label(
    moderation_status: str | None,
    language: str,
) -> str:
    if moderation_status == "pending_moderation":
        return (
            f"🟡 "
            f"{t('search_moderation_pending_label', language)}"
        )

    return ""

def format_specialist_result(result, index: int, language: str) -> str:
    specialist = result.specialist
    cabinet = result.professional_cabinet
    profession = result.profession_name

    if result.reviews_count:
        rating = f"⭐ {result.rating:.1f}"
    else:
        rating = f"⭐ {t('search_no_reviews', language)}"

    offer = result.published_service
    delivery = read_service_delivery(offer.extra_metadata) if offer is not None else None
    is_remote = delivery.formats == ("remote",) if delivery else bool(cabinet and cabinet.work_format == "remote")
    location_parts = []

    if is_remote:
        location_parts.append(work_format_label("remote", language))
    else:
        if result.city_name:
            location_parts.append(result.city_name)
        if result.distance_km is not None:
            location_parts.append(format_approximate_distance(result.distance_km, language))

    availability = public_availability_label(cabinet.availability_status if cabinet else None, language)

    languages = [
        language_filter_label(language_code, language)
        for language_code in (result.languages or [])
    ]
    description = public_safe_description(
        cabinet.description
        if cabinet
        else ""
    )

    moderation = public_moderation_label(
        (
            cabinet.moderation_status
            if cabinet
            else None
        ),
        language,
    )

    lines = [
        f"👤 {specialist.display_name}",
    ]

    if result.promotion_priority > 0:
        lines.append(t("search_promoted_profile", language))

    if result.published_service is not None:
        lines.append(format_public_specialist_service(result.published_service, language))
    elif profession:
        lines.append(f"💼 {profession}")
        lines.append(t("specialist_service_price_agreed", language))
    if location_parts:
        lines.append(f"📍 {' • '.join(location_parts)}")
    lines.append(availability)
    lines.append(rating)
    if moderation:
        lines.append(moderation)

    if languages:
        lines.append(f"🌍 {', '.join(languages)}")

    if description:
        lines.extend(["", description])

    return "\n".join(lines)

def format_public_service_line(title: str, delivery: ServiceDelivery | None, language: str) -> str:
    if delivery is None:
        return f"• {title}"
    formats = service_formats_text(delivery.formats, language)
    area = public_safe_description(delivery.area or "")
    radius = (
        t("specialist_service_coverage_label", language).format(radius=delivery.coverage_radius_km)
        if delivery.coverage_radius_km is not None else ""
    )
    coverage = " · ".join(part for part in (formats, area, radius) if part)
    return f"• {title} — {coverage}"


def format_public_specialist_service(service: PublishedSpecialistService, language: str) -> str:
    base = format_public_service_line(service.title, read_service_delivery(service.extra_metadata), language)
    low = service.price_from
    high = service.price_to
    if (low is None and high is None) or not service.currency:
        return f"{base} · {t('specialist_service_price_agreed', language)}"

    if low is None:
        amount = t("specialist_service_price_up_to", language).format(amount=f"{high:.2f}")
    elif high is not None and high != low:
        amount = f"{low:.2f}–{high:.2f}"
    else:
        amount = f"{low:.2f}"

    unit = (service.price_unit or "").strip()
    if unit in {"service", "hour"}:
        unit = t(f"specialist_service_price_unit_{unit}", language)
    else:
        unit = public_safe_description(unit, limit=32)
    price = " ".join(part for part in (amount, service.currency, unit) if part)
    return f"{base} · {price}"


def format_public_card(
    card: SpecialistPublicCard, language: str, *, description: str | None = None,
) -> str:
    lines = [card.display_name]
    if card.is_promoted:
        lines.append(t("search_promoted_profile", language))
    if card.published_services:
        lines.append(t("search_services_label", language))
        lines.extend(format_public_specialist_service(service, language) for service in card.published_services)
    elif card.service_deliveries:
        lines.append(t("search_services_label", language))
        described_titles = set()
        for title, delivery in card.service_deliveries:
            described_titles.add(title)
            lines.append(format_public_service_line(title, delivery, language))
        lines.extend(f"• {title}" for title in card.service_titles if title not in described_titles)
    elif card.service_titles:
        lines.append(f"{t('search_services_label', language)}: {', '.join(card.service_titles)}")
    if card.profession_name or card.category_name:
        lines.append(f"💼 {card.profession_name or card.category_name}")

    if card.work_format == "remote" and not card.service_deliveries:
        lines.append(f"📍 {work_format_label('remote', language)}")
    else:
        place = ", ".join(part for part in (card.city_name, card.country_name) if part)
        work_format = work_format_label(card.work_format, language) if card.work_format and not card.service_deliveries else None
        location = " · ".join(part for part in (place, work_format) if part)
        if location:
            lines.append(f"📍 {location}")
        if card.distance_km is not None and card.work_format != "remote":
            lines.append(f"📍 {format_approximate_distance(card.distance_km, language)}")

    lines.append(public_availability_label(card.availability_status, language))
    if not card.published_services:
        lines.append(t("specialist_service_price_agreed", language))
    if card.experience_years is not None:
        lines.append(t("search_experience_years", language).format(years=card.experience_years))
    if card.skill_names:
        lines.append(
            f"{t('search_skills_label', language)}: "
            f"{', '.join(card.skill_names)}"
        )

    if card.languages:
        lines.append(
            f"{t('search_filter_language_label', language)}: "
            f"{', '.join(card.languages)}"
        )

    if card.reviews_count > 0:
        rating = f"{float(card.rating):.1f} ({card.reviews_count})"
    else:
        rating = t("search_no_reviews", language)
    lines.append(f"{t('search_rating', language)}: {rating}")

    description = public_safe_description(card.short_description if description is None else description)

    if description:
        lines.extend(["", description])

    return "\n".join(lines)

async def public_card_view(
    card: SpecialistPublicCard,
    language: str,
    results_page: int = 0,
    *,
    is_saved: bool = False,
    favorites_page: int | None = None,
    show_original: bool = False,
    linked_card: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    original = public_safe_description(card.short_description)
    description = original
    notice = ""
    button = None
    if original and show_original:
        button = InlineKeyboardButton(
            text=t("contact_show_translation_btn", language), callback_data="search_card_translate",
        )
    elif original:
        translated = public_safe_description(await translate_public_profile_description(original, language))
        if not translated:
            notice = t("search_card_translation_unavailable", language)
            button = InlineKeyboardButton(
                text=t("search_geo_retry", language), callback_data="search_card_translate",
            )
        elif translated != original:
            description = translated
            button = InlineKeyboardButton(
                text=t("contact_show_original_btn", language), callback_data="search_card_original",
            )

    text = format_public_card(card, language, description=description)
    if notice:
        text += "\n\n" + notice
    keyboard = card_keyboard(
        language, results_page, is_saved=is_saved, has_portfolio=card.has_portfolio,
        favorites_page=favorites_page, translation_button=button, linked_card=linked_card,
        professional_cabinet_id=card.professional_cabinet_id,
    )
    return text, keyboard


async def show_filters(callback: CallbackQuery, state: FSMContext):
    previous = await state.get_data()
    message = callback.message
    if message is not None and message.message_id in (previous.get("last_search_result_message_ids") or []):
        await collapse_search_results_to_callback_message(callback=callback, state=state)
    await state.update_data(
        search_category_source="filters",
        search_profession_multi=False,
    )
    data = await state.get_data()
    language = await get_search_language(state, callback)

    await show_tracked_search_menu(
        callback, state,
        format_search_filters_summary(data, language),
        search_filters_keyboard(data, language),
    )
    await state.set_state(SpecialistSearchFSM.choosing_filters)
    await callback.answer()


async def render_results(
    *,
    event: CallbackQuery | Message,
    state: FSMContext,
    page: int,
):
    search_state = await state.get_state()
    data = await state.get_data()
    from_button = isinstance(event, CallbackQuery)
    source_message = event.message if from_button else event
    platform_user_id = event.from_user.id if event.from_user else None
    language = normalize_language(data.get("user_language") or getattr(event.from_user, "language_code", None))
    if platform_user_id is None:
        text = t("auth_required_start", language)
        if from_button:
            await event.answer(text, show_alert=True)
        else:
            await event.answer(text)
        return

    processing_message = None
    if from_button:
        await event.answer(t("search_searching_specialists", language))
        if source_message is None:
            return
    else:
        processing_message = await event.answer(t("search_searching_specialists", language))

    messages_to_delete = [
        *(data.get("last_search_result_message_ids") or []),
        data.get("last_menu_message_id"),
        source_message.message_id,
    ]
    messages_to_delete = list(dict.fromkeys(
        int(message_id) for message_id in messages_to_delete if message_id
    ))

    search_data = data
    gps_point = data.get("search_active_gps_point")
    if data.get("location_state") == "gps" and gps_point and not data.get("country_wide"):
        search_data = {**data, "latitude": gps_point[0], "longitude": gps_point[1]}
    error_key = None
    try:
        async with get_session() as session:
            search_page = await (
                UserSearchService(
                    session
                ).search_results(
                    platform_user_id=(
                        platform_user_id
                    ),
                    data=search_data,
                    page=page,
                    fallback_language=(
                        language
                    ),
                    page_size=PER_PAGE,
                    include_published_service=True,
                    default_radius_km=(
                        DEFAULT_RADIUS_KM
                    ),
                )
            )
    except (UserSearchAccessError, UserSearchSelectionError) as error:
        error_key = (
            "auth_required_start" if isinstance(error, UserSearchAccessError)
            else "search_category_not_found"
        )
    finally:
        if processing_message is not None:
            await delete_telegram_messages(
                bot=source_message.bot, chat_id=source_message.chat.id,
                message_ids=[processing_message.message_id],
            )

    if await state.get_state() != search_state or await state.get_data() != data:
        return
    if error_key is not None:
        await source_message.answer(t(error_key, language))
        return

    language = search_page.actor.language
    filters = search_page.filters
    page = search_page.page
    visible_results = list(
        search_page.visible_results
    )
    total_count = search_page.total_count
    has_next = search_page.has_next
    saved_professional_cabinet_ids = set(
        search_page
        .saved_professional_cabinet_ids
    )

    if (
        data.get("location_state")
        != filters.location_state
    ):
        await state.update_data(
            location_state=(
                filters.location_state
            ),
        )
        data["location_state"] = (
            filters.location_state
        )

    logger.info(
        (
            "search_results_rendered "
            "telegram_id=%s results=%s "
            "page=%s has_geo=%s city_id=%s "
            "category_id=%s profession_id=%s "
            "sort_by=%s"
        ),
        platform_user_id,
        len(visible_results),
        page,
        filters.has_geo,
        filters.city_id,
        filters.category_id,
        filters.profession_id,
        filters.sort_by,
    )

    await state.update_data(
        results_page=page,
        result_service_title_query=getattr(filters, "service_title_query", None),
        selected_service_title_query=None,
        selected_specialist_id=None,
        selected_professional_cabinet_id=None,
        selected_profession_id=None,
        selected_card_has_portfolio=False,
        selected_card_favorites_page=None,
        result_specialist_ids=[
            str(item.specialist.id)
            for item in visible_results
        ],
        result_professional_cabinet_ids=[
            (
                str(
                    item
                    .professional_cabinet.id
                )
                if item.professional_cabinet
                else None
            )
            for item in visible_results
        ],
        result_profession_ids=[
            (
                str(
                    item
                    .professional_cabinet
                    .profession_id
                )
                if item.professional_cabinet
                else None
            )
            for item in visible_results
        ],
        result_distances=[
            item.distance_km
            for item in visible_results
        ],
    )

    if not visible_results:
        text = format_empty_results_text(
            data,
            language,
        )
        keyboard = empty_results_keyboard(
            data,
            language,
        )
    else:
        start_number = (
            page * PER_PAGE + 1
        )
        header = format_results_header(
            data=data,
            language=language,
            page=page,
            visible_count=len(
                visible_results
            ),
            total_count=total_count,
        )
        text = header
        keyboard = (
            results_navigation_keyboard(
                page=page,
                has_next=has_next,
                language=language,
            )
        )

    await state.set_state(SpecialistSearchFSM.viewing_results)

    if from_button and not visible_results:
        empty_message = await show_callback_message(event, text, keyboard)
        keep_ids = {source_message.message_id, empty_message.message_id}
        await delete_telegram_messages(
            bot=source_message.bot, chat_id=source_message.chat.id,
            message_ids=[message_id for message_id in messages_to_delete if message_id not in keep_ids],
            clear_keyboard_on_failure=True,
        )
        await state.update_data(
            last_menu_message_id=None, last_search_result_message_ids=[empty_message.message_id],
        )
        return

    await delete_telegram_messages(
        bot=source_message.bot, chat_id=source_message.chat.id,
        message_ids=messages_to_delete,
        clear_keyboard_on_failure=True,
    )
    await state.update_data(last_menu_message_id=None, last_search_result_message_ids=[])

    if not visible_results:
        empty_message = await source_message.answer(text, reply_markup=keyboard)
        await state.update_data(last_search_result_message_ids=[empty_message.message_id])
        return

    header_message = await source_message.answer(text)
    rendered_message_ids = [header_message.message_id]
    for index, result in enumerate(visible_results):
        card_message = await source_message.answer(
            format_specialist_result(result, start_number + index, language),
            reply_markup=result_card_keyboard(
                index, language,
                is_saved=bool(
                    result.professional_cabinet
                    and result.professional_cabinet.id in saved_professional_cabinet_ids
                ),
            ),
        )
        rendered_message_ids.append(card_message.message_id)

    page_count = max(1, (total_count + PER_PAGE - 1) // PER_PAGE)
    navigation_message = await source_message.answer(
        t("search_results_page_label", language).format(page=page + 1, total=page_count),
        reply_markup=keyboard,
    )
    rendered_message_ids.append(navigation_message.message_id)
    await state.update_data(last_search_result_message_ids=rendered_message_ids)


@search_router.callback_query(F.data.in_({"M_FIND", "search_start"}))
async def start_search(
    callback: CallbackQuery,
    state: FSMContext,
):
    async with main_menu_transition_lock(state):
        if callback.data == "M_FIND":
            menu_id = (await state.get_data()).get("last_menu_message_id")
            if menu_id and menu_id != callback.message.message_id:
                await callback.answer()
                await delete_telegram_messages(
                    bot=callback.bot,
                    chat_id=callback.message.chat.id,
                    message_ids=[callback.message.message_id],
                )
                return

        await callback.answer()
        previous = await state.get_data()
        await state.clear()
        saved_marketplace_searches = previous.get(MARKETPLACE_SEARCH_HISTORY)
        if saved_marketplace_searches:
            await state.update_data(**{MARKETPLACE_SEARCH_HISTORY: saved_marketplace_searches})

        async with get_session() as session:
            actor = await UserSearchService(
                session
            ).open_search(
                platform_user_id=(
                    callback.from_user.id
                ),
                fallback_language=(
                    callback.from_user.language_code
                ),
                source=callback.data,
            )

        language = actor.language

        await state.update_data(
            user_language=language,
            category_id=None,
            category_name=None,
            country_wide=False,
            profession_id=None,
            profession_name=None,
            country_id=None,
            city_id=None,
            city_name=None,
            latitude=None,
            longitude=None,
            radius_km=DEFAULT_RADIUS_KM,
            work_format=None,
            language_code=None,
            location_state=None,
            sort_by="distance",
            page=0,
            search_category_source="start",
        )

        await show_search_start(callback, state, language)


async def show_search_start(
    callback: CallbackQuery, state: FSMContext, language: str,
) -> Message:
    data = await state.get_data()
    text = t("search_start_screen", language)
    location = ", ".join(part for part in (data.get("city_name"), data.get("country_name")) if part)
    if data.get("location_state") == "without":
        location = t("search_location_without", language)
    elif location and data.get("location_state") == "gps" and data.get("search_active_gps_point"):
        location = f"{t('search_geo_point_scope', language)} · {location}"
    if location:
        text += "\n\n" + t("search_filter_location", language) + " " + location
    menu_message = await show_callback_message(callback, text, search_start_keyboard(language))
    updates = {"last_menu_message_id": menu_message.message_id}
    if data.get("search_location_from_start"):
        updates["search_location_from_start"] = False
    await state.update_data(**updates)
    await state.set_state(SpecialistSearchFSM.entering_text_query)
    return menu_message


@search_router.callback_query(F.data == "SEARCH_AI")
async def ask_text_search_query(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)

    menu_message = await show_callback_message(
        callback,
        t(
            "search_text_query_prompt",
            language,
        ),
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=t("search_choose_category_btn", language),
                        callback_data="search_filter_category",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=t("search_menu", language),
                        callback_data="search_menu",
                    )
                ],
            ]
        ),
    )
    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )
    await state.set_state(SpecialistSearchFSM.entering_text_query)
    await callback.answer()

@search_router.callback_query(F.data == "SEARCH_HISTORY")
async def show_search_history(callback: CallbackQuery, state: FSMContext):
    fallback_language = await get_search_language(state, callback)
    async with get_session() as session:
        action = await UserSearchService(session).list_history(
            platform_user_id=callback.from_user.id, fallback_language=fallback_language, limit=5,
        )
    language = action.actor.language
    history_items = action.result
    lines = [t("search_history_title", language)]
    for index, item in enumerate(history_items, start=1):
        lines.extend(["", t("search_history_item", language).format(
            number=index, query=format_search_history_item(item, language),
        )])
        if item.get("source"):
            source = " ".join(item["source"].split())[:160]
            lines.append(t("search_history_source", language).format(query=source))
    text = "\n".join(lines) if history_items else t("search_history_empty", language)
    await callback.answer()
    menu = await show_callback_message(callback, text, search_history_keyboard(language, history_items))
    await state.update_data(last_menu_message_id=menu.message_id)
    await state.set_state(SpecialistSearchFSM.viewing_history)


@search_router.callback_query(F.data.startswith("search_history_repeat:"))
async def repeat_search_history(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    if await state.get_state() != SpecialistSearchFSM.viewing_history.state:
        await callback.answer(t("search_history_unavailable", language), show_alert=True)
        return
    try:
        event_id = UUID((callback.data or "").partition(":")[2])
        async with get_session() as session:
            action = await UserSearchService(session).restore_history(
                platform_user_id=callback.from_user.id, event_id=event_id, fallback_language=language,
            )
    except (ValueError, UserSearchAccessError):
        await callback.answer(t("search_history_unavailable", language), show_alert=True)
        return
    async with main_menu_transition_lock(state):
        if await state.get_state() != SpecialistSearchFSM.viewing_history.state:
            await callback.answer(t("search_history_unavailable", language), show_alert=True)
            return
        await state.update_data(
            **{key: value for key, value in action.result.items() if key != 'resume_page'},
            user_language=action.actor.language,
            search_geo_candidates=[], search_pending_gps_point=None, search_active_gps_point=None, page=0,
        )
        await state.set_state(SpecialistSearchFSM.choosing_filters)
    await render_results(event=callback, state=state, page=0)


# MARKETPLACE_SPECIALIST_SRCH_01_TEXT
# MARKETPLACE_SPECIALIST_NAV_02
@search_router.callback_query(F.data == "search_history_resume")
async def resume_last_search(callback: CallbackQuery, state: FSMContext, *, open_start_if_missing: bool = False):
    language = await get_search_language(state, callback)
    try:
        async with get_session() as session:
            action = await UserSearchService(session).restore_history(
                platform_user_id=callback.from_user.id, event_id=None, fallback_language=language,
            )
    except (UserSearchSelectionError, UserSearchAccessError):
        if open_start_if_missing:
            await start_search(callback, state)
        else:
            await callback.answer(t("search_history_unavailable", language), show_alert=True)
        return

    filters = dict(action.result)
    page = filters.pop("resume_page", 0)
    await state.update_data(
        **filters, user_language=action.actor.language, search_geo_candidates=[],
        search_pending_gps_point=None, search_active_gps_point=None,
        search_profession_multi=False, page=page,
    )
    await state.set_state(SpecialistSearchFSM.choosing_filters)
    await render_results(event=callback, state=state, page=page)


@search_router.message(SpecialistSearchFSM.entering_text_query)
async def receive_text_search_query(
    message: Message,
    state: FSMContext,
):
    data = await state.get_data()
    fallback_language = (
        await get_search_language(
            state,
            message,
        )
    )
    raw_query = message.text or ""

    try:
        async with get_session() as session:
            action = await UserSearchService(
                session
            ).search_text(
                platform_user_id=(
                    message.from_user.id
                    if message.from_user
                    else None
                ),
                query=raw_query,
                fallback_language=(
                    fallback_language
                ),
                limit=10,
            )
    except UserSearchQueryError:
        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                message.message_id
            ],
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "search_text_query_too_short",
                    fallback_language,
                ),
                reply_markup=(
                    search_start_keyboard(
                        fallback_language
                    )
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message_id
            ),
        )
        return

    language = action.actor.language
    search_result = action.result
    parsed_query = search_result.parsed_query
    query = parsed_query.original_query
    professions = list(search_result.professions[:PER_PAGE])
    service_title_query = getattr(search_result, "service_title_query", None)

    location = {}
    if (parsed_query.city_id or parsed_query.country_id or parsed_query.unresolved_city
            or not data.get("location_state")):
        location = dict(
            city_id=str(parsed_query.city_id) if parsed_query.city_id else None,
            city_name=parsed_query.city_name,
            country_id=str(parsed_query.country_id) if parsed_query.country_id else None,
            country_name=parsed_query.country_name,
            latitude=parsed_query.latitude,
            longitude=parsed_query.longitude,
            country_wide=False,
            search_active_gps_point=None,
            location_state="city" if parsed_query.city_id else "without",
        )

    await state.update_data(
        search_text_query=query,
        service_title_query=service_title_query,
        profession_ids=[
            str(profession.id)
            for profession in professions
        ],
        selected_profession_ids=[],
        selected_profession_names=[],
        **location,
        profession_page=0,
        search_profession_multi=False,
        category_id=None, category_name=None, profession_id=None, profession_name=None,
    )

    if service_title_query:
        if parsed_query.unresolved_city and service_title_query != query:
            menu = await edit_or_replace_tracked_menu_message(
                message=message, menu_message_id=data.get("last_menu_message_id"),
                delete_source_message=True,
                text=t("search_task_city_unresolved", language).format(city=parsed_query.unresolved_city)
                + "\n\n" + t("search_location_city_prompt", language),
                reply_markup=search_city_input_keyboard(language),
            )
            await state.update_data(last_menu_message_id=menu, search_geo_candidates=[], search_geo_candidate_offset=0)
            await state.set_state(SpecialistSearchFSM.entering_location_query)
        else:
            await render_results(event=message, state=state, page=0)
        return

    if not professions:
        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                message.message_id
            ],
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "search_text_query_no_matches",
                    language,
                ).format(
                    query=query
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=t(
                                    (
                                        "search_choose_"
                                        "category_btn"
                                    ),
                                    language,
                                ),
                                callback_data=(
                                    "search_filter_category"
                                ),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_menu",
                                    language,
                                ),
                                callback_data=(
                                    "search_menu"
                                ),
                            )
                        ],
                    ]
                ),
            )
        )

        await state.set_state(
            SpecialistSearchFSM.choosing_filters
        )
        await state.update_data(
            last_menu_message_id=(
                menu_message_id
            ),
        )
        return

    task_code = search_result.task_code
    if task_code or parsed_query.unresolved_city:
        visible = professions[:5]
        if task_code:
            task = t(f"search_task_{task_code}", language)
            key = "search_task_confirm_at" if parsed_query.city_name else "search_task_confirm"
            prompt = t(key, language).format(task=task, city=parsed_query.city_name or "")
        else:
            prompt = t("search_text_query_matches", language).format(query=parsed_query.profession_query)
        if parsed_query.unresolved_city:
            prompt += "\n\n" + t("search_task_city_unresolved", language).format(city=parsed_query.unresolved_city)
        rows = [
            [InlineKeyboardButton(text=item_name(profession, language), callback_data=f"search_profession:{index}")]
            for index, profession in enumerate(visible)
        ]
        rows.extend([
            [InlineKeyboardButton(text=t("search_choose_category_btn", language), callback_data="search_filter_category")],
            [InlineKeyboardButton(text=t("search_write_query_btn", language), callback_data="SEARCH_AI")],
            [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
        ])
        menu = await edit_or_replace_tracked_menu_message(
            message=message, menu_message_id=data.get("last_menu_message_id"),
            delete_source_message=True, text=prompt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await state.update_data(last_menu_message_id=menu, profession_ids=[str(item.id) for item in visible])
        await state.set_state(SpecialistSearchFSM.choosing_profession)
        return

    if len(professions) == 1:
        profession = professions[0]

        await state.update_data(
            category_id=str(
                profession.category_id
            ),
            profession_id=str(
                profession.id
            ),
            profession_name=item_name(
                profession,
                language,
            ),
            selected_profession_ids=[
                str(profession.id)
            ],
            selected_profession_names=[
                item_name(
                    profession,
                    language,
                )
            ],
            page=0,
        )
        await render_results(
            event=message,
            state=state,
            page=0,
        )
        return

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=[
            message.message_id
        ],
    )

    menu_message_id = (
        await edit_or_replace_tracked_menu_message(
            message=message,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=t(
                "search_text_query_matches",
                language,
            ).format(
                query=query
            ),
            reply_markup=profession_keyboard(
                professions=professions,
                page=0,
                language=language,
                selected_ids=set(),
            ),
        )
    )

    await state.set_state(
        SpecialistSearchFSM.choosing_profession
    )
    await state.update_data(
        last_menu_message_id=(
            menu_message_id
        ),
    )

@search_router.callback_query(F.data == "search_filters")
async def back_to_search_filters(callback: CallbackQuery, state: FSMContext):
    await show_filters(callback, state)

@search_router.callback_query(F.data == "search_advanced_filters")
async def open_advanced_search_filters(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)

    await show_tracked_search_menu(
        callback, state,
        t("search_advanced_filters", language),
        search_advanced_filters_keyboard(language),
    )
    await callback.answer()

@search_router.callback_query(F.data == "search_filter_category")
async def open_category_filter(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)
    selected_ids = list(
        data.get("selected_profession_ids") or []
    )
    selected_names = list(
        data.get("selected_profession_names") or []
    )
    async with get_session() as session:
        action = await UserSearchService(
            session
        ).list_categories(
            platform_user_id=None,
            fallback_language=language,
            limit=100,
        )

    categories = action.result
    language = action.actor.language

    if not categories:
        await callback.answer()

        menu_message = await show_tracked_search_menu(
            callback, state,
            t(
                "search_categories_missing",
                language,
            ),
            (
                search_filters_keyboard(
                    data,
                    language,
                )
                if data.get(
                    "search_category_source"
                ) == "filters"
                else search_start_keyboard(
                    language
                )
            ),
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message.message_id
            ),
        )
        return

    await state.update_data(
        category_ids=[str(category.id) for category in categories],
        category_page=0,
    )

    await show_tracked_search_menu(
        callback, state,
        category_selection_text(
            language,
            selected_names,
        ),
        paged_keyboard(
            items=categories,
            item_prefix="search_category",
            page_prefix="search_categories_page",
            page=0,
            language=language,
            back_callback=(
                "search_filters"
                if data.get("search_category_source")
                == "filters"
                else "search_return_to_start"
            ),
            back_text_key=(
                "search_back_to_filters_btn"
                if data.get("search_category_source")
                == "filters"
                else "search_back"
            ),
            page_size=CATEGORY_PAGE_SIZE,
            extra_rows=category_selection_rows(
                language,
                selected_ids,
            ),
            selected_item_id=data.get("category_id"),
        ),
    )
    await state.set_state(SpecialistSearchFSM.choosing_category)
    await callback.answer()


@search_router.callback_query(
    F.data.startswith("search_categories_page:")
)
async def paginate_categories(
    callback: CallbackQuery,
    state: FSMContext,
):
    page = callback_index(callback)
    if page is None:
        await callback.answer()
        return

    data = await state.get_data()
    language = await get_search_language(
        state,
        callback,
    )
    selected_ids = list(
        data.get("selected_profession_ids") or []
    )
    selected_names = list(
        data.get("selected_profession_names") or []
    )

    async with get_session() as session:
        action = await UserSearchService(
            session
        ).list_categories(
            platform_user_id=None,
            fallback_language=language,
            limit=100,
        )

    categories = action.result
    language = action.actor.language

    await state.update_data(
        category_ids=[
            str(category.id)
            for category in categories
        ],
        category_page=page,
    )

    await show_tracked_search_menu(
        callback, state,
        category_selection_text(
            language,
            selected_names,
        ),
        paged_keyboard(
            items=categories,
            item_prefix="search_category",
            page_prefix="search_categories_page",
            page=page,
            language=language,
            back_callback=(
                "search_filters"
                if data.get("search_category_source")
                == "filters"
                else "search_return_to_start"
            ),
            back_text_key=(
                "search_back_to_filters_btn"
                if data.get("search_category_source")
                == "filters"
                else "search_back"
            ),
            page_size=CATEGORY_PAGE_SIZE,
            extra_rows=category_selection_rows(
                language,
                selected_ids,
            ),
            selected_item_id=data.get("category_id"),
        ),
    )
    await callback.answer()

@search_router.callback_query(F.data.startswith("search_category:"))
async def choose_category(callback: CallbackQuery, state: FSMContext):
    index = callback_index(callback)
    data = await state.get_data()
    language = await get_search_language(state, callback)
    category_ids = data.get("category_ids") or []

    if (
        index is None
        or index < 0
        or index >= len(category_ids)
    ):
        await callback.answer()
        return

    try:
        async with get_session() as session:
            action = await UserSearchService(
                session
            ).select_category(
                platform_user_id=(
                    callback.from_user.id
                ),
                category_id=category_ids[index],
                fallback_language=language,
            )
    except UserSearchSelectionError:
        selection = None
    else:
        selection = action.result
        language = action.actor.language

    if not selection:
        await callback.answer(
            t(
                "search_category_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    same_category = data.get("category_id") == str(selection.category_id)
    await state.update_data(
        selected_profession_ids=data.get("selected_profession_ids", []) if same_category else [],
        selected_profession_names=data.get("selected_profession_names", []) if same_category else [],
        category_id=str(selection.category_id),
        category_name=selection.category_name,
        profession_id=None,
        profession_name=None,
        service_title_query=None,
        page=0,
    )

    await show_profession_picker(callback, state)


@search_router.callback_query(F.data == "search_filter_profession")
async def open_profession_filter(callback: CallbackQuery, state: FSMContext):
    await state.update_data(search_profession_multi=False)
    await show_profession_picker(callback, state)


@search_router.callback_query(F.data == "search_profession_multi")
async def open_multiple_professions(callback: CallbackQuery, state: FSMContext):
    await state.update_data(search_profession_multi=True)
    await show_profession_picker(callback, state)


async def show_profession_picker(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(
        state,
        callback,
    )
    category_id = (
        UUID(data["category_id"])
        if data.get("category_id")
        else None
    )

    professions = (
        await load_search_profession_options(
            category_id=category_id,
            language=language,
        )
    )

    if not professions:
        await callback.answer(
            t(
                "search_professions_missing",
                language,
            ),
            show_alert=True,
        )
        return

    selected_ids = list(
        data.get("selected_profession_ids") or []
    )
    selected_names = list(
        data.get("selected_profession_names") or []
    )

    await state.update_data(
        profession_ids=[
            str(profession.id)
            for profession in professions
        ],
        selected_profession_ids=selected_ids,
        selected_profession_names=selected_names,
        profession_page=0,
    )

    await show_tracked_search_menu(
        callback, state,
        profession_selection_text(language, selected_ids) if data.get("search_profession_multi")
        else t("search_choose_profession", language),
        profession_keyboard(
            multiple=bool(data.get("search_profession_multi")),
            professions=professions,
            page=0,
            language=language,
            selected_ids=set(selected_ids),
            show_filters_back=(
                data.get("search_category_source")
                == "filters"
            ),
        ),
    )
    await state.set_state(
        SpecialistSearchFSM.choosing_profession
    )
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_professions_page:"))
async def paginate_professions(callback: CallbackQuery, state: FSMContext):
    page = callback_index(callback)
    if page is None or page < 0 or await state.get_state() != SpecialistSearchFSM.choosing_profession.state:
        await callback.answer()
        return

    data = await state.get_data()
    language = await get_search_language(state, callback)
    category_id = UUID(data["category_id"]) if data.get("category_id") else None

    professions = (
        await load_search_profession_options(
            category_id=category_id,
            language=language,
        )
    )
    if page * PER_PAGE >= len(professions):
        await callback.answer()
        return
    await state.update_data(
        profession_ids=[str(item.id) for item in professions],
        profession_page=page,
    )

    await show_tracked_search_menu(
        callback, state,
        profession_selection_text(language, data.get("selected_profession_ids"))
        if data.get("search_profession_multi") else t("search_choose_profession", language),
        profession_keyboard(
            multiple=bool(data.get("search_profession_multi")),
            professions=professions,
            page=page,
            language=language,
            selected_ids=set(
                data.get("selected_profession_ids") or []
            ),
            show_filters_back=(
                data.get("search_category_source")
                == "filters"
            ),
        ),
    )
    await callback.answer()


@search_router.callback_query(
    F.data == "search_professions_select_all"
)
async def select_all_professions(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    if not data.get("search_profession_multi") or await state.get_state() != SpecialistSearchFSM.choosing_profession.state:
        await callback.answer()
        return
    language = await get_search_language(
        state,
        callback,
    )
    category_id = (
        UUID(data["category_id"])
        if data.get("category_id")
        else None
    )
    page = int(
        data.get("profession_page") or 0
    )

    professions = (
        await load_search_profession_options(
            category_id=category_id,
            language=language,
        )
    )

    selected_ids = list(
        data.get("selected_profession_ids") or []
    )
    selected_names = list(
        data.get("selected_profession_names") or []
    )

    start = page * PER_PAGE
    for profession in professions[start:start + PER_PAGE]:
        profession_id = str(profession.id)

        if profession_id in selected_ids:
            continue

        selected_ids.append(profession_id)
        selected_names.append(
            item_name(
                profession,
                language,
            )
        )

    await state.update_data(
        profession_ids=[
            str(profession.id)
            for profession in professions
        ],
        selected_profession_ids=selected_ids,
        selected_profession_names=selected_names,
        profession_page=page,
    )

    await show_tracked_search_menu(
        callback, state,
        profession_selection_text(
            language,
            selected_ids,
        ),
        profession_keyboard(
            multiple=True,
            professions=professions,
            page=page,
            language=language,
            selected_ids=set(selected_ids),
            show_filters_back=(
                data.get("search_category_source")
                == "filters"
            ),
        ),
    )
    await callback.answer()

@search_router.callback_query(F.data.startswith("search_profession_toggle:"))
async def toggle_profession(callback: CallbackQuery, state: FSMContext):
    index = callback_index(callback)
    data = await state.get_data()
    if not data.get("search_profession_multi") or await state.get_state() != SpecialistSearchFSM.choosing_profession.state:
        await callback.answer()
        return
    language = await get_search_language(state, callback)
    profession_ids = data.get("profession_ids") or []

    if (
        index is None
        or index < 0
        or index >= len(profession_ids)
    ):
        await callback.answer()
        return

    profession_id = profession_ids[index]
    selected_ids = list(data.get("selected_profession_ids") or [])
    selected_names = list(data.get("selected_profession_names") or [])

    category_id = data.get(
        "category_id"
    )

    try:
        async with get_session() as session:
            action = await UserSearchService(
                session
            ).select_profession(
                platform_user_id=None,
                profession_id=profession_id,
                category_id=category_id,
                fallback_language=language,
            )
    except UserSearchSelectionError:
        selection = None
    else:
        selection = action.result
        language = action.actor.language

    if not selection:
        await callback.answer(
            t(
                "search_profession_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    profession_name = (
        selection.profession_name
    )

    if profession_id in selected_ids:
        remove_index = selected_ids.index(profession_id)
        selected_ids.pop(remove_index)
        if remove_index < len(selected_names):
            selected_names.pop(remove_index)
    else:
        selected_ids.append(profession_id)
        selected_names.append(profession_name)

    await state.update_data(
        selected_profession_ids=selected_ids,
        selected_profession_names=selected_names,
        profession_page=int(data.get("profession_page") or 0),
    )

    page = int(
        data.get("profession_page") or 0
    )

    professions = (
        await load_search_profession_options(
            category_id=category_id,
            language=language,
        )
    )

    await state.update_data(profession_ids=[str(item.id) for item in professions])
    await show_tracked_search_menu(
        callback, state,
        profession_selection_text(language, selected_ids),
        profession_keyboard(
            multiple=True,
            professions=professions,
            page=page,
            language=language,
            selected_ids=set(selected_ids),
            show_filters_back=(
                data.get("search_category_source")
                == "filters"
            ),
        ),
    )
    await callback.answer()


@search_router.callback_query(F.data == "search_professions_reset")
async def reset_selected_professions(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("search_profession_multi") or await state.get_state() != SpecialistSearchFSM.choosing_profession.state:
        await callback.answer()
        return
    language = await get_search_language(state, callback)
    category_id = UUID(data["category_id"]) if data.get("category_id") else None
    page = int(data.get("profession_page") or 0)

    await state.update_data(
        selected_profession_ids=[],
        selected_profession_names=[],
        profession_id=None,
        profession_name=None,
    )

    professions = (
        await load_search_profession_options(
            category_id=category_id,
            language=language,
        )
    )

    await state.update_data(profession_ids=[str(item.id) for item in professions])
    await show_tracked_search_menu(
        callback, state,
        profession_selection_text(language, []),
        profession_keyboard(
            multiple=True,
            professions=professions,
            page=page,
            language=language,
            selected_ids=set(),
            show_filters_back=(
                data.get("search_category_source")
                == "filters"
            ),
        ),
    )
    await callback.answer()


@search_router.callback_query(F.data == "search_professions_apply")
async def apply_selected_professions(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_ids = list(data.get("selected_profession_ids") or [])
    selected_names = list(data.get("selected_profession_names") or [])
    language = await get_search_language(state, callback)

    if not selected_ids:
        await callback.answer(
            t("search_selected_directions_required", language),
            show_alert=True,
        )
        return

    await state.update_data(
        profession_id=selected_ids[0],
        profession_name=", ".join(selected_names),
        selected_profession_ids=selected_ids,
        selected_profession_names=selected_names,
        page=0,
    )
    await render_results(event=callback, state=state, page=0)

@search_router.callback_query(F.data.startswith("search_profession:"))
async def choose_profession(callback: CallbackQuery, state: FSMContext):
    index = callback_index(callback)
    data = await state.get_data()
    language = await get_search_language(state, callback)
    profession_ids = data.get("profession_ids") or []
    if data.get("search_profession_multi") or await state.get_state() != SpecialistSearchFSM.choosing_profession.state:
        await callback.answer()
        return

    if (
        index is None
        or index < 0
        or index >= len(profession_ids)
    ):
        await callback.answer()
        return

    await open_single_profession_result(callback, state, profession_ids[index], data.get("category_id"), language)


async def open_single_profession_result(callback, state, profession_id, category_id, language):
    try:
        async with get_session() as session:
            action = await UserSearchService(
                session
            ).select_profession(
                platform_user_id=(
                    callback.from_user.id
                ),
                profession_id=profession_id,
                category_id=category_id,
                fallback_language=language,
            )
    except UserSearchSelectionError:
        selection = None
    else:
        selection = action.result
        language = action.actor.language

    if not selection:
        await callback.answer(
            t(
                "search_profession_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        profession_id=str(selection.profession_id),
        profession_name=selection.profession_name,
        category_id=str(selection.category_id),
        search_profession_multi=False,
        selected_profession_ids=[str(selection.profession_id)],
        selected_profession_names=[selection.profession_name],
        service_title_query=None,
        page=0,
    )
    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_filter_location")
async def open_location_filter(
    callback: CallbackQuery,
    state: FSMContext,
):
    await callback.answer()
    fallback_language = (
        await get_search_language(
            state,
            callback,
        )
    )

    async with get_session() as session:
        actor = await UserSearchService(
            session
        ).open_location_filter(
            platform_user_id=(
                callback.from_user.id
            ),
            fallback_language=(
                fallback_language
            ),
            source="search_filter",
        )

    language = actor.language
    data = await state.get_data()
    from_search_start = bool(data.get("search_location_from_start")) or (
        await state.get_state() == SpecialistSearchFSM.entering_text_query.state
    )
    await state.update_data(search_location_from_start=from_search_start, search_pending_gps_point=None)
    await state.set_state(SpecialistSearchFSM.choosing_filters)
    await show_tracked_search_menu(
        callback, state, t("search_location_prompt", language),
        search_location_keyboard(language, from_search_start=from_search_start),
    )


@search_router.callback_query(F.data == "search_location_back_to_start")
async def back_from_location_to_search_start(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    await callback.answer()
    await show_search_start(callback, state, language)


def search_city_input_keyboard(language: str, *, back_to_location: bool = True) -> InlineKeyboardMarkup:
    key = "search_back" if back_to_location else "search_back_to_filters_btn"
    route = "search_filter_location" if back_to_location else "search_filters"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t(key, language), callback_data=route)],
        [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
    ])


@search_router.callback_query(F.data == "search_location_city")
async def start_location_city_search(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    menu = await show_callback_message(
        callback, t("search_location_city_prompt", language), search_city_input_keyboard(language),
    )
    await state.update_data(
        last_menu_message_id=menu.message_id, search_geo_candidates=[], search_geo_candidate_offset=0,
        search_pending_gps_point=None,
    )
    await state.set_state(SpecialistSearchFSM.entering_location_query)
    await callback.answer()

@search_router.callback_query(F.data == "search_location_without")
async def choose_search_without_location(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    data = await state.get_data()

    await state.update_data(
        location_state="without",
        country_id=None,
        country_name=None,
        city_id=None,
        city_name=None,
        latitude=None,
        longitude=None,
        country_wide=False,
        search_pending_gps_point=None,
        search_active_gps_point=None,
        page=0,
    )

    if data.get("search_location_from_start"):
        await callback.answer()
        await show_search_start(callback, state, language)
        return
    await render_results(event=callback, state=state, page=0)

@search_router.message(SpecialistSearchFSM.entering_location_query)
async def receive_location_query(
    message: Message,
    state: FSMContext,
):
    if message.location is not None:
        await delete_telegram_messages(
            bot=message.bot, chat_id=message.chat.id, message_ids=[message.message_id],
        )
        return

    data = await state.get_data()
    fallback_language = (
        await get_search_language(
            state,
            message,
        )
    )
    raw_query = message.text or ""

    try:
        async with get_session() as session:
            action = await (
                UserSearchLocationService(
                    session
                ).search_places(
                    platform_user_id=(
                        message.from_user.id
                        if message.from_user
                        else None
                    ),
                    query=raw_query,
                    fallback_language=(
                        fallback_language
                    ),
                    limit=8,
                )
            )
    except UserSearchLocationError:
        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                message.message_id
            ],
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    (
                        "search_location_"
                        "query_too_short"
                    ),
                    fallback_language,
                ),
                reply_markup=search_city_input_keyboard(fallback_language),
            )
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message_id
            ),
        )
        return
    except GeoServiceError as exc:
        logger.warning(
            (
                "search_geo_query_failed "
                "telegram_id=%s error=%s"
            ),
            (
                message.from_user.id
                if message.from_user
                else None
            ),
            exc,
        )

        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                message.message_id
            ],
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    "search_geo_provider_error",
                    fallback_language,
                ),
                reply_markup=(
                    search_geo_empty_keyboard(
                        fallback_language
                    )
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message_id
            ),
        )
        return

    language = action.actor.language
    candidates = action.result

    logger.info(
        (
            "search_geo_query_completed "
            "telegram_id=%s candidates=%s"
        ),
        (
            message.from_user.id
            if message.from_user
            else None
        ),
        len(candidates),
    )

    if not candidates:
        await delete_telegram_messages(
            bot=message.bot,
            chat_id=message.chat.id,
            message_ids=[
                message.message_id
            ],
        )

        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=t(
                    (
                        "search_geo_candidates_"
                        "not_found"
                    ),
                    language,
                ),
                reply_markup=(
                    search_geo_empty_keyboard(
                        language
                    )
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message_id
            ),
        )
        return

    candidate_state = (
        dedupe_geo_candidate_states(
            [
                candidate.to_state()
                for candidate in candidates
            ],
            limit=8,
        )
    )

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=[
            message.message_id
        ],
    )

    menu_message_id = (
        await edit_or_replace_tracked_menu_message(
            message=message,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=t(
                "search_geo_candidates_prompt",
                language,
            ),
            reply_markup=(
                search_geo_candidates_keyboard(
                    candidate_state,
                    language,
                )
            ),
        )
    )

    await state.update_data(
        search_geo_candidates=candidate_state,
        search_geo_candidate_offset=0,
        last_menu_message_id=(
            menu_message_id
        ),
    )
    await state.set_state(
        SpecialistSearchFSM.choosing_geo_place
    )


def search_gps_wait_keyboard(language: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t("search_send_geo_btn", language), request_location=True)],
            [KeyboardButton(text=t("search_location_city", language)), KeyboardButton(text=t("cancel", language))],
        ],
        resize_keyboard=True,
    )


async def replace_search_gps_prompt(
    message: Message,
    state: FSMContext,
    *,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    delete_input: bool = True,
):
    data = await state.get_data()
    menu_id = await edit_or_replace_tracked_menu_message(
        message=message, menu_message_id=data.get("last_menu_message_id"),
        delete_source_message=delete_input, text=text, reply_markup=ReplyKeyboardRemove(),
    )
    await state.update_data(last_menu_message_id=menu_id)
    if keyboard is not None:
        menu_id = await edit_or_replace_tracked_menu_message(
            message=message, menu_message_id=menu_id, text=text, reply_markup=keyboard,
        )
        await state.update_data(last_menu_message_id=menu_id)


@search_router.callback_query(F.data == "search_location_geo")
async def start_location_geo_search(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    await callback.answer()
    async with main_menu_transition_lock(state):
        menu = await replace_callback_menu_message(
            callback=callback, text=t("search_geo_prompt", language),
            reply_markup=search_gps_wait_keyboard(language),
        )
        await state.update_data(last_menu_message_id=menu.message_id, search_pending_gps_point=None)
        await state.set_state(SpecialistSearchFSM.waiting_geo)


@search_router.message(SpecialistSearchFSM.waiting_geo)
async def receive_geo(message: Message, state: FSMContext):
    language = await get_search_language(state, message)
    location = message.location
    async with main_menu_transition_lock(state):
        if await state.get_state() != SpecialistSearchFSM.waiting_geo.state:
            if location is not None:
                await delete_telegram_messages(
                    bot=message.bot, chat_id=message.chat.id, message_ids=[message.message_id],
                )
            return
        data = await state.get_data()
        gps_menu_id = data.get("last_menu_message_id")
        if location is None:
            query = (message.text or "").strip()
            if query == t("cancel", language):
                await state.set_state(SpecialistSearchFSM.choosing_filters)
                await replace_search_gps_prompt(
                    message, state, text=t("search_location_prompt", language),
                    keyboard=search_location_keyboard(language, from_search_start=bool(data.get("search_location_from_start"))),
                )
                return
            if not query:
                menu_id = await edit_or_replace_tracked_menu_message(
                    message=message, menu_message_id=gps_menu_id, delete_source_message=True,
                    text=t("search_geo_prompt", language), reply_markup=search_gps_wait_keyboard(language),
                )
                await state.update_data(last_menu_message_id=menu_id)
                return

            await state.set_state(SpecialistSearchFSM.entering_location_query)
            manual_button = query == t("search_location_city", language)
            await replace_search_gps_prompt(
                message, state, text=t("search_location_city_prompt", language),
                keyboard=search_city_input_keyboard(language) if manual_button else None,
                delete_input=manual_button,
            )
            if manual_button:
                return

    if location is None:
        await receive_location_query(message, state)
        return

    failure_key = None
    candidates = []
    try:
        async with get_session() as session:
            action = await UserSearchLocationService(session).nearby_places(
                platform_user_id=message.from_user.id if message.from_user else None,
                latitude=location.latitude, longitude=location.longitude,
                fallback_language=language, limit=4,
            )
    except (GeoServiceError, UserSearchLocationError) as exc:
        logger.warning(
            "search_geo_nearby_failed telegram_id=%s error_type=%s",
            message.from_user.id if message.from_user else None, type(exc).__name__,
        )
        failure_key = "search_geo_provider_error"
    else:
        language = action.actor.language
        candidates = dedupe_geo_candidate_states(
            [candidate.to_state() for candidate in action.result], limit=4,
        )
        logger.info(
            "search_geo_nearby_completed telegram_id=%s candidates=%s",
            message.from_user.id if message.from_user else None, len(action.result),
        )
        if not candidates:
            failure_key = "search_geo_candidates_not_found"

    async with main_menu_transition_lock(state):
        current = await state.get_data()
        if (
            await state.get_state() != SpecialistSearchFSM.waiting_geo.state
            or current.get("last_menu_message_id") != gps_menu_id
        ):
            await delete_telegram_messages(
                bot=message.bot, chat_id=message.chat.id, message_ids=[message.message_id],
            )
            return

        if failure_key:
            await state.set_state(SpecialistSearchFSM.entering_location_query)
            await replace_search_gps_prompt(
                message, state,
                text=t(failure_key, language) + "\n\n" + t("search_location_city_prompt", language),
                keyboard=search_city_input_keyboard(language),
            )
            return

        await replace_search_gps_prompt(
            message, state,
            text=t("search_geo_candidates_prompt", language) + "\n\n" + t("search_geo_nearby_prompt", language),
            keyboard=search_geo_candidates_keyboard(candidates, language, use_gps_point=True),
        )
        await state.update_data(
            search_geo_candidates=candidates, search_geo_candidate_offset=0,
            search_pending_gps_point=(location.latitude, location.longitude),
        )
        await state.set_state(SpecialistSearchFSM.choosing_geo_place)


@search_router.callback_query(F.data == "search_geo_other")
async def search_geo_other_options(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    candidates = data.get("search_geo_candidates") or []
    offset = data.get("search_geo_candidate_offset", 0) + SEARCH_GEO_PAGE_SIZE
    if await state.get_state() == SpecialistSearchFSM.choosing_geo_place.state and offset < len(candidates):
        language = await get_search_language(state, callback)
        menu = await show_callback_message(
            callback, t("search_geo_candidates_prompt", language),
            search_geo_candidates_keyboard(
                candidates, language, offset=offset, use_gps_point=bool(data.get("search_pending_gps_point")),
            ),
        )
        await state.update_data(search_geo_candidate_offset=offset, last_menu_message_id=menu.message_id)
    await callback.answer()


@search_router.callback_query(F.data == "search_geo_retry")
async def search_geo_retry(callback: CallbackQuery, state: FSMContext):
    await start_location_city_search(callback, state)

@search_router.callback_query(F.data == "search_geo_use_point")
@search_router.callback_query(F.data.startswith("search_geo_place:"))
async def choose_search_geo_place(
    callback: CallbackQuery,
    state: FSMContext,
):
    use_gps_point = callback.data == "search_geo_use_point"
    data = await state.get_data()
    gps_point = data.get("search_pending_gps_point") if use_gps_point else None
    index = (0 if gps_point else None) if use_gps_point else callback_index(callback)
    fallback_language = (
        await get_search_language(
            state,
            callback,
        )
    )
    candidates = (
        data.get("search_geo_candidates")
        or []
    )

    if (
        index is None
        or index < 0
        or index >= len(candidates)
    ):
        await callback.answer(
            t(
                "search_geo_candidate_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    candidate = candidates[index]

    try:
        async with get_session() as session:
            action = await (
                UserSearchLocationService(
                    session
                ).confirm_place(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    candidate=candidate,
                    fallback_language=(
                        fallback_language
                    ),
                    source="search_filter",
                )
            )

        language = action.actor.language
        place = action.result

        logger.info(
            (
                "search_geo_place_confirmed "
                "telegram_id=%s city_id=%s "
                "country_id=%s"
            ),
            callback.from_user.id,
            place.city_id,
            place.country_id,
        )

    except RateLimitError as exc:
        logger.warning(
            (
                "search_geo_change_rate_limited "
                "telegram_id=%s error=%s"
            ),
            callback.from_user.id,
            exc,
        )
        await callback.answer(
            t(
                "error_rate_limited",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    except GeoServiceError as exc:
        logger.warning(
            (
                "search_geo_place_confirm_failed "
                "telegram_id=%s error=%s"
            ),
            callback.from_user.id,
            exc,
        )
        await callback.answer(
            t(
                "search_geo_provider_error",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        country_id=str(place.country_id),
        country_name=place.country_name,
        country_wide=bool(not gps_point and data.get("country_wide")
                          and data.get("country_id") == str(place.country_id)),
        city_id=str(place.city_id),
        city_name=place.city_name,
        latitude=place.latitude,
        longitude=place.longitude,
        location_state="gps" if gps_point else "selected",
        search_active_gps_point=gps_point,
        search_pending_gps_point=None,
        radius_km=(
            data.get("radius_km")
            or DEFAULT_RADIUS_KM
        ),
        search_geo_candidates=[],
        page=0,
    )
    if data.get("search_location_from_start"):
        await callback.answer()
        await show_search_start(callback, state, language)
        return
    await render_results(
        event=callback,
        state=state,
        page=0,
    )

async def log_search_filters_changed(
    callback: CallbackQuery,
    *,
    filter_name: str,
    value: (
        str
        | int
        | float
        | bool
        | None
    ),
) -> None:
    async with get_session() as session:
        await UserSearchService(
            session
        ).record_filter_changed(
            platform_user_id=(
                callback.from_user.id
            ),
            fallback_language=(
                callback.from_user.language_code
            ),
            filter_name=filter_name,
            value=value,
        )

@search_router.callback_query(F.data == "search_filter_radius")
async def open_radius_filter(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)
    if has_search_radius(data):
        await show_tracked_search_menu(callback, state, t("search_radius_prompt", language), search_radius_keyboard(language, data))
    else:
        keyboard = search_city_input_keyboard(language, back_to_location=False)
        if data.get("work_format") != "remote":
            keyboard.inline_keyboard.insert(0, [
                InlineKeyboardButton(text=t("search_filter_location", language), callback_data="search_filter_location"),
            ])
        if has_search_country(data):
            keyboard.inline_keyboard.insert(0, [
                InlineKeyboardButton(text=search_country_radius_label(data, language), callback_data="search_radius:country"),
            ])
        await show_tracked_search_menu(callback, state, search_radius_unavailable(data, language), keyboard)
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_radius:"))
async def choose_radius(callback: CallbackQuery, state: FSMContext):
    value = (callback.data or "").partition(":")[2]
    data = await state.get_data()
    applicable = has_search_country(data) if value == "country" else has_search_radius(data)
    if not applicable:
        await open_radius_filter(callback, state)
        return

    if value == "country":
        await state.update_data(country_wide=True, page=0)
        await log_search_filters_changed(
            callback,
            filter_name="radius",
            value="country",
        )
        await render_results(event=callback, state=state, page=0)
        return
    try:
        radius_km = int(value)
    except ValueError:
        await callback.answer()
        return

    radius_km = max(5, min(radius_km, 100))
    await state.update_data(radius_km=radius_km, country_wide=False, page=0)
    await log_search_filters_changed(
        callback,
        filter_name="radius",
        value=radius_km,
    )
    await render_results(event=callback, state=state, page=0)

@search_router.callback_query(F.data == "search_filter_work_format")
async def open_work_format_filter(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)
    await show_tracked_search_menu(callback, state, t("search_work_prompt", language), search_work_format_keyboard(language))
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_work:"))
async def choose_work_format_filter(callback: CallbackQuery, state: FSMContext):
    value = (callback.data or "").split(":", 1)[1]
    work_format = None if value == "any" else value

    if work_format not in {None, "at_client", "at_specialist", "remote", "mixed"}:
        await callback.answer()
        return

    if work_format == "remote":
        await state.update_data(
            work_format=work_format,
            location_state="without",
            country_id=None,
            country_name=None,
            city_id=None,
            city_name=None,
            latitude=None,
            longitude=None,
            search_pending_gps_point=None,
            search_active_gps_point=None,
            radius_km=None,
            country_wide=False,
            page=0,
        )
    else:
        await state.update_data(
            work_format=work_format,
            page=0,
        )
    await log_search_filters_changed(
        callback,
        filter_name="work_format",
        value=work_format or "any",
    )
    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_filter_language")
async def open_language_filter(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)
    await show_tracked_search_menu(callback, state, t("search_language_prompt", language), search_language_keyboard(language))
    await callback.answer()


@search_router.callback_query(
    F.data.startswith("search_lang:")
)
async def choose_language_filter(
    callback: CallbackQuery,
    state: FSMContext,
):
    value = (
        callback.data or ""
    ).split(
        ":",
        1,
    )[1]

    language_code = (
        None
        if value == "any"
        else value
    )

    if language_code not in {
        None,
        "ru",
        "en",
        "pt",
        "uk",
        "pl",
        "de",
        "nl",
    }:
        await callback.answer()
        return

    await state.update_data(
        language_code=language_code,
        page=0,
    )

    await log_search_filters_changed(
        callback,
        filter_name="language",
        value=(
            language_code or "any"
        ),
    )

    await render_results(
        event=callback,
        state=state,
        page=0,
    )

@search_router.callback_query(F.data == "search_filter_availability")
async def open_availability_filter(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    await show_tracked_search_menu(
        callback, state,
        t("search_availability_prompt", language),
        search_availability_keyboard(language),
    )
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_availability:"))
async def choose_availability_filter(callback: CallbackQuery, state: FSMContext):
    value = (callback.data or "").split(":", 1)[1]

    if value == "any":
        available_only = False
    elif value == "now":
        available_only = True
    else:
        await callback.answer()
        return

    await state.update_data(available_only=available_only, page=0)
    await log_search_filters_changed(
        callback,
        filter_name="availability",
        value="available_now" if available_only else "any",
    )
    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_filter_verified")
async def open_verified_filter(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    await show_tracked_search_menu(
        callback, state,
        t("search_verified_prompt", language),
        search_verified_keyboard(language),
    )
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_verified:"))
async def choose_verified_filter(callback: CallbackQuery, state: FSMContext):
    value = (callback.data or "").split(":", 1)[1]

    if value == "any":
        verified_only = False
    elif value == "only":
        verified_only = True
    else:
        await callback.answer()
        return

    await state.update_data(verified_only=verified_only, page=0)
    await log_search_filters_changed(
        callback,
        filter_name="verified_profile",
        value="only" if verified_only else "any",
    )
    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_filter_rating")
async def open_rating_filter(callback: CallbackQuery, state: FSMContext):
    language = await get_search_language(state, callback)
    await show_tracked_search_menu(
        callback, state,
        t("search_rating_prompt", language),
        search_rating_keyboard(language),
    )
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_rating:"))
async def choose_rating_filter(callback: CallbackQuery, state: FSMContext):
    value = (callback.data or "").split(":", 1)[1]

    if value == "any":
        rating_min = None
    elif value == "4":
        rating_min = 4
    else:
        await callback.answer()
        return

    await state.update_data(rating_min=rating_min, page=0)
    await log_search_filters_changed(
        callback,
        filter_name="rating",
        value=rating_min or "any",
    )
    await render_results(event=callback, state=state, page=0)

@search_router.callback_query(F.data == "search_filter_sort")
async def open_sort_filter(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)
    await show_tracked_search_menu(callback, state, t("search_sort_prompt", language), search_sort_keyboard(language))
    await callback.answer()


@search_router.callback_query(F.data.startswith("search_sort:"))
async def choose_sort_filter(callback: CallbackQuery, state: FSMContext):
    value = (callback.data or "").split(":", 1)[1]

    if value not in {"distance", "relevance"}:
        await callback.answer()
        return

    await state.update_data(sort_by=value, page=0)
    await log_search_filters_changed(
        callback,
        filter_name="sort",
        value=value,
    )
    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_reset_filters")
async def reset_search_filters(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if await state.get_state() not in {
        SpecialistSearchFSM.choosing_category.state,
        SpecialistSearchFSM.choosing_filters.state,
        SpecialistSearchFSM.viewing_results.state,
    }:
        return

    data = await state.get_data()
    language = await get_search_language(state, callback)
    previous_message_ids = [
        data.pop("last_menu_message_id", None),
        *(data.pop("last_search_result_message_ids", None) or []),
    ]
    for key in (
        "category_id", "category_ids", "category_name", "category_page",
        "profession_id", "profession_ids", "profession_name", "profession_page",
        "selected_profession_ids", "selected_profession_names", "search_text_query", "search_profession_multi",
        "service_title_query",
        "country_id", "country_name", "country_wide", "city_id", "city_name",
        "latitude", "longitude", "location_state", "radius_km", "search_geo_candidates",
        "search_pending_gps_point", "search_active_gps_point", "search_location_from_start",
        "work_format", "language_code", "verified_only", "premium_only",
        "available_only", "rating_min", "results_page", "result_distances",
        "result_specialist_ids", "result_professional_cabinet_ids", "result_profession_ids",
    ):
        data.pop(key, None)
    data.update(user_language=language, sort_by="distance", page=0, search_category_source="start")
    await state.set_data(data)

    menu = await show_search_start(callback, state, language)
    await delete_telegram_messages(
        bot=callback.bot,
        chat_id=callback.message.chat.id,
        message_ids=[
            message_id for message_id in previous_message_ids
            if message_id and message_id not in {callback.message.message_id, menu.message_id}
        ],
    )
    await log_search_filters_changed(callback, filter_name="reset", value="all")


@search_router.callback_query(F.data == "search_empty_increase_radius")
async def empty_increase_radius(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not has_search_radius(data):
        await callback.answer()
        return
    next_radius, next_country_wide = next_empty_radius_suggestion(data)

    if next_radius is not None:
        await state.update_data(
            radius_km=next_radius,
            country_wide=False,
            page=0,
        )
    elif next_country_wide and data.get("country_id") and not data.get("country_wide"):
        await state.update_data(
            country_wide=True,
            page=0,
        )
    else:
        await callback.answer()
        return

    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_empty_reset_profession")
async def empty_reset_profession(callback: CallbackQuery, state: FSMContext):
    await state.update_data(profession_id=None, profession_name=None, page=0)
    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data == "search_show_results")
async def show_filtered_results(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    has_location = (
        data.get("location_state") == "without"
        or data.get("work_format") == "remote"
        or data.get("city_id")
        or data.get("latitude") is not None
        or data.get("country_wide")
    )

    if not has_location:
        await state.update_data(location_state="without")

    await render_results(event=callback, state=state, page=0)


@search_router.callback_query(F.data.startswith("search_results_page:"))
async def paginate_results(callback: CallbackQuery, state: FSMContext):
    page = callback_index(callback)
    if page is None or page < 0:
        await callback.answer()
        return
    await render_results(event=callback, state=state, page=page)

@search_router.callback_query(F.data.startswith("search_result_contact:"))
async def contact_from_result(callback: CallbackQuery, state: FSMContext):
    index = callback_index(callback)
    data = await state.get_data()
    language = await get_search_language(state, callback)
    specialist_ids = (
        data.get("result_specialist_ids") or []
    )
    cabinet_ids = (
        data.get(
            "result_professional_cabinet_ids"
        )
        or []
    )
    profession_ids = (
        data.get("result_profession_ids") or []
    )
    distances = (
        data.get("result_distances") or []
    )

    if (
        index is None
        or index >= len(specialist_ids)
        or index >= len(cabinet_ids)
        or index >= len(profession_ids)
        or not cabinet_ids[index]
        or not profession_ids[index]
    ):
        await callback.answer()
        return

    distance_km = distances[index] if index < len(distances) else None

    await state.update_data(
        selected_specialist_id=(
            specialist_ids[index]
        ),
        selected_professional_cabinet_id=(
            cabinet_ids[index]
        ),
        selected_profession_id=(
            profession_ids[index]
        ),
        selected_service_title_query=result_service_title(data, callback),
        selected_specialist_distance=distance_km,
        selected_result_index=index,
    )

    await contact_start(callback, state)

@search_router.callback_query(F.data.startswith("search_result_favorite:"))
async def favorite_from_result(callback: CallbackQuery, state: FSMContext):
    index = callback_index(callback)
    data = await state.get_data()
    language = await get_search_language(state, callback)
    specialist_ids = (
        data.get("result_specialist_ids") or []
    )
    cabinet_ids = (
        data.get(
            "result_professional_cabinet_ids"
        )
        or []
    )
    profession_ids = (
        data.get("result_profession_ids") or []
    )
    distances = (
        data.get("result_distances") or []
    )

    if (
        index is None
        or index >= len(specialist_ids)
        or index >= len(cabinet_ids)
        or index >= len(profession_ids)
        or not cabinet_ids[index]
        or not profession_ids[index]
    ):
        await callback.answer()
        return

    distance_km = distances[index] if index < len(distances) else None

    await state.update_data(
        selected_specialist_id=(
            specialist_ids[index]
        ),
        selected_professional_cabinet_id=(
            cabinet_ids[index]
        ),
        selected_profession_id=(
            profession_ids[index]
        ),
        selected_service_title_query=result_service_title(data, callback),
        selected_specialist_distance=(
            distance_km
        ),
        selected_result_index=index,
    )

    await favorite_pending(callback, state)


@search_router.callback_query(F.data.startswith("search_result_report:"))
async def report_from_result(callback: CallbackQuery, state: FSMContext):
    index = callback_index(callback)
    data = await state.get_data()
    language = await get_search_language(state, callback)
    specialist_ids = (
        data.get("result_specialist_ids") or []
    )
    cabinet_ids = (
        data.get(
            "result_professional_cabinet_ids"
        )
        or []
    )
    profession_ids = (
        data.get("result_profession_ids") or []
    )
    distances = (
        data.get("result_distances") or []
    )

    if (
        index is None
        or index >= len(specialist_ids)
        or index >= len(cabinet_ids)
        or index >= len(profession_ids)
        or not cabinet_ids[index]
        or not profession_ids[index]
    ):
        await callback.answer()
        return

    distance_km = distances[index] if index < len(distances) else None

    await state.update_data(
        selected_specialist_id=(
            specialist_ids[index]
        ),
        selected_professional_cabinet_id=(
            cabinet_ids[index]
        ),
        selected_profession_id=(
            profession_ids[index]
        ),
        selected_service_title_query=result_service_title(data, callback),
        selected_specialist_distance=distance_km,
        selected_result_index=index,
    )

    await report_pending(callback, state)

@search_router.callback_query(
    F.data.startswith("search_result:")
)
async def show_specialist_card(
    callback: CallbackQuery,
    state: FSMContext,
):
    index = callback_index(callback)
    data = await state.get_data()
    fallback_language = (
        await get_search_language(
            state,
            callback,
        )
    )
    specialist_ids = (
        data.get("result_specialist_ids") or []
    )
    cabinet_ids = (
        data.get(
            "result_professional_cabinet_ids"
        )
        or []
    )
    profession_ids = (
        data.get("result_profession_ids") or []
    )
    distances = (
        data.get("result_distances") or []
    )

    if (
        index is None
        or index < 0
        or index >= len(specialist_ids)
        or index >= len(cabinet_ids)
        or index >= len(profession_ids)
        or not cabinet_ids[index]
        or not profession_ids[index]
    ):
        await callback.answer()
        return

    distance_km = (
        distances[index]
        if index < len(distances)
        else None
    )
    results_page = int(
        data.get("results_page") or 0
    )

    try:
        async with get_session() as session:
            action = await UserSearchService(
                session
            ).open_result_card(
                platform_user_id=(
                    callback.from_user.id
                ),
                specialist_id=(
                    specialist_ids[index]
                ),
                professional_cabinet_id=(
                    cabinet_ids[index]
                ),
                results_page=results_page,
                result_index=index,
                distance_km=distance_km,
                fallback_language=(
                    fallback_language
                ),
                source="search_results",
            )
    except UserSearchAccessError:
        await callback.answer(
            t(
                "auth_required_start",
                fallback_language,
            ),
            show_alert=True,
        )
        return
    except UserSearchSelectionError:
        await callback.answer()
        return

    language = action.actor.language
    card = action.result

    await callback.answer()

    if not card:
        return

    await state.update_data(
        selected_specialist_id=(
            specialist_ids[index]
        ),
        selected_professional_cabinet_id=(
            cabinet_ids[index]
        ),
        selected_profession_id=(
            profession_ids[index]
        ),
        selected_service_title_query=result_service_title(data, callback),
        selected_specialist_distance=(
            distance_km
        ),
        selected_result_index=index,
        selected_specialist_is_saved=action.is_saved,
        selected_card_has_portfolio=card.has_portfolio,
        selected_card_favorites_page=None,
        selected_card_from_link=False,
    )

    await collapse_search_results_to_callback_message(
        callback=callback,
        state=state,
    )

    text, keyboard = await public_card_view(card, language, results_page, is_saved=action.is_saved)
    menu_message = await show_callback_message(callback, text, keyboard)

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )


def specialist_card_link_payload(specialist_id: UUID, cabinet_id: UUID) -> str:
    token = urlsafe_b64encode(specialist_id.bytes + cabinet_id.bytes).decode("ascii").rstrip("=")
    return "spec_" + token


def specialist_card_link_ids(payload: str) -> tuple[UUID, UUID] | None:
    if not payload.startswith("spec_") or len(payload) != 48:
        return None
    try:
        data = b64decode(payload[5:] + "=", altchars=b"-_", validate=True)
        ids = (UUID(bytes=data[:16]), UUID(bytes=data[16:]))
    except ValueError:
        return None
    return ids if specialist_card_link_payload(*ids) == payload else None


async def open_linked_specialist_card(
    message: Message, state: FSMContext, payload: str, language: str,
) -> None:
    if message.chat.type != "private" or message.from_user is None:
        return

    ids = specialist_card_link_ids(payload)
    action = None
    if ids is not None:
        try:
            async with get_session() as session:
                action = await UserSearchService(session).open_result_card(
                    platform_user_id=message.from_user.id,
                    specialist_id=ids[0], professional_cabinet_id=ids[1],
                    results_page=0, result_index=0, fallback_language=language, source="profile_link",
                )
        except (UserSearchAccessError, UserSearchSelectionError):
            pass

    if action is None or action.result is None:
        await replace_main_menu_message(
            message=message, state=state, user_id=message.from_user.id,
            language=language, text=t("search_profile_link_unavailable", language),
        )
        return

    card = action.result
    language = action.actor.language
    text, keyboard = await public_card_view(card, language, is_saved=action.is_saved, linked_card=True)
    async with main_menu_transition_lock(state):
        data = await state.get_data()
        menu_id = await edit_or_replace_tracked_menu_message(
            message=message, menu_message_id=data.get("last_menu_message_id"), text=text, reply_markup=keyboard,
        )
        old_results = [
            item for item in data.get("last_search_result_message_ids") or [] if item != menu_id
        ]
        if old_results:
            await delete_telegram_messages(
                bot=message.bot, chat_id=message.chat.id, message_ids=old_results,
                clear_keyboard_on_failure=True,
            )
        await state.update_data(
            user_language=language, last_menu_message_id=menu_id, last_search_result_message_ids=[],
            selected_specialist_id=str(card.specialist_id),
            selected_professional_cabinet_id=str(card.professional_cabinet_id),
            selected_profession_id=str(card.profession_id) if card.profession_id else None,
            selected_specialist_distance=None, selected_service_title_query=None,
            selected_result_index=None, selected_specialist_is_saved=action.is_saved,
            selected_card_has_portfolio=card.has_portfolio, selected_card_favorites_page=None,
            selected_card_from_link=True, results_page=None,
        )
        await state.set_state(SpecialistSearchFSM.viewing_results)


@search_router.callback_query(F.data == "search_card_more")
async def open_specialist_card_actions(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("selected_professional_cabinet_id"):
        await callback.answer()
        return
    language = await get_search_language(state, callback)
    await callback.answer()
    page = int(data.get("results_page") or 0)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("specialist_profile_reviews_btn", language), callback_data="search_reviews_pending")],
        [InlineKeyboardButton(text=t("search_card_report", language), callback_data="search_report_pending")],
        [InlineKeyboardButton(text=t("search_back", language), callback_data=f"search_result_back_to_card:{page}")],
        [InlineKeyboardButton(text=t("search_menu", language), callback_data="search_menu")],
    ])
    try:
        payload = specialist_card_link_payload(
            UUID(data.get("selected_specialist_id") or ""), UUID(data["selected_professional_cabinet_id"]),
        )
        bot_user = await callback.bot.me()
    except (ValueError, TelegramNetworkError, TelegramServerError):
        bot_user = None
    if bot_user and bot_user.username:
        card_url = f"https://t.me/{bot_user.username}?start={payload}"
        share_url = "https://t.me/share/url?" + urlencode({"url": card_url})
        keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
            text=t("search_share_profile_link", language), url=share_url,
        )])
    menu = await show_callback_message(callback, t("search_card_more", language), keyboard)
    await state.update_data(last_menu_message_id=menu.message_id)


@search_router.callback_query(F.data == "search_portfolio_pending")
async def show_selected_specialist_portfolio(callback: CallbackQuery, state: FSMContext):
    await render_public_portfolio(callback, state, page=0)


@search_router.callback_query(F.data.startswith("search_portfolio_page:"))
async def show_selected_specialist_portfolio_page(callback: CallbackQuery, state: FSMContext):
    try:
        page = int((callback.data or "").split(":", 1)[1])
    except (IndexError, TypeError, ValueError):
        page = 0

    await render_public_portfolio(callback, state, page=page)

@search_router.callback_query(F.data == "search_portfolio_report")
async def report_public_portfolio_item(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)

    item_ids = data.get("public_portfolio_item_ids") or []
    page = int(data.get("public_portfolio_page") or 0)

    if page < 0 or page >= len(item_ids):
        await callback.answer(t("search_contact_no_specialist", language), show_alert=True)
        return

    await state.update_data(
        pending_report_target_type="portfolio_item",
        pending_report_target_id=item_ids[page],
    )
    await store_complaint_target_summary(
        state,
        language,
        callback.from_user.id,
    )

    await show_callback_message(
        callback,
        t("complaint_reason_prompt", language),
        complaint_reason_keyboard(language),
    )
    await callback.answer()

async def render_selected_specialist_reviews(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    page: int = 0,
):
    data = await state.get_data()
    language = await get_search_language(state, callback)

    specialist_id = data.get("selected_specialist_id")
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )
    if not specialist_id:
        await callback.answer(t("search_contact_no_specialist", language), show_alert=True)
        return

    try:
        async with get_session() as session:
            reviews_result = await (
                UserSearchReviewsService(
                    session
                ).open_reviews(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    specialist_id=specialist_id,
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                    page=page,
                    page_size=(
                        PUBLIC_REVIEW_PAGE_SIZE
                    ),
                )
            )

        review_page = (
            reviews_result.review_page
        )
        language = (
            reviews_result.actor.language
        )

    except UserSearchReviewsAccessError:
        await store_post_auth_action(
            callback=callback,
            state=state,
            action="reviews",
            language=language,
        )
        return

    except (
        ReviewServiceError,
        UserSearchReviewsSelectionError,
        ValueError,
    ) as exc:
        await callback.answer()
        logger.warning(
            "public_reviews_load_failed "
            "specialist_id=%s error=%s",
            specialist_id,
            exc,
        )
        menu_message = await show_callback_message(
            callback,
            t(
                "public_reviews_load_error",
                language,
            ),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=t(
                                "search_back",
                                language,
                            ),
                            callback_data=(
                                "search_result_back_to_card:"
                                f"{int(data.get('results_page') or 0)}"
                            ),
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=t(
                                "search_menu",
                                language,
                            ),
                            callback_data="search_menu",
                        )
                    ],
                ]
            ),
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message.message_id
            ),
        )
        return

    await callback.answer()

    await state.update_data(
        public_reviews_page=review_page.page,
        public_review_ids=[str(review.id) for review in review_page.reviews],
    )

    menu_message = await show_callback_message(
        callback,
        format_public_reviews(
            review_page,
            language,
        ),
        public_reviews_keyboard(
            language=language,
            page=review_page.page,
            has_previous=review_page.has_previous,
            has_next=review_page.has_next,
            reviews_count=len(review_page.reviews),
            results_page=int(data.get("results_page") or 0),
        ),
    )
    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )


@search_router.callback_query(F.data == "search_reviews_pending")
async def show_selected_specialist_reviews(callback: CallbackQuery, state: FSMContext):
    await render_selected_specialist_reviews(callback, state, page=0)


@search_router.callback_query(F.data.startswith("search_reviews_page:"))
async def show_selected_specialist_reviews_page(callback: CallbackQuery, state: FSMContext):
    try:
        page = int((callback.data or "").split(":", 1)[1])
    except (IndexError, TypeError, ValueError):
        page = 0

    await render_selected_specialist_reviews(callback, state, page=page)

@search_router.callback_query(F.data.startswith("search_review_report:"))
async def report_public_review(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)

    try:
        index = int((callback.data or "").split(":", 1)[1])
    except (IndexError, TypeError, ValueError):
        await callback.answer()
        return

    review_ids = data.get("public_review_ids") or []
    if index < 0 or index >= len(review_ids):
        await callback.answer(t("search_contact_no_specialist", language), show_alert=True)
        return

    await state.update_data(
        pending_report_target_type="review",
        pending_report_target_id=review_ids[index],
    )
    await store_complaint_target_summary(
        state,
        language,
        callback.from_user.id,
    )

    await show_callback_message(
        callback,
        t("complaint_reason_prompt", language),
        complaint_reason_keyboard(language),
    )
    await callback.answer()

@search_router.callback_query(
    F.data.startswith("search_result_back_to_card:")
    | F.data.in_({"search_card_original", "search_card_translate"})
)
async def back_to_selected_specialist_card(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    fallback_language = (
        await get_search_language(
            state,
            callback,
        )
    )

    if callback.data in {"search_card_original", "search_card_translate"} and (
        getattr(callback.message, "message_id", None) != data.get("last_menu_message_id")
        or data.get("last_menu_message_id") is None
    ):
        await callback.answer(t("marketplace_use_recovery_button", fallback_language))
        return

    specialist_id = data.get(
        "selected_specialist_id"
    )
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )

    if not specialist_id:
        await callback.answer(
            t(
                "search_contact_no_specialist",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            action = await UserSearchService(
                session
            ).get_selected_card(
                platform_user_id=(
                    callback.from_user.id
                ),
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
    except UserSearchAccessError:
        await callback.answer(
            t(
                "auth_required_start",
                fallback_language,
            ),
            show_alert=True,
        )
        return
    except UserSearchSelectionError:
        await callback.answer(
            t(
                "search_contact_no_specialist",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    language = action.actor.language
    card = action.result

    if not card:
        await callback.answer(
            t(
                "search_contact_no_specialist",
                language,
            ),
            show_alert=True,
        )
        return

    try:
        results_page = int(
            (callback.data or "").split(
                ":",
                1,
            )[1]
        )
    except (
        IndexError,
        TypeError,
        ValueError,
    ):
        results_page = int(
            data.get("results_page") or 0
        )

    await callback.answer()
    if card.distance_km is None:
        card = replace(card, distance_km=data.get("selected_specialist_distance"))
    text, keyboard = await public_card_view(
        card, language, results_page, is_saved=action.is_saved,
        favorites_page=data.get("selected_card_favorites_page"),
        show_original=callback.data == "search_card_original",
        linked_card=bool(data.get("selected_card_from_link")),
    )
    if callback.data in {"search_card_original", "search_card_translate"}:
        current = await state.get_data()
        if (current.get("last_menu_message_id") != data.get("last_menu_message_id")
                or current.get("selected_professional_cabinet_id") != professional_cabinet_id):
            return
    menu = await show_callback_message(callback, text, keyboard)
    await state.update_data(last_menu_message_id=menu.message_id, selected_card_has_portfolio=card.has_portfolio,
                            selected_specialist_is_saved=action.is_saved)

@search_router.callback_query(
    (F.data == "search_contact_pending") | F.data.startswith("search_contact_pending:")
)
async def contact_start(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    if (callback.data or "").partition(":")[0] == "search_contact_pending":
        if not await allow_specialist_card_action(callback, data, "search_contact_pending"):
            return
    language = await get_search_language(state, callback)
    specialist_id = data.get("selected_specialist_id")
    professional_cabinet_id = data.get("selected_professional_cabinet_id")
    profession_id = data.get("selected_profession_id")
    if not profession_id and not professional_cabinet_id:
        profession_id = data.get("profession_id")
    service_title_query = data.get("selected_service_title_query")

    if not specialist_id:
        await callback.answer(
            t("search_contact_no_specialist", language),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            contact_action = await (
                UserDialogsService(
                    session
                ).open_contact(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    specialist_id=(
                        specialist_id
                    ),
                    profession_id=profession_id,
                    original_language=language,
                    professional_cabinet_id=professional_cabinet_id,
                    **({"service_title_query": service_title_query} if service_title_query else {}),
                )
            )

        chat = contact_action.chat
        requester_user_id = (
            contact_action.actor.user_id
        )

    except UserDialogsAccessError:
        await store_post_auth_action(
            callback=callback,
            state=state,
            action="contact",
            language=language,
        )
        return

    except (
        ContactChatError,
        UserDialogsSelectionError,
        ValueError,
    ) as exc:
        await callback.answer()
        logger.warning(
            "contact_chat_open_failed "
            "telegram_id=%s specialist_id=%s error=%s",
            callback.from_user.id,
            specialist_id,
            exc,
        )
        menu_message = await show_callback_message(
            callback,
            t(
                "contact_chat_error",
                language,
            ),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=t(
                                "search_back_to_filters_btn",
                                language,
                            ),
                            callback_data="search_filters",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=t(
                                "search_menu",
                                language,
                            ),
                            callback_data="search_menu",
                        )
                    ],
                ]
            ),
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message.message_id
            ),
        )
        return

    await callback.answer()

    await state.update_data(
        active_contact_request_id=str(
            chat.contact_request_id
        ),
        active_thread_id=str(chat.thread_id),
        notification_thread_id=None,
        active_thread_role="client",
        pending_contact_message=None,
    )
    await state.set_state(
        SpecialistSearchFSM.entering_thread_message,
    )

    await show_client_contact_chat(
        message=callback.message,
        state=state,
        thread_id=str(chat.thread_id),
        user_id=requester_user_id,
        language=language,
        platform_user_id=callback.from_user.id,
    )


@search_router.callback_query(F.data == "search_contact_cancel")
async def cancel_contact_flow(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    page = int(data.get("results_page") or 0)

    await state.update_data(
        pending_contact_message=None,
        pending_report_reason=None,
    )

    logger.info(
        "contact_flow_cancelled telegram_id=%s page=%s",
        callback.from_user.id,
        page,
    )

    await render_results(
        event=callback,
        state=state,
        page=page,
    )

def callback_token(callback: CallbackQuery) -> str | None:
    try:
        return (callback.data or "").split(":", 1)[1]
    except (IndexError, TypeError):
        return None


@search_router.callback_query(
    F.data.startswith("contact_accept:")
)
@search_router.callback_query(
    F.data.startswith("contact_reject:")
)
async def block_legacy_contact_request_callbacks(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(state, callback)

    await callback.answer(
        t("legacy_contact_request_unavailable", language),
        show_alert=True,
    )

async def send_contact_notification(
    *,
    bot,
    chat_id: int | str,
    text: str,
    language: str,
    reply_markup: InlineKeyboardMarkup,
    attachment: dict | None = None,
) -> bool:
    try:
        if attachment:
            attachment_message = await (
                send_telegram_attachment(
                    bot=bot,
                    chat_id=chat_id,
                    attachment=attachment,
                    caption=text,
                    reply_markup=reply_markup,
                )
            )

            if attachment_message is not None:
                return True

            text = "\n\n".join(
                part
                for part in (
                    text.strip(),
                    t(
                        "contact_attachment_send_error",
                        language,
                    ),
                )
                if part
            )

        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
        )
        return True
    except (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramNetworkError,
        TelegramServerError,
    ) as exc:
        logger.warning(
            "contact_notification_delivery_failed error_type=%s",
            type(exc).__name__,
        )
        return False


async def render_saved_contact_message(
    *, message: Message, state: FSMContext, platform_user_id: int,
    source_message_id: int, result: dict | None = None,
) -> None:
    async with main_menu_transition_lock(state):
        data = await state.get_data()
        if result is None:
            result = data.get("pending_contact_render")
        if (
            not result
            or result["source_message_id"] != source_message_id
            or result["platform_user_id"] != platform_user_id
            or result["thread_id"] != data.get("active_thread_id")
        ):
            return

        try:
            shown = await show_contact_chat(
                message=message, state=state, thread_id=result["thread_id"],
                user_id=UUID(result["user_id"]), viewer_role=result["viewer_role"],
                language=result["language"], include_attachments=result["include_attachments"],
                notice=result["notice"], platform_user_id=platform_user_id,
                preserve_previous_screen=True, source_message_id=source_message_id,
            )
        except (TelegramNetworkError, TelegramServerError) as error:
            logger.warning("saved_contact_screen_failed error_type=%s", type(error).__name__)
            shown = False

        if shown is not False:
            await state.update_data(pending_contact_render=None)
            return

        await state.update_data(pending_contact_render=result)
        if result.get("recovery_message_id"):
            return
        try:
            recovery = await message.answer(
                t("contact_chat_saved_refresh_prompt", result["language"]),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t("contact_chat_refresh_btn", result["language"]),
                        callback_data=f"CONTACT_CHAT_REFRESH:{source_message_id}",
                    ),
                ]]),
            )
        except (TelegramNetworkError, TelegramServerError) as error:
            logger.warning("saved_contact_recovery_screen_failed error_type=%s", type(error).__name__)
            return
        await state.update_data(
            pending_contact_render={**result, "recovery_message_id": recovery.message_id},
            last_menu_message_id=recovery.message_id,
        )


@search_router.callback_query(F.data.regexp(r"^CONTACT_CHAT_REFRESH:[0-9]{1,20}$"))
async def refresh_saved_contact_message(callback: CallbackQuery, state: FSMContext) -> None:
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != "private":
        await callback.answer()
        return
    try:
        await callback.answer()
    except (TelegramNetworkError, TelegramServerError) as error:
        logger.warning("saved_contact_refresh_ack_failed error_type=%s", type(error).__name__)

    await render_saved_contact_message(
        message=message, state=state, platform_user_id=callback.from_user.id,
        source_message_id=int(callback.data.split(":", 1)[1]),
    )


@search_router.message(SpecialistSearchFSM.entering_thread_message)
async def receive_thread_message(message: Message, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, message)
    thread_id = data.get("active_thread_id")

    if not thread_id:
        await show_contact_chat_screen(
            message=message,
            state=state,
            text=t(
                "contact_thread_not_found",
                language,
            ),
            reply_markup=search_start_keyboard(
                language
            ),
        )
        await state.set_state(
            SpecialistSearchFSM.viewing_results
        )
        return


    message_text = (
        message.text
        or message.caption
        or ""
    ).strip()
    attachment: dict | None = None

    if message.photo:
        photo = message.photo[-1]
        attachment = {
            "type": "photo",
            "file_id": photo.file_id,
            "file_unique_id": photo.file_unique_id,
            "file_name": None,
            "mime_type": "image/jpeg",
            "file_size": photo.file_size,
        }
    elif message.document:
        document = message.document
        attachment = {
            "type": "document",
            "file_id": document.file_id,
            "file_unique_id": document.file_unique_id,
            "file_name": document.file_name,
            "mime_type": document.mime_type,
            "file_size": document.file_size,
        }
    elif not message_text:
        await show_contact_chat_screen(
            message=message,
            state=state,
            text=t(
                "contact_attachment_unsupported",
                language,
            ),
            reply_markup=(
                contact_thread_keyboard_for_role(
                    language,
                    data.get("active_thread_role"),
                )
            ),
        )
        return

    receiver_platform_user_id = None
    receiver_language = language
    receiver_notification_message = message_text
    receiver_used_translation = False
    receiver_translation_status = "not_needed"
    receiver_notification_context = None

    try:
        async with get_session() as session:
            message_action = await (
                UserDialogsService(
                    session
                ).send_contact_message(
                    platform_user_id=(
                        message.from_user.id
                    ),
                    thread_id=thread_id,
                    text=message_text,
                    original_language=language,
                    attachment=attachment,
                    telegram_message_id=telegram_message_identity(
                        getattr(message.bot, "id", None), message.chat.id, message.message_id,
                    ),
                )
            )

        result = message_action.result
        sender_user_id = (
            message_action.actor.user_id
        )
        receiver_platform_user_id = (
            message_action
            .receiver_platform_user_id
        )
        receiver_language = (
            message_action.receiver_language
        )
        receiver_notification_context = (
            message_action
            .receiver_notification_context
        )
        receiver_notification_message = (
            message_action
            .receiver_notification_message
        )
        receiver_used_translation = (
            message_action
            .receiver_used_translation
        )
        receiver_translation_status = (
            message_action
            .receiver_translation_status
        )

    except ContactChatMessageReplay:
        if data.get("pending_contact_render"):
            await render_saved_contact_message(
                message=message, state=state, platform_user_id=message.from_user.id,
                source_message_id=message.message_id,
            )
        return
    except ContactChatThreadNotFoundError:
        back = "SPEC_DIALOGS" if data.get("active_thread_role") == "specialist" else "CLIENT_DIALOGS"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t("contact_chat_back_btn", language), callback_data=back),
        ]])
        await state.update_data(active_thread_id=None, active_contact_request_id=None)
        await state.set_state(None)
        menu = await message.answer(
            t("contact_chat_reply_unavailable", language),
            reply_markup=notification_thread_keyboard(keyboard, data, thread_id),
        )
        await state.update_data(last_menu_message_id=menu.message_id)
        return
    except UserDialogsAccessError:
        await show_contact_chat_screen(
            message=message,
            state=state,
            text=t(
                "search_contact_user_not_found",
                language,
            ),
            reply_markup=(
                contact_thread_keyboard_for_role(
                    language,
                    data.get("active_thread_role"),
                )
            ),
        )
        return

    except (
        ContactChatError,
        UserDialogsThreadError,
        ValueError,
    ) as exc:
        error_text = str(exc)

        logger.warning(
            "contact_thread_message_failed telegram_id=%s thread_id=%s error=%s",
            message.from_user.id,
            thread_id,
            exc,
        )

        if "read-only for blacklisted users" in error_text:
            await show_contact_chat_screen(
                message=message,
                state=state,
                text=t(
                    "contact_thread_read_only_blacklisted",
                    language,
                ),
                reply_markup=(
                    contact_thread_keyboard_for_role(
                        language,
                        data.get("active_thread_role"),
                    )
                ),
            )
            await state.set_state(
                SpecialistSearchFSM.entering_thread_message
            )
            return
        if "Attachment is too large." in error_text:
            await show_contact_chat_screen(
                message=message,
                state=state,
                text=t(
                    "contact_attachment_too_large",
                    language,
                ),
                reply_markup=(
                    contact_thread_keyboard_for_role(
                        language,
                        data.get("active_thread_role"),
                    )
                ),
            )
            await state.set_state(
                SpecialistSearchFSM.entering_thread_message
            )
            return

        if (
            "Unsupported attachment type." in error_text
            or "Attachment file is missing." in error_text
            or "Invalid attachment size." in error_text
        ):
            await show_contact_chat_screen(
                message=message,
                state=state,
                text=t(
                    "contact_attachment_unsupported",
                    language,
                ),
                reply_markup=(
                    contact_thread_keyboard_for_role(
                        language,
                        data.get("active_thread_role"),
                    )
                ),
            )
            await state.set_state(
                SpecialistSearchFSM.entering_thread_message
            )
            return

        await show_contact_chat_screen(
            message=message,
            state=state,
            text=t(
                "contact_chat_error",
                language,
            ),
            reply_markup=(
                contact_thread_keyboard_for_role(
                    language,
                    data.get("active_thread_role"),
                )
            ),
        )
        await state.set_state(
            SpecialistSearchFSM.entering_thread_message
        )
        return


    receiver_chat_id = telegram_chat_id(receiver_platform_user_id)

    receiver_role = (
        receiver_notification_context.receiver_role
        if receiver_notification_context
        else (
            "client"
            if data.get("active_thread_role")
            == "specialist"
            else "specialist"
        )
    )
    sender_role = (
        receiver_notification_context.sender_role
        if receiver_notification_context
        else str(
            data.get("active_thread_role")
            or "specialist"
        )
    )
    sender_role_label = t(
        f"contact_thread_sender_role_{sender_role}",
        receiver_language,
    )
    sender_name = (
        receiver_notification_context.sender_name
        if receiver_notification_context
        else t(
            "client_dialog_unknown_user",
            receiver_language,
        )
    )
    profession_name = (
        receiver_notification_context.profession_name
        if (
            receiver_notification_context
            and receiver_notification_context
            .profession_name
        )
        else "-"
    )

    receiver_notification_key = (
        "contact_thread_translated_notification"
        if receiver_used_translation
        else "contact_thread_message_notification"
    )
    if receiver_translation_status == "failed":
        receiver_notification_key = (
            "contact_thread_translation_failed_notification"
        )

    notices = []
    if result.message_masked:
        notices.append(t("contact_detection_warning", language))

    if receiver_chat_id:
        receiver_notification_text = t(
            receiver_notification_key,
            receiver_language,
        ).format(
            sender=sender_name,
            sender_role=sender_role_label,
            profession=profession_name,
            message=receiver_notification_message,
        )
        receiver_keyboard = (
            contact_message_notification_keyboard(
                thread_id=result.thread_id,
                receiver_role=receiver_role,
                language=receiver_language,
            )
        )

        notification_confirmed = await send_contact_notification(
            bot=message.bot,
            chat_id=receiver_chat_id,
            text=receiver_notification_text,
            language=receiver_language,
            reply_markup=receiver_keyboard,
            attachment=attachment,
        )
        if not notification_confirmed:
            notices.append(t("contact_chat_saved_notification_unconfirmed", language))

    await state.update_data(
        active_thread_id=str(result.thread_id)
    )
    await state.set_state(
        SpecialistSearchFSM.entering_thread_message,
    )

    await render_saved_contact_message(
        message=message, state=state, platform_user_id=message.from_user.id,
        source_message_id=message.message_id,
        result={
            "thread_id": str(result.thread_id),
            "source_message_id": message.message_id,
            "platform_user_id": message.from_user.id,
            "user_id": str(sender_user_id),
            "viewer_role": data.get("active_thread_role") or "client",
            "language": language,
            "include_attachments": attachment is not None,
            "notice": "\n\n".join(notices) or None,
        },
    )

@search_router.callback_query(
    (F.data == "search_favorite_pending") | F.data.startswith("search_favorite_pending:")
)
async def favorite_pending(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    from_card = (callback.data or "").partition(":")[0] == "search_favorite_pending"
    if from_card and not await allow_specialist_card_action(callback, data, "search_favorite_pending"):
        return
    fallback_language = (
        await get_search_language(
            state,
            callback,
        )
    )
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )

    if not professional_cabinet_id:
        await callback.answer(
            t(
                "search_contact_no_specialist",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            action = await UserFavoritesService(
                session
            ).toggle_favorite(
                platform_user_id=(
                    callback.from_user.id
                ),
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
            )
    except UserFavoritesAccessError:
        await store_post_auth_action(
            callback=callback,
            state=state,
            action="favorite",
            language=fallback_language,
        )
        return
    except ValueError as exc:
        logger.warning(
            (
                "favorite_toggle_failed "
                "telegram_id=%s "
                "professional_cabinet_id=%s "
                "error=%s"
            ),
            callback.from_user.id,
            professional_cabinet_id,
            exc,
        )

        menu_message = (
            await show_callback_message(
                callback,
                t(
                    "favorite_action_error",
                    fallback_language,
                ),
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=t(
                                    (
                                        "search_back_to_"
                                        "filters_btn"
                                    ),
                                    fallback_language,
                                ),
                                callback_data=(
                                    "search_filters"
                                ),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=t(
                                    "search_menu",
                                    fallback_language,
                                ),
                                callback_data=(
                                    "search_menu"
                                ),
                            )
                        ],
                    ]
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=(
                menu_message.message_id
            ),
        )
        return

    language = action.actor.language
    is_saved = bool(action.result)

    await callback.answer()

    logger.info(
        (
            "favorite_toggled "
            "telegram_id=%s user_id=%s "
            "professional_cabinet_id=%s "
            "is_saved=%s"
        ),
        callback.from_user.id,
        action.actor.user_id,
        professional_cabinet_id,
        is_saved,
    )

    await state.update_data(
        selected_specialist_is_saved=(
            is_saved
        ),
    )

    try:
        if from_card:
            markup = callback.message.reply_markup
            if markup is not None:
                key = "search_result_saved_btn" if is_saved else "search_result_save_btn"
                rows = [
                    [
                        button.model_copy(update={"text": t(key, language)})
                        if button.callback_data == callback.data else button
                        for button in row
                    ]
                    for row in markup.inline_keyboard
                ]
                await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        else:
            result_index = data.get(
                "selected_result_index"
            )

            if isinstance(result_index, int):
                await (
                    callback.message
                    .edit_reply_markup(
                        reply_markup=(
                            result_card_keyboard(
                                result_index,
                                language,
                                is_saved=(
                                    is_saved
                                ),
                            )
                        )
                    )
                )
    except TelegramBadRequest:
        pass

@search_router.callback_query(
    F.data == "search_report_thread_pending"
)
async def report_thread_pending(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    language = await get_search_language(
        state,
        callback,
    )
    thread_id = data.get(
        "active_thread_id"
    )

    if not thread_id:
        await callback.answer(
            t(
                "contact_thread_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            target = await (
                UserComplaintsService(
                    session
                ).resolve_thread_target(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    thread_id=thread_id,
                )
            )

    except UserComplaintsAccessError:
        await callback.answer(
            t(
                "auth_required_start",
                language,
            ),
            show_alert=True,
        )
        return

    except (
        ModerationError,
        UserComplaintsSelectionError,
        ValueError,
    ) as exc:
        await callback.answer(
            str(exc),
            show_alert=True,
        )
        return

    await callback.answer()

    await state.update_data(
        pending_report_target_type=(
            target.target_type
        ),
        pending_report_target_id=str(
            target.target_id
        ),
        pending_report_conversation_thread_id=str(
            target.conversation_thread_id
        ),
        pending_report_reason=None,
        pending_report_comment=None,
    )

    await store_complaint_target_summary(
        state,
        language,
        callback.from_user.id,
    )

    menu_message = await show_callback_message(
        callback,
        t(
            "complaint_reason_prompt",
            language,
        ),
        complaint_reason_keyboard(
            language
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

@search_router.callback_query(
    F.data == "search_report_user_pending"
)
async def report_user_pending(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    language = await get_search_language(
        state,
        callback,
    )
    specialist_id = data.get(
        "selected_specialist_id"
    )

    if not specialist_id:
        await callback.answer(
            t(
                "search_contact_no_specialist",
                language,
            ),
            show_alert=True,
        )
        return

    await callback.answer()

    await state.update_data(
        pending_report_target_type="specialist",
        pending_report_target_id=specialist_id,
        pending_report_reason=None,
        pending_report_comment=None,
        pending_report_conversation_thread_id=None,
    )

    await store_complaint_target_summary(
        state,
        language,
        callback.from_user.id,
    )

    await collapse_search_results_to_callback_message(
        callback=callback,
        state=state,
    )

    menu_message = await show_callback_message(
        callback,
        t(
            "complaint_reason_prompt",
            language,
        ),
        complaint_reason_keyboard(
            language
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

@search_router.callback_query(
    F.data == "search_report_pending"
)
async def report_pending(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    language = await get_search_language(
        state,
        callback,
    )
    professional_cabinet_id = data.get(
        "selected_professional_cabinet_id"
    )

    if not professional_cabinet_id:
        await callback.answer(
            t(
                "search_contact_no_specialist",
                language,
            ),
            show_alert=True,
        )
        return

    await callback.answer()

    await state.update_data(
        pending_report_target_type=(
            "professional_cabinet"
        ),
        pending_report_target_id=(
            professional_cabinet_id
        ),
        pending_report_reason=None,
        pending_report_comment=None,
        pending_report_conversation_thread_id=None,
    )

    await store_complaint_target_summary(
        state,
        language,
        callback.from_user.id,
    )

    await collapse_search_results_to_callback_message(
        callback=callback,
        state=state,
    )

    menu_message = await show_callback_message(
        callback,
        t(
            "complaint_reason_prompt",
            language,
        ),
        complaint_reason_keyboard(
            language
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

@search_router.callback_query(F.data.startswith("search_report_reason:"))
async def choose_report_reason(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)
    reason = callback.data.split(":", 1)[1]

    if reason not in {"fake", "contact", "abuse", "other"}:
        await callback.answer()
        return

    if not data.get(
        "pending_report_target_id"
    ):
        await callback.answer(
            t(
                "search_contact_no_specialist",
                language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        pending_report_reason=reason,
        pending_report_comment=None,
    )
    await state.set_state(SpecialistSearchFSM.confirming_report)

    data = await state.get_data()
    await show_callback_message(
        callback,
        complaint_draft_text(data, language),
        complaint_draft_keyboard(language),
    )
    await callback.answer()

@search_router.callback_query(
    F.data == "search_report_comment"
)
async def ask_report_comment(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )

    await callback.answer()

    await state.set_state(
        SpecialistSearchFSM.entering_report_comment
    )

    menu_message = await show_callback_message(
        callback,
        t(
            "complaint_comment_prompt",
            language,
        ),
        complaint_comment_keyboard(language),
    )

    await state.update_data(
        last_menu_message_id=menu_message.message_id
    )

@search_router.callback_query(F.data == "search_report_send")
async def send_report(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    language = await get_search_language(state, callback)

    reason = data.get("pending_report_reason")
    comment = data.get("pending_report_comment")

    if not reason:
        await callback.answer(
            t("complaint_reason_required", language),
            show_alert=True,
        )
        return

    if reason == "other" and not comment:
        await callback.answer(
            t("complaint_other_comment_required", language),
            show_alert=True,
        )
        return

    await create_search_complaint(
        event=callback,
        state=state,
        reason=reason,
        comment=comment,
    )

@search_router.callback_query(
    F.data == "search_report_cancel"
)
async def cancel_report(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    language = await get_search_language(
        state,
        callback,
    )
    target_type = data.get(
        "pending_report_target_type"
    )

    await state.update_data(
        pending_report_reason=None,
        pending_report_comment=None,
        pending_report_target_type=None,
        pending_report_target_id=None,
        pending_report_target_summary=None,
        pending_report_conversation_thread_id=None,
    )

    if (
        target_type
        in {
            "professional_cabinet",
            "specialist",
        }
        and data.get(
            "selected_specialist_id"
        )
    ):
        await state.set_state(
            SpecialistSearchFSM.viewing_results
        )
        await back_to_selected_specialist_card(
            callback,
            state,
        )
        return

    if (
        target_type
        in {
            "thread",
            "message",
        }
        and data.get("active_thread_id")
    ):
        await state.set_state(
            SpecialistSearchFSM.entering_thread_message
        )
        back_callback = (
            "SPEC_DIALOGS"
            if (
                data.get("active_thread_role")
                == "specialist"
            )
            else "CLIENT_DIALOGS"
        )
        back_text = t(
            "contact_back_to_dialogs_btn",
            language,
        )
    else:
        await state.set_state(
            SpecialistSearchFSM.viewing_results
        )
        back_callback = "search_filters"
        back_text = t(
            "search_back_to_filters_btn",
            language,
        )

    await callback.answer()

    menu_message = await show_callback_message(
        callback,
        t(
            "complaint_cancelled",
            language,
        ),
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=back_text,
                        callback_data=(
                            back_callback
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=t(
                            "search_menu",
                            language,
                        ),
                        callback_data=(
                            "search_menu"
                        ),
                    )
                ],
            ]
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        )
    )
@search_router.message(
    SpecialistSearchFSM.entering_report_comment
)
async def receive_report_comment(
    message: Message,
    state: FSMContext,
):
    data = await state.get_data()
    language = await get_search_language(
        state,
        message,
    )
    comment = (message.text or "").strip()

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=[message.message_id],
    )

    if len(comment) < 3:
        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=message,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=(
                    f"{t('complaint_comment_too_short', language)}\n\n"
                    f"{t('complaint_comment_prompt', language)}"
                ),
                reply_markup=complaint_comment_keyboard(
                    language
                ),
            )
        )

        await state.update_data(
            last_menu_message_id=menu_message_id
        )
        return

    await state.update_data(
        pending_report_comment=comment
    )
    await state.set_state(
        SpecialistSearchFSM.confirming_report
    )

    data = await state.get_data()

    menu_message_id = (
        await edit_or_replace_tracked_menu_message(
            message=message,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=complaint_draft_text(
                data,
                language,
            ),
            reply_markup=complaint_draft_keyboard(
                language
            ),
        )
    )

    await state.update_data(
        last_menu_message_id=menu_message_id
    )

async def create_search_complaint(
    *,
    event: CallbackQuery | Message,
    state: FSMContext,
    reason: str,
    comment: str | None,
):
    data = await state.get_data()
    language = normalize_language(
        data.get("user_language")
        or event.from_user.language_code
    )
    specialist_id = data.get("selected_specialist_id")
    target_type = data.get("pending_report_target_type") or "specialist"
    target_id = data.get("pending_report_target_id") or specialist_id
    conversation_thread_id = data.get(
        "pending_report_conversation_thread_id"
    )

    if not target_id:
        if isinstance(event, CallbackQuery):
            await event.answer(t("search_contact_no_specialist", language), show_alert=True)
        else:
            await event.answer(t("search_contact_no_specialist", language))
        return

    try:
        async with get_session() as session:
            complaint_action = await (
                UserComplaintsService(
                    session
                ).create_complaint(
                    platform_user_id=(
                        event.from_user.id
                    ),
                    target_type=target_type,
                    target_id=target_id,
                    reason=reason,
                    comment=comment,
                    conversation_thread_id=(
                        conversation_thread_id
                    ),
                )
            )

        complaint = (
            complaint_action.complaint
        )
        reporter_user_id = (
            complaint_action.actor.user_id
        )
        complaint_number = str(
            complaint.id
        ).split("-", 1)[0]

        logger.info(
            "complaint_created telegram_id=%s reporter_user_id=%s target_type=%s target_id=%s reason=%s",
            event.from_user.id,
            reporter_user_id,
            target_type,
            target_id,
            reason,
        )
    except UserComplaintsAccessError:
        if isinstance(event, CallbackQuery):
            await store_post_auth_action(
                callback=event,
                state=state,
                action="report",
                language=language,
            )
        else:
            await state.update_data(
                post_auth_action="report"
            )

            menu_message_id = (
                await edit_or_replace_tracked_menu_message(
                    message=event,
                    menu_message_id=data.get(
                        "last_menu_message_id"
                    ),
                    text=t(
                        "auth_required_start",
                        language,
                    ),
                    reply_markup=search_start_keyboard(
                        language
                    ),
                )
            )

            await state.update_data(
                last_menu_message_id=(
                    menu_message_id
                )
            )
        return

    except (
        ModerationError,
        UserComplaintsSelectionError,
        ValueError,
    ) as exc:
        technical_error = str(exc)
        error_text = t(
            "complaint_create_error",
            language,
        )

        if (
            "active complaint with this reason already exists"
            in technical_error.lower()
        ):
            error_text = t(
                "complaint_duplicate_active",
                language,
            )
        logger.warning(
            "complaint_create_failed telegram_id=%s target_type=%s target_id=%s reason=%s error=%s",
            event.from_user.id,
            target_type,
            target_id,
            reason,
            exc,
        )
        if isinstance(event, CallbackQuery):
            await event.answer(
                error_text,
                show_alert=True,
            )
        else:
            await event.answer(error_text)
        return

    await state.update_data(
        pending_report_reason=None,
        pending_report_comment=None,
        pending_report_target_type=None,
        pending_report_target_id=None,
        pending_report_target_summary=None,
        pending_report_conversation_thread_id=None,
        page=data.get("page") or 0,
    )
    await state.set_state(SpecialistSearchFSM.viewing_results)
    confirmation_text = t(
        "complaint_confirmed",
        language,
    ).format(
        complaint_number=complaint_number,
    )

    confirmation_keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(
                        "support_my_tickets_btn",
                        language,
                    ),
                    callback_data="SUPPORT_MY_TICKETS",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "search_menu",
                        language,
                    ),
                    callback_data="search_menu",
                )
            ],
        ]
    )

    if isinstance(event, CallbackQuery):
        menu_message = await show_callback_message(
            event,
            confirmation_text,
            confirmation_keyboard,
        )
        menu_message_id = menu_message.message_id
        await event.answer()
    else:
        menu_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=event,
                menu_message_id=data.get(
                    "last_menu_message_id"
                ),
                text=confirmation_text,
                reply_markup=confirmation_keyboard,
            )
        )

    await state.update_data(
        last_menu_message_id=menu_message_id
    )


@search_router.callback_query(
    F.data == "search_menu"
)
async def back_to_main_menu(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )

    await send_global_main_menu(
        callback=callback,
        state=state,
        language=language,
    )


@search_router.callback_query(
    (
        F.data == "contact_show_original"
    )
    | F.data.startswith(
        "contact_show_original:"
    )
)
async def show_original_messages(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )
    parsed = parse_contact_translation_callback(
        callback.data,
        action="original",
    )

    if not parsed:
        await callback.answer(
            t(
                "contact_thread_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    thread_id, viewer_role = parsed
    viewer_user_id, _tenant_id = (
        await get_requester_context(
            callback.from_user.id
        )
    )

    if not viewer_user_id:
        await callback.answer(
            t(
                "search_contact_user_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        active_thread_id=thread_id,
        active_thread_role=viewer_role,
    )
    await callback.answer()

    await show_contact_chat(
        message=callback.message,
        state=state,
        thread_id=thread_id,
        user_id=viewer_user_id,
        viewer_role=viewer_role,
        language=language,
        show_originals=True,
        platform_user_id=callback.from_user.id,
    )


@search_router.callback_query(
    (
        F.data == "contact_show_translation"
    )
    | F.data.startswith(
        "contact_show_translation:"
    )
)
async def show_translated_messages(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )
    parsed = parse_contact_translation_callback(
        callback.data,
        action="translation",
    )

    if not parsed:
        await callback.answer(
            t(
                "contact_thread_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    thread_id, viewer_role = parsed
    viewer_user_id, _tenant_id = (
        await get_requester_context(
            callback.from_user.id
        )
    )

    if not viewer_user_id:
        await callback.answer(
            t(
                "search_contact_user_not_found",
                language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        active_thread_id=thread_id,
        active_thread_role=viewer_role,
    )
    await callback.answer()

    await show_contact_chat(
        message=callback.message,
        state=state,
        thread_id=thread_id,
        user_id=viewer_user_id,
        viewer_role=viewer_role,
        language=language,
        show_originals=False,
        platform_user_id=callback.from_user.id,
    )


@search_router.callback_query(
    (F.data == "ORDER_CREATE_FROM_THREAD")
    | (F.data == "ORDER_FORM_CANCEL")
    | F.data.startswith("ORDER_CONFIRM:")
    | F.data.startswith("ORDER_COMPLETE:")
    | F.data.startswith("review_start_order:")
)
async def block_legacy_order_callbacks(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )

    await state.set_state(None)

    await callback.answer(
        t(
            "order_actions_unavailable",
            language,
        ),
        show_alert=True,
    )

def localized_review_error(error: Exception | str, language: str) -> str:
    error_text = str(error)

    mapping = {
        "invalid rating": "review_invalid_rating",
        "missing review data": "review_missing_data",
    }

    return t(mapping.get(error_text, "review_error"), language).format(
        error=error_text,
    )

@search_router.callback_query(
    F.data == "contact_finish"
)
async def finish_contact_thread(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )

    await callback.answer(
        t(
            "contact_thread_completion_not_available",
            language,
        ),
        show_alert=True,
    )

@search_router.callback_query(F.data.startswith("review_start:"))
async def start_contact_review(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(state, callback)
    contact_request_id = callback.data.split(":", 1)[1]
    data = await state.get_data()

    if not contact_request_id:
        await callback.answer(
            t("admin_item_not_found", language),
            show_alert=True,
        )
        return

    await state.update_data(
        review_contact_request_id=contact_request_id,
        review_rating=None,
        review_text=None,
        review_thread_id=data.get("review_thread_id"),
        review_thread_role=data.get(
            "review_thread_role"
        ) or "client",
    )
    await state.set_state(
        SpecialistSearchFSM.choosing_review_rating,
    )

    await callback.answer()

    menu_message = await show_callback_message(
        callback,
        t(
            "review_rating_prompt",
            language,
        ),
        review_rating_keyboard(language),
    )

    await state.update_data(
        last_menu_message_id=menu_message.message_id
    )

@search_router.callback_query(
    F.data.startswith("review_rating:")
)
async def choose_review_rating(
    callback: CallbackQuery,
    state: FSMContext,
):
    language = await get_search_language(
        state,
        callback,
    )

    try:
        rating = int(
            (callback.data or "").split(":", 1)[1]
        )
    except (
        IndexError,
        TypeError,
        ValueError,
    ):
        await callback.answer(
            localized_review_error(
                "invalid rating",
                language,
            ),
            show_alert=True,
        )
        return

    if rating < 1 or rating > 5:
        await callback.answer(
            localized_review_error(
                "invalid rating",
                language,
            ),
            show_alert=True,
        )
        return

    await state.update_data(
        review_rating=rating
    )
    await state.set_state(
        SpecialistSearchFSM.entering_review_text
    )

    await callback.answer()

    menu_message = await show_callback_message(
        callback,
        t(
            "review_text_prompt",
            language,
        ),
        review_skip_text_keyboard(language),
    )

    await state.update_data(
        last_menu_message_id=menu_message.message_id
    )


@search_router.callback_query(
    F.data == "review_text_skip"
)
async def skip_review_text(
    callback: CallbackQuery,
    state: FSMContext,
):
    await create_review_from_state(
        callback,
        state,
        text=None,
    )


@search_router.message(
    SpecialistSearchFSM.entering_review_text
)
async def receive_review_text(
    message: Message,
    state: FSMContext,
):
    text = (message.text or "").strip()

    await delete_telegram_messages(
        bot=message.bot,
        chat_id=message.chat.id,
        message_ids=[message.message_id],
    )

    await create_review_from_state(
        message,
        state,
        text=text,
    )


async def show_review_flow_screen(
    *,
    event: CallbackQuery | Message,
    state: FSMContext,
    menu_message_id: int | str | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if isinstance(event, CallbackQuery):
        menu_message = await show_callback_message(
            event,
            text,
            reply_markup,
        )
        current_message_id = menu_message.message_id
    else:
        current_message_id = (
            await edit_or_replace_tracked_menu_message(
                message=event,
                menu_message_id=menu_message_id,
                text=text,
                reply_markup=reply_markup,
            )
        )

    await state.update_data(
        last_menu_message_id=current_message_id
    )

async def create_review_from_state(
    event: CallbackQuery | Message,
    state: FSMContext,
    text: str | None,
):
    data = await state.get_data()
    language = await get_search_language(state, event)
    contact_request_id = data.get(
        "review_contact_request_id"
    )
    review_thread_id = data.get(
        "review_thread_id"
    )
    review_thread_role = data.get(
        "review_thread_role"
    ) or "client"
    rating = data.get("review_rating")

    if not contact_request_id or not rating:
        if isinstance(event, CallbackQuery):
            await event.answer()

        await show_review_flow_screen(
            event=event,
            state=state,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=localized_review_error(
                "missing review data",
                language,
            ),
        )
        return

    if isinstance(event, CallbackQuery):
        await event.answer()

    try:
        async with get_session() as session:
            review_action = await (
                UserSearchReviewsService(
                    session
                ).create_contact_review(
                    platform_user_id=(
                        event.from_user.id
                    ),
                    contact_request_id=(
                        contact_request_id
                    ),
                    rating=rating,
                    text=text,
                    thread_id=review_thread_id,
                )
            )

        reviewer_user_id = (
            review_action.actor.user_id
        )

    except UserSearchReviewsAccessError:
        await show_review_flow_screen(
            event=event,
            state=state,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=t(
                "search_contact_user_not_found",
                language,
            ),
        )
        return

    except (
        ContactChatError,
        ReviewServiceError,
        UserSearchReviewsSelectionError,
        ValueError,
    ) as exc:

        await show_review_flow_screen(
            event=event,
            state=state,
            menu_message_id=data.get(
                "last_menu_message_id"
            ),
            text=localized_review_error(
                exc,
                language,
            ),
        )
        return

    if contact_request_id and review_thread_id:
        result_text = t(
            "review_created_archived",
            language,
        )
        result_keyboard = review_completed_keyboard(
            language=language,
            role=review_thread_role,
        )
    else:
        result_text = t(
            "review_created",
            language,
        )
        result_keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=t(
                            "search_back_to_filters_btn",
                            language,
                        ),
                        callback_data="search_filters",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=t(
                            "search_menu",
                            language,
                        ),
                        callback_data="search_menu",
                    )
                ],
            ]
        )

    await state.clear()

    await show_review_flow_screen(
        event=event,
        state=state,
        menu_message_id=data.get(
            "last_menu_message_id"
        ),
        text=result_text,
        reply_markup=result_keyboard,
    )

# MARKETPLACE_SPECIALIST_GEO_01_V1
