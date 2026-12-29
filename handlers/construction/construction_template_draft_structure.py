"""UUID-pinned section/question navigation; no question execution or writes."""
from copy import deepcopy
from html import escape
from uuid import UUID, uuid4

from aiogram.types import InlineKeyboardButton

from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_drafts as drafts
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_template_draft_structure_bot_api import TemplateDraftStructureBotApi
from services.construction.construction_template_draft_label_bot_api import (
    NUMERIC_BOUND_FIELDS, TemplateDraftLabelBotApi,
)
from services.construction.construction_language_bot_api import problem
from ui.construction_template_draft_structure import binding_text, question_detail_text, tr
from ui.construction_unit_catalog import unit_text

PAGE_SIZE = 6
PHASES = ("structure_sections", "structure_questions", "structure_question")


def button(view, key, action, index=None):
    return InlineKeyboardButton(
        text=tr(key, view["language"]), callback_data=cards.cb(view, action, index),
    )


def navigation_rows(view):
    return [[button(view, "structure", "str_sections")]]


def selector(item):
    return {
        name: item[name] for name in (
            "template_id", "version_id", "version", "version_row_version",
            "template_row_version", "definition_hash",
        )
    }


def find(rows, identity):
    item = next((item for item in rows if item["id"] == identity), None)
    if item is None:
        raise problem(404, "not_found")
    return item


def back_rows(view, target):
    rows = [[button(view, "refresh_structure", "str_refresh")]]
    if target["kind"] == "question":
        rows.append([button(view, "back_questions", "str_qp", target.get("page", 0))])
    if target["kind"] != "sections":
        rows.append([button(view, "back_sections", "str_sections")])
    rows.append([button(view, "back_draft", "str_draft")])
    rows.extend(cards.back_rows(view))
    return rows


async def render(callback, state, saved, view, api, target, *, reload=False):
    result = await api.read_structure(
        template_id=UUID(view["draft"]["template_id"]),
        version_id=UUID(view["draft"]["version_id"]), **cards.binding(view),
    )
    item = result["item"]
    if not reload and (
        item["version_row_version"] != view["draft"]["version_row_version"]
        or item["definition_hash"] != view["draft"]["definition_hash"]
    ):
        raise problem(409, "ROW_VERSION_CONFLICT")
    target = deepcopy(target)
    next_view = {
        **cards.fresh(view, result, "structure_" + target["kind"]),
        "draft": selector(item), "source_language": item["source_language"],
    }
    language = next_view["language"]
    prefix = (
        tr("original_language", language) + ": " + item["source_language"]
        + "\n" + tr("number", language) + ": " + str(item["version"])
    )
    section = None
    if target["kind"] != "sections":
        section = find(item["sections"], target["section_id"])
    rows = []

    if target["kind"] == "question":
        question = find(section["questions"], target["question_id"])
        unit = None
        if question["unit_code"] is not None:
            unit = await api.unit_option(
                code=question["unit_code"], expected_language=language,
                **cards.binding(view),
            )
        text = escape(question["label"]) + "\n\n" + prefix
        text += (
            "\n\n" + tr("type", language) + ": " + tr(question["question_type"], language)
            + "\n" + tr("active" if question["active"] else "inactive", language)
            + "\n" + tr("required", language) + ": " + tr("yes" if question["required"] else "no", language)
            + "\n" + tr("unit", language) + ": "
            + (tr("empty", language) if unit is None else escape(unit_text(unit)))
            + "\n" + tr("condition", language) + ": " + tr("yes" if question["has_condition"] else "no", language)
            + "\n" + tr("options", language) + ": " + str(question["option_count"])
            + question_detail_text(question, language)
            + (binding_text(question, language) if question.get("work_type_source") else "")
        )
        if question["work_type_version_policy"] == "PINNED":
            pinned = await api.pinned_work(
                question, expected_language=language, **cards.binding(view),
            )
            text += "\n" + (escape(pinned) if pinned else tr("pinned_missing", language))
    else:
        items = item["sections"] if target["kind"] == "sections" else section["questions"]
        pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = target.get("page", 0)
        if reload:
            page = min(page, pages - 1)
        if type(page) is not int or not 0 <= page < pages:
            raise ValueError("Structure page is unavailable.")
        target["page"] = page
        visible = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        next_view["choice_ids"] = [entry["id"] for entry in visible]
        pick = "str_section" if target["kind"] == "sections" else "str_question"
        paging = "str_sp" if target["kind"] == "sections" else "str_qp"
        text = tr("sections_title" if target["kind"] == "sections" else "questions_title", language)
        text += "\n\n" + prefix
        if section is not None:
            text += "\n\n" + escape(section["label"])
            text += "\n" + tr("active" if section["active"] else "inactive", language)
            if section.get("after_base_phase_code") is not None:
                from ui.construction_work_catalog import phase_text
                text += "\n" + tr("after_base_phase", language) + " · " + phase_text(
                    section["after_base_phase_code"], language,
                )
        text += "\n\n" + str(page + 1) + " / " + str(pages)
        rows = [
            [InlineKeyboardButton(
                text=("⏸ " if not entry["active"] else "") + entry["label"][:85],
                callback_data=cards.cb(next_view, pick, index),
            )]
            for index, entry in enumerate(visible)
        ]
        if page:
            rows.append([button(next_view, "previous", paging, page - 1)])
        if page + 1 < pages:
            rows.append([button(next_view, "next", paging, page + 1)])

    if target["kind"] == "sections":
        from handlers.construction.construction_template_draft_section import navigation_rows as section_actions
        rows.extend(section_actions(next_view, await state.get_data()))
    if target["kind"] == "questions":
        from handlers.construction.construction_template_draft_question import navigation_rows as question_rows
        rows.extend(question_rows(next_view, await state.get_data()))
        if section.get("after_base_phase_code") is not None:
            next_view["custom_section"] = True
            rows.append([button(next_view, "move_custom_phase", "sec_move")])
    if target["kind"] in ("questions", "question"):
        rows.append([button(next_view, "edit_label", "str_label")])
        rows.append([button(next_view, "change_order", "str_order")])
        rows.append([button(next_view, "change_active", "str_active")])
        if target["kind"] == "question":
            rows.append([button(next_view, "change_required", "str_required")])
            next_view["can_edit_details"] = True
            rows.append([button(next_view, "details", "detail_open")])
            if not question["is_gate"]:
                if question["question_type"] in ("SINGLE_CHOICE", "MULTI_CHOICE"):
                    next_view["can_edit_options"] = True
                    rows.append([button(next_view, "rule_option", "opt_open")])
                next_view["question_settings"] = [2]
                if question["question_type"] in ("NUMBER", "CALCULATED"):
                    next_view["question_settings"] = [0, 1, 2]
                    rows.append([button(next_view, "unit", "setting_open", 0)])
                    rows.append([button(next_view, "formula_type", "setting_open", 1)])
                rows.append([button(next_view, "photo_policy", "setting_open", 2)])
                next_view["can_edit_rules"] = True
                rows.append([button(next_view, "advanced_rules", "rule_open")])
                rows.append([button(next_view, "edit_condition", "cond_open")])
                rows.append([button(next_view, "bind_work_type", "wb_open")])
            if question["question_type"] in ("NUMBER", "CALCULATED"):
                next_view["numeric_question"] = True
                rows.append([button(next_view, "numeric_bounds", "str_bounds")])
    next_view["structure"] = target
    await cards.show(
        callback, state, saved, next_view, text, rows + back_rows(next_view, target),
    )


async def flag_review(callback, state, saved, view, api, *, kind, item_id, field):
    from handlers.construction import construction_template_draft_header as editor
    result = await api.prepare_flag(
        template_id=UUID(view["draft"]["template_id"]),
        version_id=UUID(view["draft"]["version_id"]),
        expected_row_version=view["draft"]["version_row_version"],
        expected_definition_hash=view["draft"]["definition_hash"],
        kind=kind, item_id=item_id, field=field, **cards.binding(view),
    )
    next_view = {
        **cards.fresh(view, result, "header_review"),
        "draft": selector(result["item"]),
        "header_request": deepcopy(result["request"]),
    }
    language = next_view["language"]
    text = (
        tr("review_flags", language)
        + "\n\n" + tr("original_language", language) + ": "
        + result["request"]["source_language"]
        + "\n\n" + escape(result["label"])
        + "\n\n" + tr(field + "_flag", language) + ": "
        + tr("yes" if result["original"] else "no", language)
        + " → " + tr("yes" if result["value"] else "no", language)
        + "\n\n" + tr("flags_note", language)
    )
    await editor.show(callback, state, saved, next_view, text, [
        [editor.button(next_view, "save", "hdr_save")],
        [editor.button(next_view, "cancel", "hdr_back")],
    ])


async def handle_structure_action(
    callback, state, saved, view, action, index, *, bot=None, event_update=None,
):
    phase = view.get("phase")
    current = view.get("structure", {})
    if not isinstance(view.get("draft"), dict):
        return
    from handlers.construction import construction_template_draft_section as section_form
    if action in section_form.ACTIONS:
        await section_form.handle_section_action(
            callback, state, saved, view, action, index, bot=bot, event_update=event_update,
        )
        return
    from handlers.construction import construction_template_draft_question as question_form
    if action in question_form.ACTIONS:
        await question_form.question_action(
            callback, state, saved, view, action, index, bot=bot, event_update=event_update,
        )
        return
    from handlers.construction import construction_template_draft_condition as condition_form
    if action in condition_form.ACTIONS:
        await condition_form.handle(
            callback, state, saved, view, action, index, bot=bot, event_update=event_update,
        )
        return
    from handlers.construction import construction_template_draft_rules as rule_form
    if action in rule_form.ACTIONS:
        await rule_form.handle(callback, state, saved, view, action, index, bot=bot, event_update=event_update)
        return
    from handlers.construction import construction_template_draft_binding as binding_form
    if action in binding_form.ACTIONS:
        await binding_form.handle(callback, state, saved, view, action, index, bot=bot, event_update=event_update)
        return
    if action == "str_bounds":
        if phase != "structure_question" or not view.get("numeric_question"):
            return
        numeric = {**view, **cards.fresh(view, view, "numeric_bounds")}
        rows = [[button(numeric, field, "str_bound", index)]
                for index, field in enumerate(NUMERIC_BOUND_FIELDS)]
        rows.append([button(numeric, "back_questions", "str_qp", current["page"])])
        await cards.show(callback, state, saved, numeric, tr("numeric_bounds", view["language"]), rows)
        return
    reload = action == "str_refresh"
    if action in ("str_label", "str_active", "str_required", "str_order"):
        if phase not in ("structure_questions", "structure_question"):
            return
        if action == "str_required" and phase != "structure_question":
            return
        target = None
    elif action == "str_bound":
        if phase != "numeric_bounds" or not 0 <= index < len(NUMERIC_BOUND_FIELDS):
            return
        target = None
    elif action == "str_draft":
        if phase not in PHASES + ("structure_blocked",):
            return
        target = None
    elif action == "str_refresh":
        if phase == "structure_blocked":
            target = {"kind": "sections", "page": 0}
        elif phase in PHASES:
            target = deepcopy(current)
        else:
            return
    elif action == "str_sections":
        if phase not in ("draft", "section_phase", "section_name", "header_review") + PHASES:
            return
        target = {"kind": "sections", "page": 0}
    elif action == "str_sp":
        if phase != "structure_sections":
            return
        target = {"kind": "sections", "page": index}
    elif action == "str_section":
        if phase != "structure_sections" or index >= len(view.get("choice_ids", [])):
            return
        target = {
            "kind": "questions", "section_id": view["choice_ids"][index], "page": 0,
        }
    elif action == "str_qp":
        if not current.get("section_id") or phase not in (
            "structure_questions", "structure_question", "question_type", "question_required",
            "question_text", "question_options", "question_detail", "question_units",
            "header_review", "numeric_bounds",
        ):
            return
        target = {
            "kind": "questions", "section_id": current["section_id"], "page": index,
        }
    elif action == "str_question":
        if phase != "structure_questions" or index >= len(view.get("choice_ids", [])):
            return
        target = {
            "kind": "question", "section_id": current["section_id"],
            "question_id": view["choice_ids"][index], "page": current["page"],
        }
    else:
        return

    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            if action in ("str_label", "str_active", "str_required", "str_order", "str_bound"):
                from handlers.construction import construction_template_draft_header as editor
                pending = drafts.state_map(await state.get_data(), cards.HEADER_PENDING)
                if pending.get(drafts.slot(view)):
                    await editor.show(
                        callback, state, saved, view, editor.tr("pending", view["language"]),
                        [*editor.recovery_rows(view, await state.get_data()), *cards.back_rows(view)],
                    )
                else:
                    kind = "QUESTION" if phase in ("structure_question", "numeric_bounds") else "SECTION"
                    identity = current["question_id"] if kind == "QUESTION" else current["section_id"]
                    if action in ("str_label", "str_order", "str_bound"):
                        field = NUMERIC_BOUND_FIELDS[index] if action == "str_bound" else (
                            "label" if action == "str_label" else "sort_order"
                        )
                        await editor.input_form(
                            callback, state, saved, view, TemplateDraftLabelBotApi(service),
                            field,
                            kind=kind, item_id=UUID(identity),
                        )
                    else:
                        await flag_review(
                            callback, state, saved, view, TemplateDraftLabelBotApi(service),
                            kind=kind, item_id=UUID(identity),
                            field="active" if action == "str_active" else "required",
                        )
                return
            api = TemplateDraftStructureBotApi(service)
            if action == "str_draft":
                await drafts.open_draft(callback, state, saved, view, api, refresh=True)
            else:
                await render(callback, state, saved, view, api, target, reload=reload)
    except Exception as error:
        cards.logger.warning(
            "construction_bot_draft_structure_failed error_type=%s status=%s code=%s",
            type(error).__name__, getattr(error, "status_code", None),
            getattr(error, "code", None),
        )
        view = {
            **cards.fresh(view, {"actor_user_id": view["actor_user_id"], "language": view["language"]},
                          "structure_blocked"),
            "draft": deepcopy(view["draft"]),
        }
        status = getattr(error, "status_code", None)
        notice = "conflict" if status == 409 else "invalid_change" if status == 422 else "unavailable"
        await cards.show(callback, state, saved, view, tr(notice, view["language"]), [
            [button(view, "refresh_structure", "str_refresh")],
            [button(view, "back_draft", "str_draft")],
            *cards.back_rows(view),
        ])

# CON_032_TELEGRAM_ADD_BASE_SECTION_V1

# CON_033_TELEGRAM_ADD_SIMPLE_QUESTION_V1

# CON_033_TELEGRAM_CHOICE_QUESTIONS_V1

# CON_033_TELEGRAM_EXTENDED_QUESTION_TYPES_V1

# CON_037_TELEGRAM_QUESTION_UNIT_V1

# CON_038_TELEGRAM_DISPLAY_CONDITION_V1

# CON_038_TELEGRAM_NUMERIC_BOUNDS_V1

# CON_038_TELEGRAM_ADVANCED_RULES_V1

# CON_039_TELEGRAM_QUESTION_BINDING_V1

# CON_039A_TELEGRAM_CUSTOM_PHASES_V1
