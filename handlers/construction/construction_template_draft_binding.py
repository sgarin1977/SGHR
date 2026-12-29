"""Bind a question to an explicit work type in an organization draft."""
from copy import deepcopy
from html import escape
from uuid import UUID

from aiogram.types import InlineKeyboardButton

from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_draft_header as editor
from handlers.construction import construction_template_draft_structure as structure
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_language_bot_api import problem
from services.construction.construction_template_draft_label_bot_api import (
    TemplateDraftLabelBotApi, question_rule_context, work_type_binding_request,
)
from services.construction.construction_template_draft_structure_bot_api import TemplateDraftStructureBotApi
from services.construction.construction_work_catalog_bot_api import WorkCatalogBotApi
from ui.construction_template_draft_structure import binding_text, tr

ACTIONS = ("wb_open", "wb_master", "wb_org", "wb_next", "wb_pick", "wb_current",
           "wb_pin", "wb_clear", "wb_back")


def fresh(view, result, phase):
    return {**cards.fresh(view, result, phase), "draft": deepcopy(view["draft"]),
            "structure": deepcopy(view["structure"])}


def choices_for(result, source):
    if source == "MASTER":
        return [
            {"source": source, "id": row["work_type_id"], "version_id": row["version_id"],
             "version": row["version"], "label": row["settings"]["label_override"]
             or row.get("localized_name") or row["name"]}
            for row in result["items"] if row["settings"]["enabled"]
        ]
    return [
        {"source": source, "id": row["work_type"]["id"], "version_id": row["latest_version"]["version_id"],
         "version": row["latest_version"]["version"], "label": row.get("localized_name") or row["latest_version"]["name"]}
        for row in result["items"]
    ]


async def pick_list(callback, state, saved, view, api, source, cursor):
    if source == "MASTER":
        result = await api.list_master_types(cursor=cursor, **cards.binding(view))
    else:
        result = await api.list_org_types(cursor=cursor, published_only=True, **cards.binding(view))
    next_view = fresh(view, result, "work_binding_list")
    choices = choices_for(result, source)
    next_view.update(binding_source=source, binding_choices=choices, binding_cursor=result["next_cursor"])
    language = next_view["language"]
    rows = [[InlineKeyboardButton(
        text=choice["label"][:76] + f" · v{choice['version']}",
        callback_data=cards.cb(next_view, "wb_pick", index),
    )] for index, choice in enumerate(choices)]
    if result["next_cursor"] is not None:
        rows.append([structure.button(next_view, "next", "wb_next")])
    rows.append([structure.button(next_view, "binding_sources", "wb_open")])
    text = tr("pick_binding_work" if choices else "binding_no_work", language)
    await cards.show(callback, state, saved, next_view, text, rows)


async def draft_item(service, view):
    draft = view["draft"]
    result = await TemplateDraftLabelBotApi(service).read_draft(
        template_id=UUID(draft["template_id"]), version_id=UUID(draft["version_id"]),
        include_content=True, **cards.binding(view),
    )
    item = result["item"]
    if (
        item["version_row_version"] != draft["version_row_version"]
        or item["definition_hash"] != draft["definition_hash"]
    ):
        raise problem(409, "ROW_VERSION_CONFLICT")
    return result


async def handle(callback, state, saved, view, action, index, *, bot, event_update):
    phase = view["phase"]
    target = view.get("structure", {})
    if target.get("kind") != "question":
        return
    if action == "wb_open":
        if phase not in ("structure_question", "work_binding_list", "work_binding_policy"):
            return
        pending = editor.recovery_rows(view, await state.get_data())
        if pending:
            await cards.show(callback, state, saved, view, editor.tr("pending", view["language"]),
                             pending + [[structure.button(view, "to_question", "wb_back")]])
            return
    elif action in ("wb_master", "wb_org", "wb_clear") and phase != "work_binding_sources":
        return
    elif action in ("wb_pick", "wb_next") and phase != "work_binding_list":
        return
    elif action in ("wb_current", "wb_pin") and phase != "work_binding_policy":
        return

    if action == "wb_pick":
        choices = view["binding_choices"]
        if not 0 <= index < len(choices):
            return
        choice = choices[index]
        next_view = {**fresh(view, view, "work_binding_policy"), "binding_choice": choice}
        language = next_view["language"]
        text = escape(choice["label"]) + f" · v{choice['version']}\n\n" + tr("binding_policy", language)
        await cards.show(callback, state, saved, next_view, text, [
            [structure.button(next_view, "binding_current", "wb_current")],
            [structure.button(next_view, "binding_pin", "wb_pin")],
            [structure.button(next_view, "binding_sources", "wb_open")],
        ])
        return

    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            if action == "wb_back":
                await structure.render(callback, state, saved, view, TemplateDraftStructureBotApi(service), target)
                return
            if action in ("wb_master", "wb_org", "wb_next"):
                if action == "wb_next" and view["binding_cursor"] is None:
                    return
                source = {"wb_master": "MASTER", "wb_org": "ORGANIZATION"}.get(action)
                if action == "wb_next":
                    source = view["binding_source"]
                cursor = view["binding_cursor"] if action == "wb_next" else None
                await pick_list(callback, state, saved, view, WorkCatalogBotApi(service), source, cursor)
                return
            result = await draft_item(service, view)

        item = result["item"]
        identity = target["question_id"]
        question, _ = question_rule_context(item, identity)
        next_view = fresh(view, result, "work_binding_sources")
        language = next_view["language"]
        if action == "wb_open":
            text = tr("bind_work_type", language) + binding_text(question, language)
            rows = [
                [structure.button(next_view, "binding_MASTER", "wb_master")],
                [structure.button(next_view, "binding_ORGANIZATION", "wb_org")],
            ]
            if question["work_type_source"] is not None:
                rows.append([structure.button(next_view, "binding_clear", "wb_clear")])
        else:
            choice = view.get("binding_choice") if action != "wb_clear" else None
            policy = {
                "wb_current": "CURRENT_PUBLISHED", "wb_pin": "PINNED", "wb_clear": None,
            }[action]
            request = work_type_binding_request(item, identity, choice=choice, policy=policy)
            label = item["definition"]["labels"][item["source_language"]][question["label_key"]]
            next_view.update(phase="header_review", header_request=request)
            text = escape(label) + "\n\n"
            if choice is None:
                text += tr("binding_clear", language)
            else:
                text += escape(choice["label"])
                if policy == "PINNED":
                    text += f" · v{choice['version']}"
                text += binding_text(request["body"]["fields"], language)
            rows = [[editor.button(next_view, "save", "hdr_save")]]
        await cards.show(callback, state, saved, next_view, text,
                         rows + [[structure.button(next_view, "to_question", "wb_back")]])
    except Exception as error:
        status = getattr(error, "status_code", None)
        cards.logger.warning(
            "construction_bot_question_binding_failed error_type=%s status=%s code=%s",
            type(error).__name__, status, getattr(error, "code", None),
        )
        blocked = {**cards.fresh(view, view, "structure_blocked"), "draft": deepcopy(view["draft"])}
        key = "conflict" if status == 409 else "unavailable"
        await cards.show(callback, state, saved, blocked, tr(key, view["language"]), [
            [structure.button(blocked, "refresh_structure", "str_refresh")], *cards.back_rows(blocked),
        ])

# CON_039_TELEGRAM_QUESTION_BINDING_V1
