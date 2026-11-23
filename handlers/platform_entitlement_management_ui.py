"""Private read-only management selector for existing Construction entitlements."""
from uuid import UUID, uuid4

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from api.telegram_auth import TelegramAuthenticationError
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.platform_subscription_admin_bot_api import read_organization_entitlements
from ui import platform_entitlement_management as labels
from ui.platform_subscription_access_history import tr as history_label
from ui.texts import t
from utils.telegram_cleanup import edit_or_replace_menu_message


async def show_entitlements(callback, state, saved, parts, *, bot, event_update):
    from handlers.platform_subscription_admin_ui import VIEW, button

    action, phase = parts[1], saved.get("phase")
    after, selected = saved.get("management_after"), None
    if action == "entitlements" and len(parts) == 3 and phase == "selected":
        after = None
    elif action == "entitlement_page" and len(parts) == 3 and phase == "entitlement_card":
        pass
    elif (
        action == "entitlement_next" and len(parts) == 3
        and phase == "entitlement_list" and saved.get("management_cursor")
    ):
        after = saved["management_cursor"]
    elif action == "entitlement_pick" and len(parts) == 4 and phase == "entitlement_list":
        index = parts[3]
        known = saved.get("entitlement_ids", [])
        if len(index) != 1 or index not in "0123456789" or int(index) >= len(known):
            return
        selected = known[int(index)]
    else:
        return

    menu_id, language = saved["menu_id"], saved["language"]
    pending = {**saved, "nonce": uuid4().hex, "phase": "entitlement_loading"}
    for key in ("entitlement", "entitlement_ids", "management_cursor"):
        pending.pop(key, None)
    await state.update_data(**{VIEW: pending})
    next_view = {**pending, "phase": "entitlement_list", "management_after": after}
    rows = []
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
            items, cursor = await read_organization_entitlements(
                entry, telegram_user_id=callback.from_user.id,
                user_id=UUID(saved["user_id"]), session_tenant_id=UUID(saved["session_tenant_id"]),
                target_tenant_id=UUID(saved["selected_tenant_id"]),
                after_id=UUID(after) if after else None,
            )

        organization = " ".join(saved["selected_name"].split()) or saved["selected_tenant_id"]
        picked = next((item for item in items if str(item.id) == selected), None)
        if picked is not None:
            text = labels.card_text(organization, picked, language)
            next_view.update(phase="entitlement_card", entitlement=picked.model_dump(mode="json"))
            from handlers.platform_manual_access_form import lifecycle_buttons

            rows.extend(lifecycle_buttons(next_view, await state.get_data()))
            rows.append([button(labels.tr("title", language), "entitlement_page", pending)])
        else:
            text = "\n".join((labels.tr("title", language), organization[:350]))
            if not items:
                text += "\n\n" + labels.tr("empty", language)
            next_view.update(entitlement_ids=[str(item.id) for item in items], management_cursor=cursor)
            rows.extend([
                [button(labels.caption(item, language)[:64], "entitlement_pick", pending, index)]
                for index, item in enumerate(items)
            ])
            if cursor:
                rows.append([button(t("construction_bot_next_btn", language), "entitlement_next", pending)])
    except ConstructionApiClientError as error:
        message = "admin_access_denied" if error.status_code in (401, 403) else (
            "construction_bot_rate_limited" if error.status_code == 429 else "construction_bot_error"
        )
        text = t(message, language)
    except (TelegramAuthenticationError, KeyError, TypeError, ValueError):
        text = t("admin_access_denied", language)

    async def current():
        data = await state.get_data()
        return data.get(VIEW) == pending and data.get("last_menu_message_id") == menu_id

    if not await current():
        return
    rows.append([button(history_label("back", language), "organization", pending)])
    rows.append([InlineKeyboardButton(
        text=t("super_admin_back_to_menu_btn", language), callback_data="SA_PANEL",
    )])
    sent = await edit_or_replace_menu_message(
        callback=callback, text=text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    if await current():
        await state.update_data(last_menu_message_id=sent.message_id, **{
            VIEW: {**next_view, "menu_id": sent.message_id},
        })
