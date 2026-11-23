"""Read-only Construction subscription and plan catalog for the current organization."""
from uuid import UUID, uuid4

from aiogram import F, Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from api.telegram_auth import TelegramAuthenticationError
from handlers.construction.construction_lead_create import lock_for, private
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_subscription_bot_api import read_access, read_plans
from ui.construction_subscription import overview_text, plans_text, tr
from ui.texts import t
from utils.telegram_cleanup import edit_or_replace_menu_message

router = Router(name="construction_subscription")
CONTEXT = "construction_suite_context"
VIEW = "construction_subscription_view"


async def navigation_middleware(handler, event, data):
    state = data.get("state")
    if (
        state is not None and event.message is not None and private(event)
        and not (event.data or "").startswith("SUB:")
    ):
        if (await state.get_data()).get(VIEW):
            await state.update_data(**{VIEW: None})
    return await handler(event, data)


def button(text, callback):
    return InlineKeyboardButton(text=text, callback_data=callback)


@router.callback_query(F.data.startswith("SUB:"))
async def open_access(callback, state, bot=None, event_update=None):
    language = callback.from_user.language_code or "ru"
    if callback.message is None or not private(callback):
        await callback.answer(t("construction_bot_private", language), show_alert=True)
        return
    await callback.answer()

    async with lock_for(bot, callback.from_user.id):
        data = await state.get_data()
        context = data.get(CONTEXT)
        menu_id = callback.message.message_id
        if (
            not isinstance(context, dict)
            or context.get("telegram_user_id") != callback.from_user.id
            or data.get("last_menu_message_id") != menu_id
            or await state.get_state() is not None
        ):
            return
        try:
            tenant_id = UUID(context["tenant_id"])
        except (KeyError, TypeError, ValueError):
            return
        context = dict(context)
        view = {
            "nonce": uuid4().hex, "tenant_id": str(tenant_id), "menu_id": menu_id,
            "telegram_user_id": callback.from_user.id,
        }
        cursor = None
        if callback.data == "SUB:open":
            action = "open"
        else:
            parts = callback.data.split(":")
            previous = data.get(VIEW)
            if (
                len(parts) != 3 or parts[1] not in ("manage", "plans", "next")
                or not isinstance(previous, dict) or previous.get("nonce") != parts[2]
                or any(previous.get(key) != view[key] for key in (
                    "tenant_id", "menu_id", "telegram_user_id",
                ))
            ):
                return
            action = parts[1]
            if action == "manage" and previous.get("phase") != "active":
                return
            if action == "plans" and previous.get("phase") not in ("access", "manage"):
                return
            if action == "next":
                cursor = previous.get("next_cursor")
                if previous.get("phase") != "catalog" or not cursor:
                    return
        await state.update_data(**{VIEW: view})

        rows = []
        page_cursor = None
        phase = None
        try:
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
                if action in ("open", "manage"):
                    overview, plan, language = await read_access(
                        entry, telegram_user_id=callback.from_user.id, tenant_id=tenant_id,
                    )
                    active = overview.effective_usage.state in ("ACTIVE", "GRACE_PERIOD")
                    managing = action == "manage" and active
                    heading = "manage" if managing else "title"
                    text = overview_text(overview, plan, language, heading=heading)
                    if overview.module.module_enabled:
                        if action == "open" and active:
                            phase = "active"
                            rows.append([button(
                                tr("manage", language), "SUB:manage:" + view["nonce"],
                            )])
                        else:
                            phase = "access"
                            if managing:
                                phase = "manage"
                                text += "\n\n" + tr("renewal", language)
                            rows.append([button(
                                tr("view_plans", language), "SUB:plans:" + view["nonce"],
                            )])
                else:
                    plans, page_cursor, language = await read_plans(
                        entry, telegram_user_id=callback.from_user.id, tenant_id=tenant_id, cursor=cursor,
                    )
                    text = plans_text(plans, language)
                    phase = "catalog"
                    if page_cursor:
                        rows.append([button(
                            t("construction_bot_next_btn", language), "SUB:next:" + view["nonce"],
                        )])
        except ConstructionApiClientError as error:
            if error.code == "MODULE_DISABLED":
                text = tr("MODULE_DISABLED", language)
            elif error.status_code in (401, 403):
                text = tr("denied", language)
            elif error.status_code == 429:
                text = t("construction_bot_rate_limited", language)
            else:
                text = t("construction_bot_error", language)
        except TelegramAuthenticationError:
            text = tr("denied", language)

        async def still_current():
            latest = await state.get_data()
            return (
                latest.get(VIEW) == view and latest.get(CONTEXT) == context
                and latest.get("last_menu_message_id") == menu_id
            )

        if not await still_current():
            return
        if action != "open":
            rows.append([button(tr("title", language), "SUB:open")])
        rows.append([button(t("construction_bot_home_btn", language), "CS_HOME")])
        sent = await edit_or_replace_menu_message(
            callback=callback, text=text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        if await still_current():
            await state.update_data(**{
                VIEW: {**view, "phase": phase, "menu_id": sent.message_id, "next_cursor": page_cursor},
                "last_menu_message_id": sent.message_id,
            })
