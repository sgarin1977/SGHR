import re
from uuid import UUID

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart, Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.repositories.contact import ContactChatRepository, current_order_proposer
from database.repositories.user import PlatformTelegramAccountUnlinkedError
from database.session import get_session
from handlers.start import clear_cabinet_navigation, normalize_language
from services.contact_chat import ContactChatService, ServiceOrderListItem
from services.specialist_cabinets import SpecialistCabinetsAccessError, SpecialistCabinetsSelectionError
from services.specialist_orders import SpecialistOrdersService
from services.specialist_profile import SpecialistProfileAccessError, SpecialistProfileService
from services.telegram_dialog_orders import order_terms_revision
from services.user_orders import TelegramOrderCard, load_telegram_order_card
from services.user_settings import UserSettingsNotFoundError, UserSettingsService
from ui.texts import t
from utils.telegram_cleanup import delete_telegram_messages, edit_or_replace_menu_message, edit_or_replace_tracked_menu_message


cabinet_orders_router = Router()
PAGE_SIZE = 5
STATUS_LABELS = {
    "draft": "cabinet_order_draft",
    "confirmed": "cabinet_order_confirmed",
    "completed": "cabinet_order_completed",
    "cancelled": "cabinet_order_cancelled",
}


def order_summary(order: ServiceOrderListItem, language: str) -> str:
    title = " · ".join(
        " ".join(value.split())[:90]
        for value in (
            order.specialist_name if order.is_client else order.client_name,
            order.profession_name,
        )
        if value and value.strip()
    )
    status = t(STATUS_LABELS.get(order.status, "cabinet_order_unknown"), language)
    lines = [value for value in (title, status) if value]
    if order.description:
        lines.append(order.description.strip()[:200])
    if order.schedule_text:
        lines.append(str(order.schedule_text).strip()[:100])
    if order.agreed_amount is not None:
        lines.append(f"{order.agreed_amount:.2f} {order.currency}")
    return "\n".join(lines)


ORDER_LINK = re.compile(r"order_([0-9a-f]{32})", re.IGNORECASE)
ORDER_CALLBACK = re.compile(r"CAB_ORDER:([0-9a-f]{32})(?::([cs]):([0-9]{1,8}))?")


class OrderStartArgument(Filter):
    async def __call__(self, message: Message, command: CommandObject) -> bool:
        return bool(command.args and command.args.casefold().startswith("order_"))


def order_card_text(card: TelegramOrderCard) -> str:
    order = card.order
    language = card.language
    heading = t("cabinet_order_card_title", language)
    status = t(STATUS_LABELS.get(order.status, "cabinet_order_unknown"), language)
    title = " · ".join(s.strip()[:100] for s in (card.counterpart, card.profession) if s and s.strip())
    lines = [heading, title, status]
    if card.viewer_user_id is not None:
        if order.status == "draft":
            lines[-1] = t("dialog_order_pending", language)
            key = "dialog_order_you_sent" if current_order_proposer(order) == card.viewer_user_id else "dialog_order_other_sent"
            if not card.history:
                lines.append(t(key, language))
        elif order.status == "confirmed":
            key = "dialog_order_you_confirmed" if order.confirmed_by == card.viewer_user_id else "dialog_order_other_confirmed"
            if not card.history:
                lines.append(t(key, language))
    if order.description:
        lines.append(order.description.strip()[:1800])
    schedule = (order.extra_metadata or {}).get("schedule_text")
    if isinstance(schedule, str) and schedule.strip():
        lines.append(schedule.strip()[:250])
    if order.start_at and order.end_at:
        lines.append(f"{order.start_at:%d.%m.%Y %H:%M %z} — {order.end_at:%d.%m.%Y %H:%M %z}")
    elif order.scheduled_at:
        lines.append(f"{order.scheduled_at:%d.%m.%Y %H:%M %z}")
    elif not schedule and card.viewer_user_id is not None:
        lines.append(t("dialog_order_schedule_later", language))
    if order.agreed_amount is not None:
        lines.append(f"{order.agreed_amount:.2f} {order.currency}")
    if card.history:
        labels = {
            "service_order_created": ("dialog_order_you_sent", "dialog_order_other_sent"),
            "service_order_updated": ("dialog_order_you_revised", "dialog_order_other_revised"),
            "service_order_reproposed": ("dialog_order_you_revised", "dialog_order_other_revised"),
            "service_order_confirmed": ("dialog_order_you_confirmed", "dialog_order_other_confirmed"),
        }
        lines.append("\n" + t("dialog_order_history", language))
        for event, actor_id, when in card.history:
            keys = labels.get(event)
            if keys:
                key = keys[0] if actor_id == card.viewer_user_id else keys[1]
                lines.append(f"{when:%d.%m.%Y %H:%M} UTC · {t(key, language)}")
    return "\n".join(line for line in lines if line)


def order_card_keyboard(
    language: str, back: str, *, card: TelegramOrderCard | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    if card is not None and card.viewer_user_id is not None:
        order = card.order
        if order.status == "draft" and current_order_proposer(order) != card.viewer_user_id:
            rows.append([InlineKeyboardButton(
                text=t("dialog_order_confirm", language),
                callback_data=f"DORD_OK:{order.id.hex}:{order_terms_revision(order)}",
            )])
        if order.status in {"draft", "confirmed"}:
            rows.append([InlineKeyboardButton(
                text=t("dialog_order_revise", language),
                callback_data=f"DORD_EDIT:{order.id.hex}:{order_terms_revision(order)}",
            )])
        rows.append([InlineKeyboardButton(
            text=t("messages_open_chat", language), callback_data=f"CONTACT_THREAD_OPEN:{order.thread_id.hex}",
        )])
    rows.extend([
        [InlineKeyboardButton(text=t("back", language), callback_data=back)],
        [InlineKeyboardButton(text=t("search_menu", language), callback_data="GLOBAL_MAIN_MENU")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def with_dialog_order(keyboard: InlineKeyboardMarkup, detail, language: str) -> InlineKeyboardMarkup:
    order_id = getattr(detail, "active_order_id", None)
    thread_id = getattr(detail, "thread_id", None)
    if isinstance(order_id, UUID):
        button = InlineKeyboardButton(text=t("dialog_order_view", language), callback_data=f"CAB_ORDER:{order_id.hex}")
    elif (
        isinstance(thread_id, UUID)
        and detail.contact_request_id
        and detail.thread_status in {"open", "waiting_client", "waiting_specialist", "in_discussion"}
    ):
        button = InlineKeyboardButton(text=t("dialog_order_agree", language), callback_data=f"DORD_NEW:{thread_id.hex}")
    else:
        return keyboard
    return InlineKeyboardMarkup(inline_keyboard=[[button], *keyboard.inline_keyboard])


async def read_order_card(telegram_id: int, order_id: UUID) -> TelegramOrderCard | None:
    try:
        async with get_session() as session:
            return await load_telegram_order_card(session, platform_user_id=telegram_id, order_id=order_id)
    except (UserSettingsNotFoundError, PlatformTelegramAccountUnlinkedError):
        return None


@cabinet_orders_router.callback_query(F.data.regexp(ORDER_CALLBACK))
async def open_order_card(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return
    match = ORDER_CALLBACK.fullmatch(callback.data or "")
    if match is None:
        await callback.answer()
        return
    value, role_code, page = match.groups()
    card = await read_order_card(callback.from_user.id, UUID(hex=value))
    if card is None:
        language = normalize_language(callback.from_user.language_code)
        await callback.answer(t("cabinet_order_card_unavailable", language), show_alert=True)
        return

    back = "CONTACT_NOTIFICATION_BACK"
    if role_code == ("c" if card.role == "client" else "s") and page is not None:
        back = f"CAB_ORDERS:{card.role}:{page}"
    await callback.answer()
    menu = await edit_or_replace_menu_message(
        callback=callback, text=order_card_text(card), reply_markup=order_card_keyboard(card.language, back, card=card),
    )
    await clear_cabinet_navigation(state)
    await state.update_data(last_menu_message_id=menu.message_id)


@cabinet_orders_router.message(CommandStart(deep_link=True, ignore_case=True), OrderStartArgument())
async def open_order_link(message: Message, state: FSMContext, command: CommandObject):
    if not message.from_user or message.chat.type != "private":
        return
    match = ORDER_LINK.fullmatch(command.args or "")
    card = await read_order_card(message.from_user.id, UUID(hex=match[1])) if match else None
    language = card.language if card else normalize_language(message.from_user.language_code)
    if card is None:
        await message.answer(t("cabinet_order_card_unavailable", language))
        return
    relevant = await state.get_data()
    await delete_telegram_messages(bot=message.bot, chat_id=message.chat.id, message_ids=[message.message_id])
    menu_id = await edit_or_replace_tracked_menu_message(
        message=message, menu_message_id=relevant.get("last_menu_message_id"),
        text=order_card_text(card), reply_markup=order_card_keyboard(language, "CONTACT_NOTIFICATION_BACK", card=card),
    )
    await clear_cabinet_navigation(state)
    await state.update_data(last_menu_message_id=menu_id)


def orders_keyboard(
    language: str, role: str, page: int, has_next: bool, *, order_ids: tuple[UUID, ...] = (),
) -> InlineKeyboardMarkup:
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton(
            text=t("client_dialogs_prev", language), callback_data=f"CAB_ORDERS:{role}:{page - 1}",
        ))
    if has_next:
        navigation.append(InlineKeyboardButton(
            text=t("client_dialogs_next", language), callback_data=f"CAB_ORDERS:{role}:{page + 1}",
        ))
    role_code = "c" if role == "client" else "s"
    rows = [
        [InlineKeyboardButton(
            text=t("cabinet_order_open_number", language).format(number=index),
            callback_data=f"CAB_ORDER:{order_id.hex}:{role_code}:{page}",
        )]
        for index, order_id in enumerate(order_ids, 1)
    ]
    if navigation:
        rows.append(navigation)
    rows.extend([
        [InlineKeyboardButton(
            text=t("back", language), callback_data="M_CABINET" if role == "client" else "M_SPECIALIST",
        )],
        [InlineKeyboardButton(text=t("search_menu", language), callback_data="GLOBAL_MAIN_MENU")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def load_orders(session, platform_user_id: int, role: str, page: int):
    limit = PAGE_SIZE + 1
    offset = page * PAGE_SIZE
    if role == "client":
        actor = await UserSettingsService(session).get_context(platform_user_id=platform_user_id)
        orders = await ContactChatService(ContactChatRepository(session)).list_user_service_orders(
            tenant_id=actor.tenant_id, user_id=actor.user_id, language=actor.interface_language,
            limit=limit, offset=offset, client_only=True,
        )
        return actor.interface_language, None, orders

    active = await SpecialistProfileService(session).get_active_profile(platform_user_id=platform_user_id)
    profile = active.result
    if profile is None:
        raise SpecialistProfileAccessError("Active cabinet required")
    actor = active.actor
    orders = await SpecialistOrdersService(session).list_orders_for_user(
        tenant_id=actor.tenant_id, user_id=actor.user_id, language=actor.language,
        professional_cabinet_id=profile.professional_cabinet_id, limit=limit, offset=offset,
    )
    return actor.language, profile.profession_name, orders.result


@cabinet_orders_router.callback_query(F.data.regexp(r"^CAB_ORDERS:(client|specialist):[0-9]{1,8}$"))
async def show_cabinet_orders(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return

    _, role, raw_page = callback.data.split(":")
    page = int(raw_page)
    fallback_language = normalize_language(callback.from_user.language_code)
    try:
        async with get_session() as session:
            language, profession, orders = await load_orders(session, callback.from_user.id, role, page)
    except UserSettingsNotFoundError:
        await callback.answer(t("billing_start_required", fallback_language), show_alert=True)
        return
    except (SpecialistProfileAccessError, SpecialistCabinetsAccessError, SpecialistCabinetsSelectionError):
        await callback.answer(t("cabinet_profile_not_found", fallback_language), show_alert=True)
        return

    await callback.answer()
    heading = t("cabinet_my_orders_btn", language)
    if profession:
        heading += " · " + profession[:100]
    visible = orders[:PAGE_SIZE]
    summaries = [f"{index}. {order_summary(order, language)}" for index, order in enumerate(visible, 1)]
    text = "\n\n".join([heading, *(summaries or [t("cabinet_orders_empty", language)])])
    message = await edit_or_replace_menu_message(
        callback=callback,
        text=text,
        reply_markup=orders_keyboard(
            language, role, page, len(orders) > PAGE_SIZE,
            order_ids=tuple(order.order_id for order in visible),
        ),
    )
    await state.update_data(last_menu_message_id=message.message_id)
