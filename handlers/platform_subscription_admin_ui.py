"""Platform super-admin organization selection for Construction access."""
from uuid import UUID, uuid4

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from api.telegram_auth import TelegramAuthenticationError
from handlers.construction.construction_lead_create import lock_for, private
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.platform_subscription_admin_bot_api import read_access_history, read_organizations
from ui import platform_subscription_access_history as history_ui
from ui.texts import t
from utils.telegram_cleanup import edit_or_replace_menu_message

VIEW = "platform_subscription_admin_view"
PREFIX = "SAO:"


def menu_context(callback, panel, language):
    if callback.message is None or not private(callback):
        return None
    return {
        "telegram_user_id": callback.from_user.id,
        "user_id": str(panel.user_id),
        "session_tenant_id": str(panel.tenant_id),
        "language": language,
        "nonce": uuid4().hex,
        "phase": "panel",
    }


def button(text, action, view, index=None):
    callback = f"{PREFIX}{action}:{view['nonce']}"
    if index is not None:
        callback += f":{index}"
    return InlineKeyboardButton(text=text, callback_data=callback)


def organization_button(language, view):
    label = {
        "ru": "🏢 Организации", "uk": "🏢 Організації", "en": "🏢 Organizations",
        "pt": "🏢 Organizações", "pl": "🏢 Organizacje", "de": "🏢 Organisationen",
        "nl": "🏢 Organisaties",
    }.get(language, "🏢 Организации")
    return button(label, "list", view)


async def invalidate_navigation(handler, event, data):
    state = data.get("state")
    if (
        state is not None and event.message is not None and private(event)
        and not (event.data or "").startswith((PREFIX, "SAG:"))
    ):
        if (await state.get_data()).get(VIEW):
            await state.update_data(**{VIEW: None})
    return await handler(event, data)


def organization_name(item):
    return " ".join(item["name"].split()) or item["id"]



async def show_history(callback, state, saved, *, bot, event_update, cursor):
    language = saved["language"]
    menu_id = saved["menu_id"]
    pending = {**saved, "nonce": uuid4().hex, "phase": "history_loading"}
    await state.update_data(**{VIEW: pending})
    next_cursor = None
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
            items, next_cursor = await read_access_history(
                entry, telegram_user_id=callback.from_user.id,
                user_id=UUID(saved["user_id"]), session_tenant_id=UUID(saved["session_tenant_id"]),
                target_tenant_id=UUID(saved["selected_tenant_id"]), cursor=cursor,
            )
        name = " ".join(saved["selected_name"].split()) or saved["selected_tenant_id"]
        text = history_ui.history_text(name, items, language)
    except ConstructionApiClientError as error:
        message = "admin_access_denied" if error.status_code in (401, 403) else (
            "construction_bot_rate_limited" if error.status_code == 429 else "construction_bot_error"
        )
        text = t(message, language)
    except (TelegramAuthenticationError, KeyError, ValueError, TypeError):
        text = t("admin_access_denied", language)

    async def current():
        data = await state.get_data()
        return data.get(VIEW) == pending and data.get("last_menu_message_id") == menu_id

    if not await current():
        return
    rows = []
    if next_cursor:
        rows.append([button(t("construction_bot_next_btn", language), "history_next", pending)])
    rows.append([button(history_ui.tr("back", language), "organization", pending)])
    rows.append([InlineKeyboardButton(
        text=t("super_admin_back_to_menu_btn", language), callback_data="SA_PANEL",
    )])
    sent = await edit_or_replace_menu_message(
        callback=callback, text=text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    if await current():
        await state.update_data(last_menu_message_id=sent.message_id, **{
            VIEW: {**pending, "phase": "history", "menu_id": sent.message_id, "history_cursor": next_cursor},
        })


async def dispatch(callback, state, *, bot, event_update):
    language = callback.from_user.language_code or "ru"
    if callback.message is None or not private(callback):
        await callback.answer(t("construction_bot_private", language), show_alert=True)
        return
    await callback.answer()

    async with lock_for(bot, callback.from_user.id):
        data = await state.get_data()
        saved = data.get(VIEW)
        menu_id = callback.message.message_id
        parts = callback.data.split(":")
        if (
            not isinstance(saved, dict) or len(parts) not in (3, 4)
            or saved.get("telegram_user_id") != callback.from_user.id
            or saved.get("menu_id") != menu_id or data.get("last_menu_message_id") != menu_id
            or saved.get("nonce") != parts[2] or await state.get_state() is not None
        ):
            return

        language = saved["language"]
        action, phase = parts[1], saved.get("phase")
        if action == "history" and len(parts) == 3 and phase == "selected":
            await show_history(callback, state, saved, bot=bot, event_update=event_update, cursor=None)
            return
        if action == "history_next" and len(parts) == 3 and phase == "history" and saved.get("history_cursor"):
            await show_history(
                callback, state, saved, bot=bot, event_update=event_update, cursor=saved["history_cursor"],
            )
            return
        if action in ("entitlements", "entitlement_page", "entitlement_next", "entitlement_pick"):
            from handlers.platform_entitlement_management_ui import show_entitlements

            await show_entitlements(callback, state, saved, parts, bot=bot, event_update=event_update)
            return
        cursor, selected = saved.get("page_cursor"), None
        if action == "list" and len(parts) == 3 and phase in ("panel", "selected"):
            pass
        elif action == "next" and len(parts) == 3 and phase == "list" and saved.get("next_cursor"):
            cursor = saved["next_cursor"]
        elif action == "organization" and len(parts) == 3 and phase in (
            "history", "entitlement_list", "entitlement_card",
        ):
            selected = saved.get("selected_tenant_id")
        elif action == "pick" and len(parts) == 4 and phase == "list":
            index = parts[3]
            known = saved.get("items", [])
            if len(index) != 1 or index not in "0123456789" or int(index) >= len(known):
                return
            selected = known[int(index)]
        else:
            return

        try:
            user_id = UUID(saved["user_id"])
            session_tenant = UUID(saved["session_tenant_id"])
            after_id = UUID(cursor) if cursor is not None else None
        except (KeyError, TypeError, ValueError):
            return

        pending = {
            key: saved[key] for key in (
                "telegram_user_id", "user_id", "session_tenant_id", "language", "menu_id",
            )
        }
        pending.update(nonce=uuid4().hex, phase="loading")
        await state.update_data(**{VIEW: pending})

        rows = []
        next_view = None
        try:
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
                items, next_cursor = await read_organizations(
                    entry, telegram_user_id=callback.from_user.id, user_id=user_id,
                    session_tenant_id=session_tenant, after_id=after_id,
                )
            fresh_pick = next((item for item in items if item["id"] == selected), None)
            if fresh_pick is not None:
                text = "🏗 Construction\n\n" + organization_name(fresh_pick)[:350]
                next_view = {
                    **pending, "phase": "selected", "page_cursor": cursor,
                    "selected_tenant_id": fresh_pick["id"], "selected_name": fresh_pick["name"],
                    "selected_status": fresh_pick["status"],
                }
                from handlers.platform_manual_access_form import bank_transfer_button, open_button

                rows.append([open_button(language, next_view)])
                rows.append([bank_transfer_button(language, next_view)])
                rows.append([button(history_ui.tr("title", language), "history", next_view)])
                from ui.platform_entitlement_management import tr as entitlement_label

                rows.append([button(entitlement_label("title", language), "entitlements", next_view)])
                rows.append([organization_button(language, pending)])
            else:
                text = t("construction_bot_choose_org" if items else "construction_bot_no_org", language)
                next_view = {
                    **pending, "phase": "list", "page_cursor": cursor,
                    "next_cursor": next_cursor, "items": [item["id"] for item in items],
                }
                rows.extend([
                    [button(organization_name(item)[:64], "pick", pending, index)]
                    for index, item in enumerate(items)
                ])
                if next_cursor:
                    rows.append([button(t("construction_bot_next_btn", language), "next", pending)])
        except ConstructionApiClientError as error:
            if error.status_code in (401, 403):
                text = t("admin_access_denied", language)
            elif error.status_code == 429:
                text = t("construction_bot_rate_limited", language)
            else:
                text = t("construction_bot_error", language)
        except TelegramAuthenticationError:
            text = t("admin_access_denied", language)

        async def current():
            latest = await state.get_data()
            return latest.get(VIEW) == pending and latest.get("last_menu_message_id") == menu_id

        if not await current():
            return
        rows.append([InlineKeyboardButton(
            text=t("super_admin_back_to_menu_btn", language), callback_data="SA_PANEL",
        )])
        sent = await edit_or_replace_menu_message(
            callback=callback, text=text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        if await current():
            if next_view is not None:
                next_view["menu_id"] = sent.message_id
            await state.update_data(last_menu_message_id=sent.message_id, **{VIEW: next_view})
