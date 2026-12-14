"""Configure a draft question using an earlier answer and the existing item PATCH."""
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
    TemplateDraftLabelBotApi, condition_context, condition_request,
)
from services.construction.construction_template_draft_structure_bot_api import TemplateDraftStructureBotApi
from ui.construction_template_draft_structure import tr

ACTIONS = ("cond_open", "cond_src", "cond_sp", "cond_value", "cond_vp", "cond_clear", "cond_back")
SOURCE_ACTIONS = ("cond_open", "cond_src", "cond_sp", "cond_clear")
PAGE_SIZE = 6


def back(view):
    return [structure.button(view, "to_question", "cond_back")]


def answer_text(value, label, language):
    return tr("yes" if value else "no", language) if type(value) is bool else label


def picker_rows(view, values, page, select, paging):
    if type(page) is not int or not 0 <= page < max(1, (len(values) + PAGE_SIZE - 1) // PAGE_SIZE):
        raise ValueError("Invalid condition page.")
    start = PAGE_SIZE * page
    visible = values[start:start + PAGE_SIZE]
    view["condition_choices"] = [value for value, label in visible]
    rows = [[InlineKeyboardButton(text=label[:88], callback_data=cards.cb(view, select, i))]
            for i, (value, label) in enumerate(visible)]
    if page:
        rows.append([structure.button(view, "previous", paging, page - 1)])
    if start + PAGE_SIZE < len(values):
        rows.append([structure.button(view, "next", paging, page + 1)])
    return rows


async def handle(callback, state, saved, view, action, index, *, bot, event_update):
    phase = view.get("phase")
    target = view.get("structure", {})
    if target.get("kind") != "question":
        return
    if action == "cond_open":
        if phase != "structure_question":
            return
        pending = editor.recovery_rows(view, await state.get_data())
        if pending:
            await cards.show(callback, state, saved, view, editor.tr("pending", view["language"]),
                             pending + [back(view)])
            return
    elif action in SOURCE_ACTIONS and phase != "condition_sources":
        return
    elif action in ("cond_value", "cond_vp") and phase != "condition_answers":
        return
    elif action == "cond_back" and phase not in (
        "structure_question", "condition_sources", "condition_answers", "header_review",
    ):
        return

    choices = view.get("condition_choices", ())
    if action in ("cond_src", "cond_value") and (type(index) is not int or not 0 <= index < len(choices)):
        return
    draft = view["draft"]
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            if action == "cond_back":
                await structure.render(
                    callback, state, saved, view, TemplateDraftStructureBotApi(service), target,
                )
                return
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
        question_id = target["question_id"]
        question, label, sources = condition_context(item, question_id)
        next_view = {
            **cards.fresh(view, result, "condition_sources"),
            "draft": structure.selector(item), "structure": deepcopy(target),
        }
        language = next_view["language"]
        if action in ("cond_open", "cond_sp"):
            values = [(identity, row["label"] + " · " + row["section"]) for identity, row in sources.items()]
            rows = picker_rows(next_view, values, 0 if action == "cond_open" else index, "cond_src", "cond_sp")
            text = escape(label) + "\n\n" + tr("condition", language) + " · " + tr(
                "yes" if question["show_if"] is not None else "no", language,
            )
            text += "\n\n" + tr("condition_pick_source" if values else "condition_no_sources", language)
            if question["show_if"] is not None:
                rows.append([structure.button(next_view, "condition_clear", "cond_clear")])
        elif action in ("cond_src", "cond_vp"):
            identity = choices[index] if action == "cond_src" else view["condition_source"]
            source = sources[identity]
            next_view.update(phase="condition_answers", condition_source=identity)
            values = [(value, answer_text(value, title, language)) for value, title in source["answers"]]
            rows = picker_rows(next_view, values, 0 if action == "cond_src" else index, "cond_value", "cond_vp")
            text = escape(source["label"]) + "\n\n" + tr("condition_pick_answer", language)
        else:
            selection = {} if action == "cond_clear" else {
                "source_id": view["condition_source"], "value": choices[index],
            }
            change = condition_request(item, question_id, **selection)
            next_view.update(phase="header_review", header_request=change["request"])
            text = escape(change["label"]) + "\n\n"
            if change["source"] is None:
                text += tr("condition_clear_review", language)
            else:
                answer = answer_text(change["answer"], change["answer_label"], language)
                text += tr("condition_when", language) + "\n"
                text += escape(change["source"]["section"]) + " / " + escape(change["source"]["label"])
                text += " · " + escape(answer)
            rows = [[editor.button(next_view, "save", "hdr_save")]]
        await cards.show(callback, state, saved, next_view, text, rows + [back(next_view)])
    except Exception as error:
        status = getattr(error, "status_code", None)
        cards.logger.warning(
            "construction_bot_question_condition_failed error_type=%s status=%s code=%s",
            type(error).__name__, status, getattr(error, "code", None),
        )
        blocked = {
            **cards.fresh(view, view, "structure_blocked"), "draft": deepcopy(draft),
        }
        key = "conflict" if status == 409 else "invalid_change" if status == 422 else "unavailable"
        await cards.show(callback, state, saved, blocked, tr(key, view["language"]), [
            [structure.button(blocked, "refresh_structure", "str_refresh")], *cards.back_rows(blocked),
        ])

# CON_038_TELEGRAM_DISPLAY_CONDITION_V1
