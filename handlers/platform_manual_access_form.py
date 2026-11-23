"""Private Super Admin draft for CON-B007 manual access."""
from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from api.telegram_auth import TelegramAuthenticationError
from handlers import platform_bank_transfer_form as bank_form
from handlers.construction.construction_lead_create import lock_for, private
from handlers.platform_subscription_admin_ui import VIEW as SELECTOR
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.api_idempotency import IDEMPOTENCY_RETENTION
from services.platform_subscription_admin_bot_api import (
    apply_entitlement_action, confirm_bank_transfer, grant_manual_access, prepare_entitlement_action,
    prepare_manual_access, read_organizations,
)
from ui import platform_entitlement_management as entitlement_ui
from ui.platform_manual_access_form import tr
from ui.texts import t
from utils.telegram_cleanup import delete_telegram_messages, edit_or_replace_menu_message

PREFIX = "SAG:"
DRAFT = "platform_manual_access_draft"
PENDING = "platform_manual_access_pending"
TEXT_PHASES = {"valid_from", "valid_until", "quota_limit", "reason"} | bank_form.TEXT_PHASES
SOURCES = ("MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL")
POLICIES = ("REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS")
OPTIONS = {
    "source_type": SOURCES,
    "valid_until": ("no_end",),
    "quota_mode": ("LIMITED", "UNLIMITED"),
    "post_expiry_policy": POLICIES,
}


class ManualAccessForm(StatesGroup):
    entering_text = State()


def button(text, view, action):
    return InlineKeyboardButton(text=text, callback_data=f"{PREFIX}{view['nonce']}:{action}")


def open_button(language, selected):
    return button(tr("title", language), selected, "open")


def bank_transfer_button(language, selected):
    return button(bank_form.tr("title", language), selected, "bank")


def snapshot(data):
    return tuple(data.get(key) for key in (SELECTOR, DRAFT, "last_menu_message_id"))


async def invalidate_navigation(handler, event, data):
    state = data.get("state")
    if (
        state is not None and event.message is not None and private(event)
        and not (event.data or "").startswith(PREFIX)
        and (await state.get_data()).get(DRAFT)
    ):
        await state.update_data(**{DRAFT: None})
        if await state.get_state() == ManualAccessForm.entering_text.state:
            await state.set_state(None)
    return await handler(event, data)


def bound(view, selection, user_id, message_id):
    return (
        isinstance(view, dict) and isinstance(selection, dict)
        and (
            (
                selection.get("phase") == "entitlement_card"
                and isinstance(view.get("entitlement"), dict)
                and isinstance(selection.get("entitlement"), dict)
                and view["entitlement"]["id"] == selection["entitlement"]["id"]
            ) if view.get("lifecycle_action") else selection.get("phase") == "selected"
        )
        and view.get("telegram_user_id") == selection.get("telegram_user_id") == user_id
        and view.get("target_tenant_id") == selection.get("selected_tenant_id")
        and view.get("selector_nonce") == selection.get("nonce")
        and view.get("user_id") == selection.get("user_id")
        and view.get("session_tenant_id") == selection.get("session_tenant_id")
        and view.get("menu_id") == message_id
    )


def choose(view, value):
    fields, phase = dict(view["fields"]), view["phase"]
    if value not in OPTIONS.get(phase, ()):
        raise ValueError("Unknown choice.")
    if phase == "source_type":
        fields["source_type"] = value
        phase = "valid_from"
    elif phase == "valid_until":
        fields["valid_until"] = None
        phase = "reason" if view.get("lifecycle_action") else "quota_mode"
    elif phase == "quota_mode":
        fields["quota_mode"] = value
        if value == "UNLIMITED":
            fields["quota_limit"] = None
            phase = "post_expiry_policy"
        else:
            phase = "quota_limit"
    else:
        fields["post_expiry_policy"] = value
        phase = "reason"
    return {**view, "fields": fields, "phase": phase}


def parse_text(view, value):
    fields, phase = dict(view["fields"]), view["phase"]
    if phase in ("valid_from", "valid_until"):
        instant = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        if phase == "valid_until" and instant <= datetime.fromisoformat(fields["valid_from"]):
            raise ValueError("End must follow start.")
        fields[phase] = instant.isoformat()
        if phase == "valid_from":
            phase = "valid_until"
        else:
            phase = "reason" if view.get("lifecycle_action") else "quota_mode"
    elif phase == "quota_limit":
        number = value.strip()
        if not number.isascii() or not number.isdecimal():
            raise ValueError("Invalid quota.")
        digits = number.lstrip("0") or "0"
        if len(digits) > 19 or int(digits) > 2**63 - 1:
            raise ValueError("Invalid quota.")
        fields[phase] = int(digits)
        phase = "post_expiry_policy"
    elif phase == "reason":
        fields[phase] = value.strip()
        action = view.get("lifecycle_action")
        target = UUID(view["target_tenant_id"])
        if action:
            period = {"valid_until": fields["valid_until"]} if action == "period" else {}
            payload = prepare_entitlement_action(
                action, target_tenant_id=target, entitlement=view["entitlement"],
                reason=fields["reason"], **period,
            )
        else:
            payload = prepare_manual_access(target, fields)
        return {**view, "phase": "review", "fields": fields, "payload": payload}
    else:
        raise ValueError("Unexpected text input.")
    return {**view, "fields": fields, "phase": phase}


def render(view):
    language, phase = view["language"], view["phase"]
    if view.get("bank_transfer"):
        text, choices = bank_form.render(view)
        rows = [[button(label, view, action)] for label, action in choices]
        back = "super_admin_back_to_menu_btn" if phase in (
            "retry", "retry_expired", "issued", "conflict", "invalid",
        ) else "cancel"
        rows.append([InlineKeyboardButton(text=t(back, language), callback_data="SA_PANEL")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    lifecycle = bool(view.get("lifecycle_action"))
    if lifecycle:
        text = lifecycle_text(view)
    else:
        text = [tr("title", language), view["name"], "", tr(phase, language)]
    if view.get("notice"):
        text.append(t(view["notice"], language))
    rows = []
    if phase in ("review", "retry", "issued") and not lifecycle:
        body = view["payload"]
        start = datetime.fromisoformat(body["valid_from"]).strftime("%Y-%m-%d %H:%M UTC")
        end = body["valid_until"]
        end = datetime.fromisoformat(end).strftime("%Y-%m-%d %H:%M UTC") if end else tr("no_end", language)
        quota = body["quota_limit"] if body["quota_mode"] == "LIMITED" else tr("UNLIMITED", language)
        for label, value in (
            ("source_type", tr(body["source_type"], language)),
            ("valid_from", start), ("valid_until", end), ("quota_mode", quota),
            ("post_expiry_policy", tr(body["post_expiry_policy"], language)),
            ("reason", body["reason"][:1200] + ("…" if len(body["reason"]) > 1200 else "")),
        ):
            text.append(f"{tr(label, language)}: {value}")
    elif phase in ("valid_from", "valid_until"):
        text.append(tr("date_format", language))

    if phase == "review":
        label = entitlement_ui.tr("confirm", language) if lifecycle else tr("confirm", language)
        rows.append([button(label, view, "confirm")])
    elif phase == "retry":
        rows.append([button(tr("retry_button", language), view, "retry")])
    for index, key in enumerate(OPTIONS.get(phase, ())):
        rows.append([button(tr(key, language), view, str(index))])
    back = "super_admin_back_to_menu_btn" if phase in (
        "retry", "retry_expired", "issued", "conflict", "invalid",
    ) else "cancel"
    rows.append([InlineKeyboardButton(text=t(back, language), callback_data="SA_PANEL")])
    return "\n".join(text), InlineKeyboardMarkup(inline_keyboard=rows)


async def publish(event, state, saved, updated, *, typed=False):
    if snapshot(await state.get_data()) != saved:
        return
    view = {**updated, "nonce": uuid4().hex}
    text, markup = render(view)
    if typed:
        message = await event.answer(text, reply_markup=markup)
    else:
        message = await edit_or_replace_menu_message(callback=event, text=text, reply_markup=markup)
    message_id = message.message_id
    if snapshot(await state.get_data()) != saved:
        if typed:
            await delete_telegram_messages(
                bot=event.bot, chat_id=event.chat.id, message_ids=[message_id],
            )
        return
    await state.update_data(last_menu_message_id=message_id, **{DRAFT: {**view, "menu_id": message_id}})
    await state.set_state(ManualAccessForm.entering_text if view["phase"] in TEXT_PHASES else None)
    if typed and view["menu_id"] != message_id:
        await delete_telegram_messages(
            bot=event.bot, chat_id=event.chat.id, message_ids=[view["menu_id"]],
        )



def operations(data):
    value = data.get(PENDING)
    return dict(value) if isinstance(value, dict) else {}


def operation_key(view):
    prefix = ":".join(view[key] for key in ("user_id", "session_tenant_id", "target_tenant_id"))
    if view.get("bank_transfer"):
        return f"{prefix}:bank-transfer"
    entitlement = view.get("entitlement")
    return f"{prefix}:{entitlement['id']}" if isinstance(entitlement, dict) else prefix



def lifecycle_actions(status):
    if status in ("FREE", "ACTIVE", "GRACE_PERIOD"):
        return ("suspend", "revoke", "period")
    if status == "SUSPENDED":
        return ("resume", "revoke", "period")
    return ("revoke", "period") if status == "EXPIRED" else ()


def lifecycle_buttons(selection, data):
    item = selection["entitlement"]
    scoped = {**selection, "target_tenant_id": selection["selected_tenant_id"]}
    language = selection["language"]
    if operation_key(scoped) in operations(data):
        return [[button(tr("retry_button", language), selection, "life_pending")]]
    return [
        [button(entitlement_ui.tr(action, language), selection, f"life_{action}")]
        for action in lifecycle_actions(item["status"])
    ]


def start_lifecycle(selection, action, data):
    entitlement = selection.get("entitlement")
    target = selection.get("selected_tenant_id")
    if not isinstance(entitlement, dict) or not target or entitlement.get("tenant_id") != target:
        return None
    name = " ".join(selection["selected_name"].split()) or target
    view = {
        "entitlement": entitlement, "target_tenant_id": target,
        "selector_nonce": selection["nonce"], "user_id": selection["user_id"],
        "session_tenant_id": selection["session_tenant_id"],
        "telegram_user_id": selection["telegram_user_id"],
        "name": name[:350], "language": selection["language"],
    }
    operation = operations(data).get(operation_key(view))
    if action == "pending":
        prior = operation.get("entitlement") if isinstance(operation, dict) else None
        if (
            not isinstance(prior, dict) or prior.get("id") != entitlement["id"]
            or operation.get("lifecycle_action") not in ("suspend", "resume", "revoke", "period")
            or not isinstance(operation.get("payload"), dict)
        ):
            return None
        return {
            **view, "phase": "retry", "lifecycle_action": operation["lifecycle_action"],
            "entitlement": prior, "payload": operation["payload"],
        }
    if operation is not None or action not in lifecycle_actions(entitlement["status"]):
        return None
    return {
        **view, "lifecycle_action": action,
        "fields": {"valid_from": entitlement["valid_from"]},
        "phase": "valid_until" if action == "period" else "reason",
    }


def lifecycle_text(view):
    from api.routes.platform_module_entitlements import PlatformModuleEntitlementData

    language, phase = view["language"], view["phase"]
    action = view["lifecycle_action"]
    if phase == "issued":
        key = "saved" if view["receipt"]["meta"]["changed"] else "unchanged"
        heading = entitlement_ui.tr(key, language)
    elif phase in ("conflict", "reason", "retry_expired", "invalid"):
        heading = entitlement_ui.tr(phase, language)
    elif phase == "valid_until":
        heading = entitlement_ui.tr("new_end", language)
    else:
        heading = tr(phase, language)
    lines = [entitlement_ui.tr(action, language), view["name"], "", heading]
    if view.get("notice") == "admin_access_denied":
        return lines
    if phase in ("review", "retry", "issued"):
        data = view["receipt"]["data"] if phase == "issued" else view["entitlement"]
        item = PlatformModuleEntitlementData.model_validate(data)
        lines.extend(("", *entitlement_ui.detail_lines(item, language)))
        body = view["payload"]
        if action == "period" and phase != "issued":
            proposed = body["valid_until"]
            end = (
                datetime.fromisoformat(proposed).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
                if proposed is not None else tr("no_end", language)
            )
            lines.append(f"{entitlement_ui.tr('new_end', language)}: {end}")
        reason = body["reason"]
        preview = reason[:1200] + ("…" if len(reason) > 1200 else "")
        lines.append(f"{entitlement_ui.tr('reason_label', language)}: {preview}")
    return lines


async def execute(callback, state, saved, view, *, action, bot, event_update):
    data = await state.get_data()
    if snapshot(data) != saved:
        return

    pending = operations(data)
    slot = operation_key(view)
    operation = pending.get(slot)
    if action == "confirm":
        if view["phase"] != "review" or operation is not None:
            return
        operation = {
            "payload": deepcopy(view["payload"]), "key": uuid4().hex,
            "expires_at": (datetime.now(UTC) + IDEMPOTENCY_RETENTION).isoformat(),
        }
        if view.get("lifecycle_action"):
            operation.update(
                lifecycle_action=view["lifecycle_action"], entitlement=deepcopy(view["entitlement"]),
            )
        if view.get("bank_transfer"):
            operation["plan"] = deepcopy(view["plan"])
    elif (
        action != "retry" or view["phase"] != "retry" or not isinstance(operation, dict)
        or operation.get("payload") != view.get("payload")
        or not isinstance(operation.get("key"), str)
        or operation.get("lifecycle_action") != view.get("lifecycle_action")
        or operation.get("entitlement") != view.get("entitlement")
        or operation.get("plan") != view.get("plan")
    ):
        return

    try:
        expires_at = datetime.fromisoformat(operation["expires_at"])
    except (KeyError, TypeError, ValueError):
        return
    if expires_at.tzinfo is None:
        return
    if datetime.now(UTC) >= expires_at:
        pending.pop(slot, None)
        await state.update_data(**{PENDING: pending})
        await publish(callback, state, saved, {**view, "phase": "retry_expired"})
        return

    pending[slot] = operation
    sending = {**view, "phase": "sending", "nonce": uuid4().hex}
    await state.update_data(**{DRAFT: sending, PENDING: pending})
    selection, _, menu_id = saved
    expected = (selection, sending, menu_id)
    if snapshot(await state.get_data()) != expected:
        return

    resolved = False
    notice = None
    receipt = None
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
            fields = {
                "telegram_user_id": view["telegram_user_id"], "user_id": UUID(view["user_id"]),
                "session_tenant_id": UUID(view["session_tenant_id"]),
                "target_tenant_id": UUID(view["target_tenant_id"]),
                "payload": deepcopy(operation["payload"]), "idempotency_key": operation["key"],
            }
            if view.get("lifecycle_action"):
                receipt = await apply_entitlement_action(
                    entry, action=operation["lifecycle_action"],
                    entitlement=deepcopy(operation["entitlement"]), **fields,
                )
            elif view.get("bank_transfer"):
                receipt = await confirm_bank_transfer(
                    entry, plan_id=UUID(operation["plan"]["id"]), **fields,
                )
            else:
                await grant_manual_access(entry, **fields)
    except ConstructionApiClientError as error:
        resolved = error.status_code in (400, 404, 422) or (
            error.status_code == 409 and error.code != "idempotency_in_progress"
        )
        if resolved:
            phase = "conflict" if error.code == "ENTITLEMENT_CONFLICT" else "invalid"
        else:
            phase = "retry"
            if error.status_code in (401, 403):
                notice = "admin_access_denied"
            elif error.status_code == 429:
                notice = "construction_bot_rate_limited"
    except TelegramAuthenticationError:
        phase, notice = "retry", "admin_access_denied"
    except ValueError:
        phase, resolved = "invalid", True
    else:
        phase, resolved = "issued", True

    if resolved:
        latest = operations(await state.get_data())
        if latest.get(slot) == operation:
            del latest[slot]
            await state.update_data(**{PENDING: latest})

    updated = {**sending, "phase": phase, "notice": notice}
    if receipt is not None:
        updated["receipt"] = receipt
    await publish(callback, state, expected, updated)


async def dispatch(callback, state, *, bot, event_update):
    language = callback.from_user.language_code or "ru"
    if callback.message is None or not private(callback):
        await callback.answer(t("construction_bot_private", language), show_alert=True)
        return

    async with lock_for(bot, callback.from_user.id):
        saved = snapshot(await state.get_data())
        selection, draft, menu_id = saved
        parts = callback.data.split(":")
        if len(parts) != 3 or menu_id != callback.message.message_id:
            await callback.answer()
            return
        _, nonce, action = parts

        if action.startswith("life_"):
            if (
                not isinstance(selection, dict) or draft is not None
                or selection.get("phase") != "entitlement_card" or selection.get("nonce") != nonce
                or selection.get("menu_id") != menu_id
                or selection.get("telegram_user_id") != callback.from_user.id
                or await state.get_state() is not None
            ):
                await callback.answer()
                return
            draft = start_lifecycle(selection, action.removeprefix("life_"), await state.get_data())
            if draft is None:
                await callback.answer()
                return
        elif action in ("open", "bank"):
            if (
                not isinstance(selection, dict) or draft is not None
                or selection.get("phase") != "selected" or selection.get("nonce") != nonce
                or selection.get("menu_id") != menu_id
                or selection.get("telegram_user_id") != callback.from_user.id
                or await state.get_state() is not None
            ):
                await callback.answer()
                return
            language = selection["language"]
            try:
                async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
                    items, _ = await read_organizations(
                        entry, telegram_user_id=callback.from_user.id,
                        user_id=UUID(selection["user_id"]),
                        session_tenant_id=UUID(selection["session_tenant_id"]),
                        after_id=UUID(selection["page_cursor"]) if selection.get("page_cursor") else None,
                    )
                item = next(row for row in items if row["id"] == selection.get("selected_tenant_id"))
            except ConstructionApiClientError as error:
                key = "admin_access_denied" if error.status_code in (401, 403) else (
                    "construction_bot_rate_limited" if error.status_code == 429 else "construction_bot_error"
                )
                await callback.answer(t(key, language), show_alert=True)
                return
            except (StopIteration, TelegramAuthenticationError, KeyError, ValueError, TypeError):
                await callback.answer(t("admin_access_denied", language), show_alert=True)
                return
            draft = {
                "phase": "source_type", "fields": {}, "language": language,
                "telegram_user_id": callback.from_user.id, "target_tenant_id": item["id"],
                "selector_nonce": nonce, "user_id": selection["user_id"],
                "session_tenant_id": selection["session_tenant_id"],
                "name": (" ".join(item["name"].split()) or item["id"])[:350],
            }
            if action == "bank":
                draft["bank_transfer"] = True
            operation = operations(await state.get_data()).get(operation_key(draft))
            if isinstance(operation, dict):
                draft = {**draft, "phase": "retry", "payload": operation["payload"]}
                if draft.get("bank_transfer"):
                    draft["plan"] = operation["plan"]
            elif draft.get("bank_transfer"):
                draft = await bank_form.plan_page(draft, bot=bot, event_update=event_update)
        elif bound(draft, selection, callback.from_user.id, menu_id) and draft["nonce"] == nonce:
            if action in ("confirm", "retry"):
                await callback.answer()
                await execute(callback, state, saved, draft, action=action, bot=bot, event_update=event_update)
                return
            if draft.get("bank_transfer"):
                if (
                    action == "bank_next" and draft["phase"] == "bank_plans"
                    and draft.get("next_cursor")
                ):
                    draft = await bank_form.plan_page(
                        draft, bot=bot, event_update=event_update, cursor=draft["next_cursor"],
                    )
                else:
                    try:
                        draft = bank_form.choose(draft, action)
                    except ValueError:
                        await callback.answer(t("construction_bot_error", language), show_alert=True)
                        return
                    if draft is None:
                        await callback.answer()
                        return
            else:
                options = OPTIONS.get(draft["phase"], ())
                if len(action) != 1 or action not in "0123456789" or int(action) >= len(options):
                    await callback.answer()
                    return
                draft = choose(draft, options[int(action)])
        else:
            await callback.answer()
            return

        await callback.answer()
        await publish(callback, state, saved, draft)


async def receive(message, state, *, bot):
    if not private(message) or not message.text:
        return
    async with lock_for(bot, message.from_user.id):
        saved = snapshot(await state.get_data())
        selection, draft, menu_id = saved
        if (
            not bound(draft, selection, message.from_user.id, menu_id)
            or draft["phase"] not in TEXT_PHASES
            or await state.get_state() != ManualAccessForm.entering_text.state
        ):
            return
        try:
            parser = bank_form.parse_text if draft.get("bank_transfer") else parse_text
            updated = parser(draft, message.text)
        except ValueError:
            await message.answer(tr("invalid", draft["language"]))
            return
        await publish(message, state, saved, updated, typed=True)
