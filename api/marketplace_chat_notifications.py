"""Best-effort Telegram notices for committed, private marketplace messages."""
import asyncio
import logging
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from api.platform_bot_context import SCOPE_KEY, validate_platform_bot_context
from services.api_platform_principal import build_api_platform_principal_service
from services.user import UserService
from ui.texts import t

CHAT_NOTICE_PREFIX = "RL:notice:"
logger = logging.getLogger(__name__)


def chat_notice_callback(kind, thread_id):
    return f"{CHAT_NOTICE_PREFIX}{kind}:{thread_id.hex}"


def parse_chat_notice(value):
    kind, _, raw_id = value.removeprefix(CHAT_NOTICE_PREFIX).partition(":")
    if not value.startswith(CHAT_NOTICE_PREFIX) or kind not in ("r", "j") or len(raw_id) != 32:
        raise ValueError("Invalid chat notice.")
    thread_id = UUID(hex=raw_id)
    if raw_id != thread_id.hex:
        raise ValueError("Invalid chat notice.")
    return kind, thread_id


async def get_telegram_destination(session, user_id):
    await build_api_platform_principal_service(session=session).require_principal(user_id=user_id)
    delivery = await UserService(session).get_telegram_delivery_context(user_id=user_id)
    value = delivery.platform_user_id
    if not value or not value.isascii() or not value.isdecimal():
        return None
    chat_id = int(value)
    if not 0 < chat_id < 2**63 or value != str(chat_id):
        return None
    return chat_id, (delivery.language_code or "ru").strip().lower()


def format_chat_notice(details, *, kind, language, notice_key):
    lines = [t(notice_key or "marketplace_chat_notice_" + kind, language)]
    if kind == "j":
        lines.append(" ".join(details["vacancy_title"].split())[:160])
    else:
        property_type = details["property_type"]
        if property_type in ("apartment", "house", "room"):
            label = t("rental_" + property_type, language)
        else:
            label = property_type.replace("_", " ") if property_type else t("rental_title", language)
        city = " ".join((details["city_name"] or "").split())[:100]
        lines.append(" · ".join(part for part in (label, city) if part))
        description = " ".join((details["description"] or "").split())
        if description:
            lines.append(description if len(description) <= 120 else description[:119] + "…")
        lines.append(f"{details['check_in']:%d.%m.%Y} — {details['check_out']:%d.%m.%Y}")
    return "\n".join(lines)


async def notify_chat_message(request, *, service, principal, kind, thread_id, created, notice_key=None):
    if not created:
        return
    try:
        context = validate_platform_bot_context(request.scope.get(SCOPE_KEY))
        if context.send_telegram_message is None:
            return
        async with asyncio.timeout(3):
            details = await service.chat_notification_context(principal=principal, thread_id=thread_id)
            if details is None:
                return
            recipient = details["recipient_id"]
            if recipient == principal.user_id:
                return
            destination = await get_telegram_destination(service.session, recipient)
            if destination is None:
                return
            chat_id, language = destination
            button = InlineKeyboardButton(
                text=t("marketplace_chat_open", language),
                callback_data=chat_notice_callback(kind, thread_id),
            )
            await context.send_telegram_message(
                chat_id, format_chat_notice(details, kind=kind, language=language, notice_key=notice_key),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]), parse_mode=None,
            )
    except Exception as error:
        logger.warning("Marketplace chat notification unavailable (%s)", type(error).__name__)
