"""Edit organization preferences for published master work types."""
import re
from html import escape
from uuid import UUID, uuid4

from handlers.construction import construction_work_catalog as catalog
from services.construction.construction_api_client import ConstructionApiClientError
from ui.construction_work_catalog import tr


def button(view, key, action):
    return catalog.shell.button(tr(key, view["language"]), catalog.cb(view, action))


def preference_lines(settings, language):
    preferred = settings["preferred"]
    preference_key = "master_default" if preferred is None else "master_yes" if preferred else "master_no"
    order = settings["display_order"]
    return [
        tr("master_enabled" if settings["enabled"] else "master_disabled", language),
        f"{tr('master_order', language)} · "
        + (str(order) if order is not None else tr("master_default", language)),
        f"{tr('master_preferred', language)} · {tr(preference_key, language)}",
        f"{tr('master_alias', language)} "
        + (escape(settings["label_override"][:240]) if settings["label_override"] else tr("master_default", language)),
    ]


async def screen(event, state, saved, view, phase, *, notice=None):
    view = {**view, "phase": phase, "nonce": uuid4().hex}
    language = view["language"]
    item = view["master_selected"]
    current = item["settings"]
    lines = [tr("master_settings_title", language), escape((item.get("localized_name") or item["name"])[:240]), ""]
    rows = []
    if phase == "master_settings_error":
        lines.append(tr(notice, language))
        rows.append([button(view, "refresh", "master_settings_refresh")])
    elif phase == "master_settings":
        lines += preference_lines(current, language)
        rows = [
            [button(view, "master_disable" if current["enabled"] else "master_enable", "master_setting_toggle")],
            [button(view, "master_order", "master_setting_order")],
            [button(view, "master_preferred", "master_setting_preferred")],
            [button(view, "master_alias", "master_setting_alias")],
            [button(view, "cancel", "master_settings_close")],
        ]
        if notice:
            lines.extend(("", tr(notice, language)))
    else:
        if phase == "master_setting_input":
            field = view["master_setting_field"]
            lines.append(tr("master_order_prompt" if field == "display_order" else "master_alias_prompt", language))
            rows.append([button(view, "master_default", "master_setting_clear")])
        elif phase == "master_setting_choice":
            lines.append(tr("master_preferred", language))
            rows = [
                [button(view, "master_yes", "master_setting_yes"), button(view, "master_no", "master_setting_no")],
                [button(view, "master_default", "master_setting_clear")],
            ]
        elif phase == "master_setting_review":
            lines.append(tr("master_review", language))
            lines += preference_lines(current | view["master_setting_fields"], language)
            rows.append([button(view, "save", "master_setting_save")])
        rows.append([button(view, "cancel", "master_settings")])
    await catalog.show(event, state, saved, view, "\n".join(lines), rows + catalog.navigation_rows(view))


async def review(event, state, saved, view, field, value):
    if view["master_selected"]["settings"][field] == value:
        await screen(event, state, saved, view, "master_settings", notice="master_same")
        return
    await screen(event, state, saved, {**view, "master_setting_fields": {field: value}}, "master_setting_review")


async def read_input(message, state, saved, view):
    field, value = view["master_setting_field"], message.text.strip()
    if field == "display_order":
        if not re.fullmatch(r"[+-]?[0-9]{1,10}", value) or not -(2**31) <= int(value) <= 2**31 - 1:
            await message.answer(tr("master_order_prompt", view["language"]))
            return
        value = int(value)
    elif not value.isprintable() or not value:
        await message.answer(tr("master_alias_prompt", view["language"]))
        return
    await review(message, state, saved, view, field, value)


async def handle(event, state, saved, view, api, action):
    if view.get("master_can_edit") is not True:
        return
    phase = view["phase"]
    item = view["master_selected"]
    if action == "master_settings" and phase in (
        "master_card", "master_setting_input", "master_setting_choice", "master_setting_review",
    ):
        await screen(event, state, saved, view, "master_settings")
    elif action == "master_settings_close" and phase == "master_settings":
        await catalog.master_card(event, state, saved, view, api, item, offset=view["master_offset"])
    elif action == "master_settings_refresh" and phase == "master_settings_error":
        await catalog.master_list(event, state, saved, view, api, cursor=view["master_cursor"])
    elif phase == "master_settings":
        if action == "master_setting_toggle":
            await review(event, state, saved, view, "enabled", not item["settings"]["enabled"])
        elif action in ("master_setting_order", "master_setting_alias"):
            field = "display_order" if action == "master_setting_order" else "label_override"
            await screen(event, state, saved, {**view, "master_setting_field": field}, "master_setting_input")
        elif action == "master_setting_preferred":
            await screen(event, state, saved, {**view, "master_setting_field": "preferred"}, "master_setting_choice")
    elif phase in ("master_setting_input", "master_setting_choice") and action == "master_setting_clear":
        await review(event, state, saved, view, view["master_setting_field"], None)
    elif phase == "master_setting_choice" and action in ("master_setting_yes", "master_setting_no"):
        await review(event, state, saved, view, "preferred", action == "master_setting_yes")
    elif phase == "master_setting_review" and action == "master_setting_save":
        try:
            result = await api.update_master_settings(
                work_type_id=UUID(item["work_type_id"]), current=item["settings"],
                fields=view["master_setting_fields"], **catalog.binding(view),
            )
        except ConstructionApiClientError as error:
            notice = "master_conflict" if error.code == "ROW_VERSION_CONFLICT" else "master_refresh_write"
            if error.status_code in (401, 403):
                notice = "denied"
            await screen(event, state, saved, view, "master_settings_error", notice=notice)
            return
        updated = {**item, "settings": result["settings"]}
        await screen(event, state, saved, {**view, "master_selected": updated, "language": result["language"]},
                     "master_settings", notice="master_saved")

# CON_039F_TELEGRAM_MASTER_PREFERENCES_V1
