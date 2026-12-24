from __future__ import annotations

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from database.session import get_session
from handlers.start import clear_cabinet_navigation, normalize_language
from ui.texts import t
from utils.telegram_cleanup import edit_or_replace_menu_message
from services.specialist_cabinets import SpecialistCabinetsAccessError, SpecialistCabinetsService


# MARKETPLACE_UX_202_SPECIALIST_HOME
def cabinet_menu_keyboard(
    language: str, *, unread_count: int = 0, active_order_count: int = 0
) -> InlineKeyboardMarkup:
    dialogs = t("specialist_dialogs_btn", language)
    if unread_count:
        dialogs += f" · {unread_count}"
    orders = t("cabinet_my_orders_btn", language)
    if active_order_count:
        orders += f" · {active_order_count}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("spec_switch_working_cabinet", language), callback_data="SPEC_PRO_CABINETS")],
        [InlineKeyboardButton(text=dialogs, callback_data="SPEC_DIALOGS")],
        [InlineKeyboardButton(text=orders, callback_data="CAB_ORDERS:specialist:0")],
        [InlineKeyboardButton(text=t("specialist_profile_services_btn", language), callback_data="SPEC_SERVICES")],
        [InlineKeyboardButton(text=t("cabinet_my_profile_btn", language), callback_data="CAB_PROFILE_VIEW")],
        [InlineKeyboardButton(text=t("search_menu", language), callback_data="GLOBAL_MAIN_MENU")],
    ])


def specialist_cabinet_publication_text(
    status: str | None,
    language: str,
) -> str:
    normalized = status or "draft"

    if normalized == "approved":
        key = "specialist_cabinet_published"
    elif normalized == "pending_moderation":
        key = "specialist_cabinet_pending"
    elif normalized == "rejected":
        key = "specialist_cabinet_rejected"
    elif normalized == "hidden":
        key = "specialist_cabinet_hidden"
    elif normalized == "blocked":
        key = "specialist_cabinet_blocked"
    elif normalized == "deleted":
        key = "specialist_cabinet_deleted"
    else:
        key = "specialist_cabinet_draft"

    return t(key, language)


def format_specialist_cabinet_text(
    *, display_name: str, status: str | None, availability_status: str | None,
    other_unread_count: int, language: str,
) -> str:
    availability_keys = {
        "available": "spec_accepting_orders",
        "temporarily_unavailable": "spec_orders_paused",
        "busy": "spec_availability_busy",
        "vacation": "spec_availability_vacation",
    }
    label = availability_keys.get(availability_status)
    header = f"{display_name} · {t(label, language)}" if label else display_name
    lines = [header, specialist_cabinet_publication_text(status, language)]
    if other_unread_count:
        lines.append(t("spec_other_cabinets_unread", language).format(count=other_unread_count))
    return "\n\n".join(lines)


async def build_specialist_cabinet_payload(
    telegram_id: int | str,
    fallback_language: str | None,
) -> tuple[
    str,
    str,
    InlineKeyboardMarkup | None,
]:
    language = normalize_language(
        fallback_language
    )

    try:
        async with get_session() as session:
            result = await (
                SpecialistCabinetsService(
                    session
                ).open_cabinet(
                    platform_user_id=telegram_id,
                )
            )
    except SpecialistCabinetsAccessError:
        return (
            language,
            t(
                "billing_start_required",
                language,
            ),
            None,
        )

    language = result.language
    context = result.context

    if not context.user_found:
        return (
            language,
            t(
                "billing_start_required",
                language,
            ),
            None,
        )

    if not context.specialist_found:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=t(
                            "menu_offer_services",
                            language,
                        ),
                        callback_data="SS_START",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=t(
                            "search_menu",
                            language,
                        ),
                        callback_data="BILL_MENU",
                    )
                ],
            ]
        )

        return (
            language,
            t(
                "specialist_no_profile_start",
                language,
            ),
            keyboard,
        )

    profession_name = (
        ", ".join(context.profession_names)
        or "-"
    )

    text = format_specialist_cabinet_text(
        display_name=profession_name,
        status=context.status,
        availability_status=context.availability_status,
        other_unread_count=context.other_unread_count,
        language=language,
    )

    keyboard = cabinet_menu_keyboard(
        language, unread_count=context.unread_count, active_order_count=context.active_order_count
    )

    return language, text, keyboard


async def show_specialist_cabinet(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    callback_answered: bool = False,
):
    if not callback_answered:
        await callback.answer()

    language, text, keyboard = (
        await build_specialist_cabinet_payload(
            callback.from_user.id,
            callback.from_user.language_code,
        )
    )

    await clear_cabinet_navigation(state)

    menu_message = await edit_or_replace_menu_message(
        callback=callback,
        text=text,
        reply_markup=keyboard,
    )

    await state.update_data(
        last_menu_message_id=menu_message.message_id
    )


async def send_specialist_cabinet_message(message: Message, state: FSMContext):
    if not message.from_user:
        return

    _, text, keyboard = await build_specialist_cabinet_payload(
        message.from_user.id,
        message.from_user.language_code,
    )

    await clear_cabinet_navigation(state)
    await message.answer(
        text,
        reply_markup=keyboard,
    )
