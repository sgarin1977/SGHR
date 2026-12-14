"""Add a regular question to an exact section of an organization draft."""
from copy import deepcopy
from html import escape
from uuid import UUID, uuid4

from aiogram.types import InlineKeyboardButton

from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_draft_header as editor
from handlers.construction import construction_template_draft_structure as structure
from handlers.construction.construction_lead_create import lock_for, private
from handlers.construction.construction_template_draft_section import form_view
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_template_draft_header_bot_api import text_value
from services.construction.construction_template_draft_section_bot_api import (
    AUTHORABLE_QUESTION_TYPES, CALCULATED_FORMULA_TYPES, CHOICE_QUESTION_TYPES,
    MAX_CHOICE_OPTIONS, PHOTO_POLICIES, TemplateDraftSectionBotApi,
)
from services.construction.construction_unit_catalog_bot_api import ConstructionUnitCatalogBotApi
from ui.construction_template_draft_section import tr
from ui.construction_unit_catalog import unit_text
from ui.construction_template_draft_structure import question_detail_text
from ui.platform_organization_create import language_name

UNIT_ACTIONS = ("q_units", "q_unit_page", "q_unit")
ACTIONS = ("q_add", "q_type", "q_required", "q_optional", "q_options_done", "q_review_page", "q_detail") + UNIT_ACTIONS
REVIEW_PAGE_SIZE = 8
QUESTION_DETAILS = {
    "PHOTO": ("photo_policy", PHOTO_POLICIES),
    "CALCULATED": ("formula_type", CALCULATED_FORMULA_TYPES),
}


def navigation_rows(view, data):
    return editor.recovery_rows(view, data) or [[structure.button(view, "add_question", "q_add")]]


def back(view):
    return [structure.button(view, "back_questions", "str_qp", view["structure"]["page"])]


UNIT_PAGE_SIZE = 6
NUMERIC_QUESTION_TYPES = ("NUMBER", "CALCULATED")


def question_unit_text(view):
    unit = view.get("question_unit")
    return "" if unit is None else (
        "\n" + tr("unit", view["language"]) + " · " + escape(unit_text(unit))
    )


def title_rows(view):
    if view["question_type"] in NUMERIC_QUESTION_TYPES:
        return [[structure.button(view, "unit", "q_units")]]
    return []


async def unit_picker(callback, state, saved, view, action, index, *, bot, event_update):
    language = view["language"]
    phase = view["phase"]
    if action == "q_units":
        if phase != "question_text" or view["question_type"] not in NUMERIC_QUESTION_TYPES:
            return
        try:
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                result = await ConstructionUnitCatalogBotApi(service).read(**cards.binding(view))
            if result["language"] != language or result["actor_user_id"] != view["actor_user_id"]:
                raise ValueError("Unit catalog context changed.")
            units = [
                {key: entry[key] for key in ("code", "label", "symbol")}
                for entry in result["item"]["units"]
            ]
        except Exception as error:
            cards.logger.warning(
                "construction_bot_question_unit_catalog_failed error_type=%s status=%s code=%s",
                type(error).__name__, getattr(error, "status_code", None), getattr(error, "code", None),
            )
            await cards.show(
                callback, state, saved, view, tr("unavailable", language) + "\n\n" + title_prompt(view),
                title_rows(view) + [back(view)],
            )
            return
        page = 0
    elif phase != "question_units":
        return
    elif action == "q_unit":
        if index:
            if index not in view["visible_unit_indices"]:
                return
            unit = view["unit_options"][index - 1]
        else:
            unit = None
        view = {
            **{key: value for key, value in view.items() if key not in ("unit_options", "visible_unit_indices")},
            "phase": "question_text", "nonce": uuid4().hex, "question_unit": unit,
        }
        await cards.show(callback, state, saved, view, title_prompt(view), title_rows(view) + [back(view)])
        return
    else:
        units, page = view["unit_options"], index

    start = page * UNIT_PAGE_SIZE
    if not 0 <= start < len(units):
        return
    stop = min(start + UNIT_PAGE_SIZE, len(units))
    view = {
        **view, "phase": "question_units", "nonce": uuid4().hex,
        "unit_options": units, "visible_unit_indices": list(range(start + 1, stop + 1)),
    }
    rows = [[InlineKeyboardButton(text=unit_text(units[i]), callback_data=cards.cb(view, "q_unit", i + 1))]
            for i in range(start, stop)]
    paging = []
    if page:
        paging.append(structure.button(view, "previous", "q_unit_page", page - 1))
    if stop < len(units):
        paging.append(structure.button(view, "next", "q_unit_page", page + 1))
    if paging:
        rows.append(paging)
    rows.append([structure.button(view, "no_unit", "q_unit", 0)])
    await cards.show(callback, state, saved, view, tr("pick_unit", language), rows + [back(view)])


def title_prompt(view):
    language = view["language"]
    return (
        tr("original_language", language) + " · " + language_name(view["source_language"])
        + "\n\n" + tr("enter_question", language)
        + question_unit_text(view)
    )


async def question_action(callback, state, saved, view, action, index, *, bot=None, event_update=None):
    if action in UNIT_ACTIONS:
        await unit_picker(callback, state, saved, view, action, index, bot=bot, event_update=event_update)
        return
    if action == "q_options_done":
        if view["phase"] == "question_options" and view["choice_labels"]:
            await prepare_preview(
                callback, state, saved, view, view["question_title"], view["choice_labels"],
                bot=bot, event_update=event_update,
            )
        return
    if action == "q_review_page":
        if view["phase"] == "header_review" and "question_review_text" in view:
            await render_review(callback, state, saved, {**view, "nonce": uuid4().hex}, index)
        return
    language = view["language"]
    if action == "q_add" and view["phase"] == "structure_questions":
        if editor.recovery_rows(view, await state.get_data()):
            return
        next_view = {**form_view(view, "question_type"), "structure": deepcopy(view["structure"])}
        rows = [[structure.button(next_view, kind, "q_type", index)]
                for index, kind in enumerate(AUTHORABLE_QUESTION_TYPES)]
        text = tr("pick_question_type", language)
    elif action == "q_type" and view["phase"] == "question_type" and 0 <= index < len(AUTHORABLE_QUESTION_TYPES):
        next_view = {
            **form_view(view, "question_required"), "structure": deepcopy(view["structure"]),
            "question_type": AUTHORABLE_QUESTION_TYPES[index],
        }
        rows = [[structure.button(next_view, "yes", "q_required"),
                 structure.button(next_view, "no", "q_optional")]]
        text = tr("ask_question_required", language)
    elif action in ("q_required", "q_optional") and view["phase"] == "question_required":
        next_view = {
            **form_view(view, "question_text"), "structure": deepcopy(view["structure"]),
            "question_type": view["question_type"], "required": action == "q_required",
        }
        detail = QUESTION_DETAILS.get(view["question_type"])
        if detail is None:
            rows = []
            text = title_prompt(next_view)
        else:
            field, values = detail
            next_view["phase"] = "question_detail"
            rows = [[structure.button(next_view, field + "_" + value, "q_detail", index)]
                    for index, value in enumerate(values)]
            text = tr("pick_" + field, language)
    elif action == "q_detail" and view["phase"] == "question_detail":
        field, values = QUESTION_DETAILS[view["question_type"]]
        if not 0 <= index < len(values):
            return
        next_view = {**view, **form_view(view, "question_text"), field: values[index]}
        rows = []
        text = title_prompt(next_view)
    else:
        return
    if next_view["phase"] == "question_text":
        rows.extend(title_rows(next_view))
    await cards.show(callback, state, saved, next_view, text, rows + [back(next_view)])


async def question_input(message, state):
    if (
        not private(message) or not isinstance(getattr(message, "text", None), str)
        or message.text.startswith("/") or await state.get_state() is not None
    ):
        return False
    data = await state.get_data()
    view = data.get(cards.VIEW)
    return (
        cards.shell.bound(data, view, message.from_user.id, data.get("last_menu_message_id"))
        and view.get("phase") in ("question_text", "question_options")
    )


async def show_options(event, state, saved, view):
    language = view["language"]
    options = view["choice_labels"]
    text = escape(view["question_title"])
    if len(options) < MAX_CHOICE_OPTIONS:
        text += "\n\n" + tr("enter_options", language).format(limit=MAX_CHOICE_OPTIONS)
    rows = []
    if options:
        text += "\n\n" + tr("options", language) + " · " + str(len(options))
        first = max(0, len(options) - 4)
        text += "\n" + "\n".join(
            f"{index + 1}. {escape(options[index])}" for index in range(first, len(options))
        )
        rows.append([structure.button(view, "review_options", "q_options_done")])
    await editor.show(event, state, saved, view, text, rows + [back(view)])


async def render_review(event, state, saved, view, page):
    request = view["header_request"]
    body = request["body"]
    options = body["question"].get("options", ())
    language = view["language"]
    text = view["question_review_text"]
    rows = []
    if options:
        pages = (len(options) + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE
        if not 0 <= page < pages:
            return
        labels = body["labels"][request["expected"]["source_language"]]
        start = page * REVIEW_PAGE_SIZE
        text += "\n\n" + tr("options", language) + f" · {len(options)} ({page + 1}/{pages})"
        text += "\n" + "\n".join(
            f"{i + 1}. {escape(labels[option['label_key']])}"
            for i, option in enumerate(options[start:start + REVIEW_PAGE_SIZE], start)
        )
        paging = []
        if page:
            paging.append(structure.button(view, "previous", "q_review_page", page - 1))
        if page + 1 < pages:
            paging.append(structure.button(view, "next", "q_review_page", page + 1))
        if paging:
            rows.append(paging)
    rows.extend([[editor.button(view, "save", "hdr_save")], back(view)])
    await editor.show(event, state, saved, view, text, rows)


async def question_message(message, state, bot=None, event_update=None):
    async with lock_for(bot, message.from_user.id):
        if not await question_input(message, state):
            return
        data = await state.get_data()
        view, saved = data[cards.VIEW], cards.snapshot(data)
        language = view["language"]
        if view["phase"] == "question_options":
            try:
                batch = [text_value("title", line) for line in message.text.split("\n") if line.strip()]
                options = view["choice_labels"] + batch
                if not batch or len(options) > MAX_CHOICE_OPTIONS:
                    raise ValueError("Invalid number of options.")
            except ValueError:
                await message.answer(tr("invalid_options", language).format(limit=MAX_CHOICE_OPTIONS))
                return
            next_view = {**view, "choice_labels": options, "nonce": uuid4().hex}
            await show_options(message, state, saved, next_view)
            return

        try:
            title = text_value("title", message.text)
        except ValueError:
            await message.answer(tr("enter_question", language))
            return
        if view["question_type"] in CHOICE_QUESTION_TYPES:
            next_view = {
                **view, **form_view(view, "question_options"),
                "question_title": title, "choice_labels": [],
            }
            await show_options(message, state, saved, next_view)
            return
        await prepare_preview(
            message, state, saved, view, title, (), bot=bot, event_update=event_update,
        )


async def prepare_preview(event, state, saved, view, title, options, *, bot, event_update):
    language = view["language"]
    draft, target = view["draft"], view["structure"]
    detail = {field: view[field] for field in ("photo_policy", "formula_type") if field in view}
    unit = view.get("question_unit")
    if unit is not None:
        detail["unit_code"] = unit["code"]
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            result = await TemplateDraftSectionBotApi(service).prepare_question(
                template_id=UUID(draft["template_id"]), version_id=UUID(draft["version_id"]),
                expected_row_version=draft["version_row_version"],
                expected_definition_hash=draft["definition_hash"],
                section_id=UUID(target["section_id"]), question_type=view["question_type"],
                required=view["required"], title=title, options=options, **detail, **cards.binding(view),
            )
    except Exception as error:
        status = getattr(error, "status_code", None)
        cards.logger.warning(
            "construction_bot_draft_question_prepare_failed error_type=%s status=%s code=%s",
            type(error).__name__, status, getattr(error, "code", None),
        )
        key = "conflict" if status == 409 else "invalid_change" if status == 422 else "unavailable"
        blocked = form_view(view, "structure_blocked")
        await editor.show(event, state, saved, blocked, tr(key, language), [
            [structure.button(blocked, "refresh_structure", "str_refresh")], *cards.back_rows(blocked),
        ])
        return

    next_view = {
        **cards.fresh(view, result, "header_review"), "draft": deepcopy(draft),
        "structure": deepcopy(target), "header_request": deepcopy(result["request"]),
    }
    language = next_view["language"]
    text = (
        tr("add_question", language) + "\n\n" + escape(result["section_label"])
        + "\n" + escape(title)
        + "\n\n" + tr("type", language) + " · " + tr(view["question_type"], language)
        + "\n" + tr("required", language) + " · " + tr("yes" if view["required"] else "no", language)
    )
    next_view["question_review_text"] = text + question_detail_text(detail, language) + question_unit_text(view)
    await render_review(event, state, saved, next_view, 0)


# CON_033_TELEGRAM_ADD_SIMPLE_QUESTION_V1

# CON_033_TELEGRAM_CHOICE_QUESTIONS_V1

# CON_033_TELEGRAM_EXTENDED_QUESTION_TYPES_V1

# CON_037_TELEGRAM_QUESTION_UNIT_V1
