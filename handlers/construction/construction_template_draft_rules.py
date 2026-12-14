"""Edit the shared question rules of one exact organization draft."""
from copy import deepcopy
from html import escape
import json
from uuid import UUID

from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_draft_header as editor
from handlers.construction import construction_template_draft_structure as structure
from handlers.construction.construction_lead_create import lock_for, private
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_language_bot_api import problem
from services.construction.construction_starter_template_definitions import MAX_BYTES, _unique_pairs, _walk
from services.construction.construction_template_draft_label_bot_api import (
    QUESTION_RULE_FIELDS, TemplateDraftLabelBotApi, question_rule_context, question_rule_request,
)
from services.construction.construction_template_draft_structure_bot_api import TemplateDraftStructureBotApi
from ui.construction_template_draft_structure import tr

ACTIONS = ("rule_open", "rule_field", "rule_reset", "rule_check", "rule_clear", "rule_page", "rule_back")
PAGE_CHARS = 1500


def reject_number(_):
    raise ValueError("Use exact strings for decimal JSON values.")


def parse_rule(text):
    value = json.loads(text, object_pairs_hook=_unique_pairs, parse_float=reject_number,
                       parse_constant=reject_number)
    _walk(value)
    return value


def formatted(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def rule_view(view, result, phase):
    return {
        **view, **cards.fresh(view, result, phase), "structure": deepcopy(view["structure"]),
    }


def back(view):
    return [structure.button(view, "to_question", "rule_back")]


async def render_page(event, state, saved, view, page, *, notice=None):
    language = view["language"]
    field = view["rule_field"]
    review = view["phase"] == "header_review"
    content = view["rule_display"]
    pages = max(1, (len(content) + PAGE_CHARS - 1) // PAGE_CHARS)
    if not 0 <= page < pages:
        return
    start = PAGE_CHARS * page
    page_text = escape(content[start:start + PAGE_CHARS])
    text = tr("rule_" + field, language) + f" ({page + 1}/{pages})\n\n<pre>{page_text}</pre>"
    rows = []
    paging = []
    if page:
        paging.append(structure.button(view, "previous", "rule_page", page - 1))
    if page + 1 < pages:
        paging.append(structure.button(view, "next", "rule_page", page + 1))
    if paging:
        rows.append(paging)
    if review:
        rows.append([editor.button(view, "save", "hdr_save")])
    else:
        text += "\n\n" + tr("rule_input", language)
        if field == "show_if":
            text += "\n" + tr("rule_condition_hint", language)
        if view["rule_buffer"]:
            text += "\n" + tr("rule_received", language).format(count=len(view["rule_buffer"]))
            rows.append([structure.button(view, "rule_preview", "rule_check")])
            rows.append([structure.button(view, "rule_reset", "rule_reset")])
        if view["rule_current"] not in (None, {}):
            rows.append([structure.button(view, "rule_clear", "rule_clear")])
    if notice:
        text += "\n\n" + tr(notice, language)
    await editor.show(event, state, saved, view, text, rows + [back(view)])


async def read_item(service, view):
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
    if action == "rule_open":
        if phase != "structure_question" or not view.get("can_edit_rules"):
            return
        pending = editor.recovery_rows(view, await state.get_data())
        if pending:
            await cards.show(callback, state, saved, view, editor.tr("pending", view["language"]),
                             pending + [back(view)])
            return
        next_view = rule_view(view, view, "rule_menu")
        rows = [[structure.button(next_view, "rule_" + field, "rule_field", index)]
                for index, field in enumerate(QUESTION_RULE_FIELDS)]
        await cards.show(callback, state, saved, next_view, tr("advanced_rules", view["language"]),
                         rows + [back(next_view)])
        return
    if action == "rule_page":
        if phase in ("rule_input", "header_review") and "rule_display" in view:
            await render_page(callback, state, saved, rule_view(view, view, phase), index)
        return
    if action == "rule_reset":
        if phase == "rule_input":
            next_view = {**rule_view(view, view, phase), "rule_buffer": ""}
            await render_page(callback, state, saved, next_view, 0)
        return
    if action == "rule_field" and (phase != "rule_menu" or not 0 <= index < len(QUESTION_RULE_FIELDS)):
        return
    if action in ("rule_check", "rule_clear") and phase != "rule_input":
        return

    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            if action == "rule_back":
                await structure.render(callback, state, saved, view, TemplateDraftStructureBotApi(service), target)
                return
            result = await read_item(service, view)
        identity = target["question_id"]
        if action == "rule_field":
            item, preceding = question_rule_context(result["item"], identity)
            field = QUESTION_RULE_FIELDS[index]
            current = item[field]
            display = formatted(current)
            if field == "show_if" and preceding:
                display += "\n\n" + tr("rule_reference_codes", view["language"]) + "\n"
                display += "\n".join(f"{code} · {label}" for code, label in preceding)
            next_view = {
                **rule_view(view, result, "rule_input"), "rule_field": field,
                "rule_current": current, "rule_display": display, "rule_buffer": "",
            }
            await render_page(callback, state, saved, next_view, 0)
            return
        field = view["rule_field"]
        if action == "rule_clear":
            value = None if field == "show_if" else {}
        else:
            value = parse_rule(view["rule_buffer"])
        request = question_rule_request(result["item"], identity, field, value)
        next_view = {
            **rule_view(view, result, "header_review"), "header_request": request,
            "rule_display": formatted(view["rule_current"]) + "\n\n→\n\n" + formatted(value),
        }
        await render_page(callback, state, saved, next_view, 0)
    except Exception as error:
        status = getattr(error, "status_code", None)
        if phase == "rule_input" and (
            status == 422 or isinstance(error, (ValueError, TypeError, RecursionError, ArithmeticError))
        ):
            await render_page(callback, state, saved, view, 0, notice="rule_invalid")
            return
        cards.logger.warning(
            "construction_bot_question_rules_failed error_type=%s status=%s code=%s",
            type(error).__name__, status, getattr(error, "code", None),
        )
        blocked = {**cards.fresh(view, view, "structure_blocked"), "draft": deepcopy(view["draft"])}
        key = "conflict" if status == 409 else "unavailable"
        await cards.show(callback, state, saved, blocked, tr(key, view["language"]), [
            [structure.button(blocked, "refresh_structure", "str_refresh")], *cards.back_rows(blocked),
        ])


async def rule_input(message, state):
    if (
        not private(message) or not isinstance(getattr(message, "text", None), str)
        or message.text.startswith("/") or await state.get_state() is not None
    ):
        return False
    data = await state.get_data()
    view = data.get(cards.VIEW)
    return (
        cards.shell.bound(data, view, message.from_user.id, data.get("last_menu_message_id"))
        and view.get("phase") == "rule_input"
    )


async def rule_message(message, state, bot=None):
    async with lock_for(bot, message.from_user.id):
        if not await rule_input(message, state):
            return
        data = await state.get_data()
        view, saved = data[cards.VIEW], cards.snapshot(data)
        parts = (view["rule_buffer"], message.text) if view["rule_buffer"] else (message.text,)
        text = "\n".join(parts)
        if len(text.encode("utf-8")) > MAX_BYTES:
            await message.answer(tr("rule_too_large", view["language"]))
            return
        next_view = {**rule_view(view, view, "rule_input"), "rule_buffer": text}
        await render_page(message, state, saved, next_view, 0)

# CON_038_TELEGRAM_ADVANCED_RULES_V1
