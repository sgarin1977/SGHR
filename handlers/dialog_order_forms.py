from asyncio import gather
from decimal import Decimal
import logging
import re
from secrets import token_hex
from uuid import UUID

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.repositories.user import PlatformTelegramAccountUnlinkedError
from database.session import get_session
from handlers.cabinet_orders import order_card_keyboard, order_card_text, read_order_card
from handlers.start import normalize_language
from services.contact_chat import ContactChatError
from services.telegram_dialog_orders import (
    TelegramDialogOrdersService,
    TelegramOrderAction,
    TelegramOrderTerms,
    TelegramOrderTermsChanged,
    order_terms_revision,
)
from services.user import UserService
from services.user_settings import UserSettingsNotFoundError
from ui.texts import t
from utils.telegram_cleanup import edit_or_replace_menu_message, edit_or_replace_tracked_menu_message


log = logging.getLogger(__name__)
dialog_order_form_router = Router()
AMOUNT = re.compile(r"([0-9]{1,10}(?:[.,][0-9]{1,2})?)\s+([A-Za-z]{3})")
OPEN = re.compile(r"^DORD_NEW:([0-9a-f]{32})$")
CONFIRM = re.compile(r"^DORD_OK:([0-9a-f]{32}):([0-9a-f]{16})$")
SKIP = re.compile(r"^DORD_SKIP:([0-9a-f]{12})$")
SEND = re.compile(r"^DORD_SEND:([0-9a-f]{12})$")
EDIT = re.compile(r"^DORD_EDIT:([0-9a-f]{32}):([0-9a-f]{16})$")
FIELD = re.compile(r"^DORD_FIELD:([dsa]):([0-9a-f]{12})$")
KEEP = re.compile(r"^DORD_KEEP:([0-9a-f]{12})$")
ACCESS_ERRORS = (ContactChatError, UserSettingsNotFoundError, PlatformTelegramAccountUnlinkedError)


class DialogOrderForm(StatesGroup):
    description = State()
    schedule = State()
    amount = State()
    review = State()


PROMPTS = {
    DialogOrderForm.description: "dialog_order_description_prompt",
    DialogOrderForm.schedule: "dialog_order_schedule_prompt",
    DialogOrderForm.amount: "dialog_order_amount_prompt",
}


EDIT_FIELDS = {
    "d": (DialogOrderForm.description, "dialog_order_edit_description"),
    "s": (DialogOrderForm.schedule, "dialog_order_edit_schedule"),
    "a": (DialogOrderForm.amount, "dialog_order_edit_amount"),
}


def parse_order_amount(value: str) -> tuple[str, str] | None:
    match = AMOUNT.fullmatch(value.strip())
    if not match:
        return None
    amount, currency = match.groups()
    return amount.replace(",", "."), currency.upper()


def form_view(form: dict, step: State) -> tuple[str, InlineKeyboardMarkup]:
    language = form["language"]
    title = t("dialog_order_agree", language)
    rows = []
    if step == DialogOrderForm.review and form.get("order_id"):
        title = t("dialog_order_revise", language)
        schedule = form["schedule"] or t("dialog_order_schedule_later", language)
        amount = f"{Decimal(form['amount']):.2f} {form['currency']}" if form["amount"] else t("dialog_order_amount_prompt", language)
        text = "\n\n".join((title, form["description"] or t("dialog_order_description_prompt", language), schedule, amount))
        for key, (_, label) in EDIT_FIELDS.items():
            rows.append([InlineKeyboardButton(text=t(label, language), callback_data=f"DORD_FIELD:{key}:{form['nonce']}")])
        if form["description"] and form["amount"]:
            rows.append([InlineKeyboardButton(text=t("dialog_order_send", language), callback_data=f"DORD_SEND:{form['nonce']}")])
    elif step == DialogOrderForm.review:
        amount = Decimal(form["amount"])
        schedule = form["schedule"] or t("dialog_order_schedule_later", language)
        text = f"{title}\n\n{form['description']}\n\n{schedule}\n{amount:.2f} {form['currency']}"
        rows.append([InlineKeyboardButton(
            text=t("dialog_order_send", language), callback_data=f"DORD_SEND:{form['nonce']}",
        )])
    else:
        text = f"{title}\n\n{t(PROMPTS[step], language)}"
        if step == DialogOrderForm.schedule:
            rows.append([InlineKeyboardButton(
                text=t("dialog_order_schedule_later", language), callback_data=f"DORD_SKIP:{form['nonce']}",
            )])
    rows.append([InlineKeyboardButton(
        text=t("back", language),
        callback_data=(
            f"DORD_KEEP:{form['nonce']}" if form.get("order_id") and step != DialogOrderForm.review
            else f"CAB_ORDER:{form['order_id']}" if form.get("order_id") else f"CONTACT_THREAD_OPEN:{form['thread_id']}"
        ),
    )])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def private_callback(callback: CallbackQuery) -> bool:
    return isinstance(callback.message, Message) and callback.message.chat.type == "private"


async def current_form(callback: CallbackQuery, state: FSMContext, step: State, nonce: str) -> dict | None:
    if not private_callback(callback):
        return None
    data = await state.get_data()
    form = data.get("dialog_order_form")
    if (
        form and form.get("nonce") == nonce
        and data.get("last_menu_message_id") == callback.message.message_id
        and await state.get_state() == step.state
    ):
        return form
    return None


async def render_callback_form(callback: CallbackQuery, state: FSMContext, form: dict, step: State):
    text, keyboard = form_view(form, step)
    menu = await edit_or_replace_menu_message(callback=callback, text=text, reply_markup=keyboard)
    await state.update_data(dialog_order_form=form, last_menu_message_id=menu.message_id)
    await state.set_state(step)


async def show_result_card(
    callback: CallbackQuery, state: FSMContext, order_id: UUID, *, delivery_failed: bool = False, answer: bool = True,
) -> None:
    card = await read_order_card(callback.from_user.id, order_id)
    if card is None:
        if answer:
            language = normalize_language(callback.from_user.language_code)
            await callback.answer(t("cabinet_order_card_unavailable", language), show_alert=True)
        return
    back = "CONTACT_NOTIFICATION_BACK"
    markup = callback.message.reply_markup
    if markup is not None:
        back = next(
            (button.callback_data for row in markup.inline_keyboard for button in row
             if button.callback_data and button.callback_data.startswith("CAB_ORDERS:")),
            back,
        )
    if answer:
        await callback.answer()
    text = order_card_text(card)
    if delivery_failed:
        text += "\n\n" + t("dialog_order_notification_failed", card.language)
    menu = await edit_or_replace_menu_message(
        callback=callback, text=text, reply_markup=order_card_keyboard(card.language, back, card=card),
    )
    await state.update_data(dialog_order_form=None, last_menu_message_id=menu.message_id)
    await state.set_state(None)


async def deliver_order_update(bot, action, *, confirmed: bool, revised: bool = False) -> bool:
    if not action.changed:
        return True
    try:
        async with get_session() as session:
            delivery = await UserService(session).get_telegram_delivery_context(user_id=action.other_user_id)
        if not delivery.platform_user_id:
            return False
        chat_id = int(delivery.platform_user_id)
        if chat_id <= 0:
            return False
        language = normalize_language(delivery.language_code)
        if confirmed:
            caption = "dialog_order_other_confirmed"
        else:
            caption = "dialog_order_other_revised" if revised else "dialog_order_other_sent"
        await bot.send_message(
            chat_id=chat_id, text=t(caption, language),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t("dialog_order_view", language), callback_data=f"CAB_ORDER:{action.order_id.hex}",
                ),
            ]]),
        )
        return True
    except (TelegramAPIError, ValueError):
        log.warning("telegram_order_notification_failed")
        return False


async def acknowledge_saved_order(callback: CallbackQuery) -> None:
    try:
        await callback.answer()
    except TelegramAPIError as error:
        log.warning("telegram_saved_order_callback_failed error_type=%s", type(error).__name__)


async def show_saved_order(
    callback: CallbackQuery,
    state: FSMContext,
    action: TelegramOrderAction,
    *,
    confirmed: bool,
    revised: bool = False,
) -> None:
    _, delivered = await gather(
        acknowledge_saved_order(callback),
        deliver_order_update(callback.bot, action, confirmed=confirmed, revised=revised),
    )
    await show_result_card(
        callback, state, action.order_id, delivery_failed=not delivered, answer=False,
    )


@dialog_order_form_router.callback_query(F.data.regexp(OPEN))
async def start_dialog_order(callback: CallbackQuery, state: FSMContext):
    if not private_callback(callback):
        await callback.answer()
        return
    thread_id = UUID(hex=OPEN.fullmatch(callback.data)[1])
    try:
        async with get_session() as session:
            language, existing_id = await TelegramDialogOrdersService(session).open_form(
                platform_user_id=callback.from_user.id, thread_id=thread_id,
            )
    except ACCESS_ERRORS:
        language = normalize_language(callback.from_user.language_code)
        await callback.answer(t("cabinet_order_card_unavailable", language), show_alert=True)
        return
    if existing_id is not None:
        await show_result_card(callback, state, existing_id)
        return
    await callback.answer()
    form = {"thread_id": thread_id.hex, "language": language, "nonce": token_hex(6)}
    await render_callback_form(callback, state, form, DialogOrderForm.description)


@dialog_order_form_router.callback_query(F.data.regexp(EDIT))
async def edit_dialog_order(callback: CallbackQuery, state: FSMContext):
    if not private_callback(callback):
        await callback.answer()
        return
    value, revision = EDIT.fullmatch(callback.data).groups()
    order_id = UUID(hex=value)
    card = await read_order_card(callback.from_user.id, order_id)
    if card is None or card.order.status not in {"draft", "confirmed"}:
        language = normalize_language(callback.from_user.language_code)
        await callback.answer(t("cabinet_order_card_unavailable", language), show_alert=True)
        return
    order = card.order
    if revision != order_terms_revision(order):
        await callback.answer(t("dialog_order_stale", card.language), show_alert=True)
        await show_result_card(callback, state, order_id, answer=False)
        return
    schedule = (order.extra_metadata or {}).get("schedule_text")
    if not schedule and order.start_at and order.end_at:
        schedule = f"{order.start_at:%d.%m.%Y %H:%M %z} — {order.end_at:%d.%m.%Y %H:%M %z}"
    elif not schedule and order.scheduled_at:
        schedule = f"{order.scheduled_at:%d.%m.%Y %H:%M %z}"
    elif not schedule and order.due_date:
        schedule = f"{order.due_date:%d.%m.%Y}"
    form = {
        "order_id": order_id.hex, "revision": revision, "thread_id": order.thread_id.hex,
        "language": card.language, "nonce": token_hex(6), "description": order.description or "",
        "schedule": schedule, "keep_schedule": True,
        "amount": str(order.agreed_amount) if order.agreed_amount is not None else "",
        "currency": order.currency,
    }
    await callback.answer()
    await render_callback_form(callback, state, form, DialogOrderForm.review)


@dialog_order_form_router.callback_query(F.data.regexp(FIELD))
async def edit_order_field(callback: CallbackQuery, state: FSMContext):
    field, nonce = FIELD.fullmatch(callback.data).groups()
    form = await current_form(callback, state, DialogOrderForm.review, nonce)
    if not form or not form.get("order_id"):
        language = normalize_language(callback.from_user.language_code)
        await callback.answer(t("dialog_order_form_expired", language), show_alert=True)
        return
    await callback.answer()
    await render_callback_form(callback, state, form, EDIT_FIELDS[field][0])


@dialog_order_form_router.callback_query(F.data.regexp(KEEP))
async def cancel_order_field_edit(callback: CallbackQuery, state: FSMContext):
    nonce = KEEP.fullmatch(callback.data)[1]
    current = await state.get_state()
    step = next((step for step, _ in EDIT_FIELDS.values() if step.state == current), None)
    form = await current_form(callback, state, step, nonce) if step is not None else None
    if not form or not form.get("order_id"):
        language = normalize_language(callback.from_user.language_code)
        await callback.answer(t("dialog_order_form_expired", language), show_alert=True)
        return
    await callback.answer()
    await render_callback_form(callback, state, form, DialogOrderForm.review)


@dialog_order_form_router.message(
    StateFilter(DialogOrderForm.description, DialogOrderForm.schedule, DialogOrderForm.amount),
    F.text, ~F.text.startswith("/"),
)
async def receive_order_form_text(message: Message, state: FSMContext):
    if message.chat.type != "private":
        return
    data = await state.get_data()
    form = data.get("dialog_order_form")
    if not form:
        return
    values = dict(form)
    language = values["language"]
    entered = (message.text or "").strip()
    current = await state.get_state()
    if current == DialogOrderForm.description.state:
        if not entered or len(entered) > 1000:
            await message.answer(t("dialog_order_description_prompt", language))
            return
        values["description"] = entered
        next_step = DialogOrderForm.schedule
    elif current == DialogOrderForm.schedule.state:
        if not entered or len(entered) > 250:
            await message.answer(t("dialog_order_schedule_prompt", language))
            return
        values["schedule"] = entered
        values["keep_schedule"] = False
        next_step = DialogOrderForm.amount
    else:
        parsed = parse_order_amount(entered)
        if parsed is None:
            await message.answer(t("dialog_order_amount_prompt", language))
            return
        values["amount"], values["currency"] = parsed
        next_step = DialogOrderForm.review

    if values.get("order_id"):
        next_step = DialogOrderForm.review
    text, keyboard = form_view(values, next_step)
    menu_id = await edit_or_replace_tracked_menu_message(
        message=message, menu_message_id=data.get("last_menu_message_id"),
        delete_source_message=True, text=text, reply_markup=keyboard,
    )
    await state.update_data(dialog_order_form=values, last_menu_message_id=menu_id)
    await state.set_state(next_step)


@dialog_order_form_router.callback_query(F.data.regexp(SKIP))
async def skip_order_schedule(callback: CallbackQuery, state: FSMContext):
    nonce = SKIP.fullmatch(callback.data)[1]
    form = await current_form(callback, state, DialogOrderForm.schedule, nonce)
    language = normalize_language(callback.from_user.language_code)
    if form is None:
        await callback.answer(t("dialog_order_form_expired", language), show_alert=True)
        return
    await callback.answer()
    step = DialogOrderForm.review if form.get("order_id") else DialogOrderForm.amount
    await render_callback_form(callback, state, {**form, "schedule": None, "keep_schedule": False}, step)


@dialog_order_form_router.callback_query(F.data.regexp(SEND))
async def send_order_terms(callback: CallbackQuery, state: FSMContext):
    nonce = SEND.fullmatch(callback.data)[1]
    form = await current_form(callback, state, DialogOrderForm.review, nonce)
    language = normalize_language(callback.from_user.language_code)
    if form is None:
        await callback.answer(t("dialog_order_form_expired", language), show_alert=True)
        return
    try:
        terms = TelegramOrderTerms(
            description=form["description"], schedule_text=form["schedule"],
            amount=Decimal(form["amount"]), currency=form["currency"],
        )
        async with get_session() as session:
            service = TelegramDialogOrdersService(session)
            if form.get("order_id"):
                action = await service.revise(
                    platform_user_id=callback.from_user.id, order_id=UUID(hex=form["order_id"]),
                    revision=form["revision"], terms=terms, keep_schedule=form["keep_schedule"],
                )
            else:
                action = await service.propose(
                    platform_user_id=callback.from_user.id, thread_id=UUID(hex=form["thread_id"]), terms=terms,
                )
    except TelegramOrderTermsChanged:
        await callback.answer(t("dialog_order_stale", form["language"]), show_alert=True)
        if form.get("order_id"):
            await show_result_card(callback, state, UUID(hex=form["order_id"]), answer=False)
        return
    except (*ACCESS_ERRORS, ValueError):
        await callback.answer(t("cabinet_order_card_unavailable", form["language"]), show_alert=True)
        return
    await show_saved_order(callback, state, action, confirmed=False, revised=bool(form.get("order_id")))


@dialog_order_form_router.callback_query(F.data.regexp(CONFIRM))
async def confirm_dialog_order(callback: CallbackQuery, state: FSMContext):
    if not private_callback(callback):
        await callback.answer()
        return
    value, revision = CONFIRM.fullmatch(callback.data).groups()
    order_id = UUID(hex=value)
    language = normalize_language(callback.from_user.language_code)
    try:
        async with get_session() as session:
            action = await TelegramDialogOrdersService(session).confirm(
                platform_user_id=callback.from_user.id, order_id=order_id, revision=revision,
            )
    except TelegramOrderTermsChanged:
        await callback.answer(t("dialog_order_stale", language), show_alert=True)
        await show_result_card(callback, state, order_id, answer=False)
        return
    except ACCESS_ERRORS:
        await callback.answer(t("cabinet_order_card_unavailable", language), show_alert=True)
        return
    await show_saved_order(callback, state, action, confirmed=True)
