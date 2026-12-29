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
    QUESTION_SETTINGS, question_setting_request,
    DEFAULT_SOURCES, QUESTION_DETAILS, detail_value, locate, question_detail_request, option_request,
    QUESTION_RULE_FIELDS, TemplateDraftLabelBotApi, question_rule_context, question_rule_request,
)
from services.construction.construction_template_draft_structure_bot_api import TemplateDraftStructureBotApi
from services.construction.construction_starter_template_definitions import FORMULAS
from services.construction.construction_unit_catalog_bot_api import ConstructionUnitCatalogBotApi
from ui.construction_unit_catalog import unit_text
from ui.construction_template_draft_structure import tr

ACTIONS = ("setting_open", "setting_pick", "opt_open", "opt_page", "opt_pick", "opt_add", "detail_open", "detail_field", "rule_open", "rule_field", "rule_reset", "rule_check", "rule_clear", "rule_page", "rule_back")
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


def detail_display(view, value):
    if value is None:
        return tr("empty", view["language"])
    if isinstance(value, dict):
        return tr("rule_" + value["source"], view["language"]) + " · " + value["field"]
    return value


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
        hint = "option_input" if field == "option" else "rule_input"
        if field in QUESTION_DETAILS:
            hint = "help_input" if field == "help_text" else "key_input"
        text += "\n\n" + tr(hint, language)
        if field == "show_if":
            text += "\n" + tr("rule_condition_hint", language)
        if view["rule_buffer"]:
            text += "\n" + tr("rule_received", language).format(count=len(view["rule_buffer"]))
            rows.append([structure.button(view, "rule_preview", "rule_check")])
            rows.append([structure.button(view, "rule_reset", "rule_reset")])
        if view["rule_current"] not in (None, {}):
            key = "detail_clear" if field in QUESTION_DETAILS else "rule_clear"
            if field == "option":
                key = "option_remove"
            rows.append([structure.button(view, key, "rule_clear")])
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


async def setting_choices(service, view, question, field):
    language = view["language"]
    kind = question["question_type"]
    if field == "unit_code":
        result = await ConstructionUnitCatalogBotApi(service).read(**cards.binding(view))
        if result["language"] != language or result["actor_user_id"] != view["actor_user_id"]:
            raise problem(409, "LANGUAGE_CONTEXT_CHANGED")
        choices = [(None, tr("no_unit", language))]
        choices.extend((row["code"], unit_text(row)) for row in result["item"]["units"])
        return choices
    if field == "formula_type":
        choices = [(code, tr("formula_type_" + code, language)) for code in sorted(FORMULAS)]
        if kind == "NUMBER":
            choices.insert(0, (None, tr("no_formula", language)))
        return choices
    policies = ("OPTIONAL", "REQUIRED") if kind == "PHOTO" else ("NONE", "OPTIONAL", "REQUIRED")
    return [(code, tr("photo_policy_" + code, language)) for code in policies]


async def handle(callback, state, saved, view, action, index, *, bot, event_update):
    phase = view["phase"]
    target = view.get("structure", {})
    if target.get("kind") != "question":
        return
    if action in ("rule_open", "detail_open"):
        details = action == "detail_open"
        permission = "can_edit_details" if details else "can_edit_rules"
        if phase != "structure_question" or not view.get(permission):
            return
        pending = editor.recovery_rows(view, await state.get_data())
        if pending:
            await cards.show(callback, state, saved, view, editor.tr("pending", view["language"]),
                             pending + [back(view)])
            return
        menu = "detail_menu" if details else "rule_menu"
        next_view = rule_view(view, view, menu)
        fields = QUESTION_DETAILS if details else QUESTION_RULE_FIELDS
        pick = "detail_field" if details else "rule_field"
        rows = [[structure.button(next_view, "rule_" + field, pick, index)]
                for index, field in enumerate(fields)
                if field not in DEFAULT_SOURCES or view.get("can_edit_rules")]
        title = "details" if details else "advanced_rules"
        await cards.show(callback, state, saved, next_view, tr(title, view["language"]),
                         rows + [back(next_view)])
        return
    if action == "setting_open":
        if phase != "structure_question" or index not in view.get("question_settings", ()):
            return
        pending = editor.recovery_rows(view, await state.get_data())
        if pending:
            await cards.show(callback, state, saved, view, editor.tr("pending", view["language"]),
                             pending + [back(view)])
            return
    if action == "setting_pick":
        if phase != "setting_choices" or not 0 <= index < len(view["setting_choices"]):
            return
    if action.startswith("opt_"):
        if action == "opt_open":
            if phase != "structure_question" or not view.get("can_edit_options"):
                return
            if editor.recovery_rows(view, await state.get_data()):
                return
        elif phase != "option_list":
            return
        if action == "opt_pick" and index not in view["option_indices"]:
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
    if action == "detail_field":
        if phase != "detail_menu" or not 0 <= index < len(QUESTION_DETAILS):
            return
        if QUESTION_DETAILS[index] in DEFAULT_SOURCES and not view.get("can_edit_rules"):
            return
    if action in ("rule_check", "rule_clear") and phase != "rule_input":
        return

    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            if action == "rule_back":
                await structure.render(callback, state, saved, view, TemplateDraftStructureBotApi(service), target)
                return
            result = await read_item(service, view)
            if action == "setting_open":
                item = result["item"]
                question, _ = question_rule_context(item, target["question_id"])
                field = QUESTION_SETTINGS[index]
                if field != "photo_policy" and question["question_type"] not in ("NUMBER", "CALCULATED"):
                    return
                choices = await setting_choices(service, view, question, field)
                current = question[field]
                current_label = dict(choices).get(current)
                if current_label is None:
                    raise problem(409, "SOURCE_CONTEXT_CHANGED")
                next_view = {
                    **rule_view(view, result, "setting_choices"),
                    "setting_field": field, "setting_choices": choices,
                    "setting_current": current_label,
                }
                language = view["language"]
                prompt = "pick_unit" if field == "unit_code" else "pick_" + field
                text = tr(prompt, language) + "\n\n" + escape(current_label)
                rows = []
                for position, (_, label) in enumerate(choices):
                    button = structure.button(next_view, prompt, "setting_pick", position)
                    button.text = label
                    rows.append([button])
                await cards.show(callback, state, saved, next_view, text, rows + [back(next_view)])
                return
        identity = target["question_id"]
        if action == "setting_pick":
            field = view["setting_field"]
            value, label = view["setting_choices"][index]
            request = question_setting_request(result["item"], identity, field, value)
            next_view = {
                **rule_view(view, result, "header_review"), "header_request": request,
            }
            language = view["language"]
            title = tr("unit" if field == "unit_code" else field, language)
            text = title + "\n\n" + escape(view["setting_current"]) + " → " + escape(label)
            await cards.show(callback, state, saved, next_view, text, [
                [editor.button(next_view, "save", "hdr_save")], back(next_view),
            ])
            return
        if action.startswith("opt_"):
            item = result["item"]
            question, _ = question_rule_context(item, identity)
            if question["question_type"] not in ("SINGLE_CHOICE", "MULTI_CHOICE"):
                return
            options = question["options"]
            labels = item["definition"]["labels"][item["source_language"]]
            language = view["language"]
            if action in ("opt_open", "opt_page"):
                page = 0 if action == "opt_open" else index
                start = page * 6
                if not 0 <= start < len(options):
                    return
                next_view = rule_view(view, result, "option_list")
                indices = list(range(start, min(start + 6, len(options))))
                next_view["option_indices"] = indices
                rows = []
                for i in indices:
                    button = structure.button(next_view, "rule_option", "opt_pick", i)
                    button.text = f"{i + 1}. " + labels[options[i]["label_key"]][:80]
                    rows.append([button])
                if page:
                    rows.append([structure.button(next_view, "previous", "opt_page", page - 1)])
                if start + 6 < len(options):
                    rows.append([structure.button(next_view, "next", "opt_page", page + 1)])
                if len(options) < 128:
                    rows.append([structure.button(next_view, "option_add", "opt_add")])
                text = escape(labels[question["label_key"]]) + "\n\n" + tr("rule_option", language)
                await cards.show(callback, state, saved, next_view, text, rows + [back(next_view)])
                return
            if action == "opt_add" and len(options) >= 128:
                return
            position = len(options) if action == "opt_add" else index
            current = None if action == "opt_add" else labels[options[position]["label_key"]]
            next_view = {
                **rule_view(view, result, "rule_input"), "rule_field": "option",
                "option_index": position, "rule_current": current, "rule_buffer": "",
                "rule_display": item["source_language"] + "\n" + detail_display(view, current),
            }
            await render_page(callback, state, saved, next_view, 0)
            return
        if action == "detail_field":
            field = QUESTION_DETAILS[index]
            item = result["item"]
            question = locate(item, "QUESTION", identity)
            if field in DEFAULT_SOURCES:
                question_rule_context(item, identity)
                source = question["default_source"]
                current = None if source == "NONE" else {
                    "source": source, **question["default_value"],
                }
            else:
                current = detail_value(item, question, field)
            display = detail_display(view, current)
            if field == "help_text":
                display = item["source_language"] + "\n" + display
            next_view = {
                **rule_view(view, result, "rule_input"), "rule_field": field,
                "rule_current": current, "rule_display": display, "rule_buffer": "",
            }
            await render_page(callback, state, saved, next_view, 0)
            return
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
        if field == "option":
            value = None if action == "rule_clear" else view["rule_buffer"].strip()
            request = option_request(result["item"], identity, view["option_index"], value)
        elif field in QUESTION_DETAILS:
            value = None if action == "rule_clear" else view["rule_buffer"].strip()
            request = question_detail_request(result["item"], identity, field, value)
            if field in DEFAULT_SOURCES and value is not None:
                value = {"source": field, "field": value}
        else:
            if action == "rule_clear":
                value = None if field == "show_if" else {}
            else:
                value = parse_rule(view["rule_buffer"])
            request = question_rule_request(result["item"], identity, field, value)
        if field in QUESTION_DETAILS or field == "option":
            before = detail_display(view, view["rule_current"])
            after = detail_display(view, value)
        else:
            before, after = formatted(view["rule_current"]), formatted(value)
        next_view = {
            **rule_view(view, result, "header_review"), "header_request": request,
            "rule_display": before + "\n\n→\n\n" + after,
        }
        await render_page(callback, state, saved, next_view, 0)
    except Exception as error:
        status = getattr(error, "status_code", None)
        if phase == "rule_input" and (
            status == 422 or isinstance(error, (ValueError, TypeError, RecursionError, ArithmeticError))
        ):
            notice = "detail_invalid" if view["rule_field"] in QUESTION_DETAILS else "rule_invalid"
            if view["rule_field"] == "option":
                notice = "option_invalid"
            await render_page(callback, state, saved, view, 0, notice=notice)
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
        if view["rule_field"] in QUESTION_DETAILS or view["rule_field"] == "option":
            value = message.text.strip()
            if not value or len(value) > 128:
                await message.answer(tr("detail_invalid", view["language"]))
                return
            next_view = {**rule_view(view, view, "rule_input"), "rule_buffer": value}
            await render_page(message, state, saved, next_view, 0)
            return
        parts = (view["rule_buffer"], message.text) if view["rule_buffer"] else (message.text,)
        text = "\n".join(parts)
        if len(text.encode("utf-8")) > MAX_BYTES:
            await message.answer(tr("rule_too_large", view["language"]))
            return
        next_view = {**rule_view(view, view, "rule_input"), "rule_buffer": text}
        await render_page(message, state, saved, next_view, 0)

# CON_038_TELEGRAM_ADVANCED_RULES_V1
