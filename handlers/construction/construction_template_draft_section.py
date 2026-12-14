"""Create a base-phase section and its required initial question."""
from copy import deepcopy
from html import escape
from uuid import UUID

from aiogram.types import InlineKeyboardButton

from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_draft_header as editor
from handlers.construction.construction_lead_create import lock_for, private
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_starter_template_definitions import PHASES
from services.construction.construction_template_draft_header_bot_api import text_value
from services.construction.construction_template_draft_section_bot_api import TemplateDraftSectionBotApi
from ui.construction_template_draft_section import tr
from ui.construction_work_catalog import phase_text
from ui.platform_organization_create import language_name

ACTIONS = ("sec_add", "sec_page", "sec_phase", "sec_custom", "sec_move")
PAGE_SIZE = 5


def button(view, label, action, index=None):
    return InlineKeyboardButton(
        text=tr(label, view["language"]), callback_data=cards.cb(view, action, index),
    )


def navigation_rows(view, data):
    recovery = editor.recovery_rows(view, data)
    return recovery or [
        [button(view, "add_section", "sec_add")],
        [button(view, "add_custom_phase", "sec_custom")],
    ]


def form_view(view, phase):
    return {
        **cards.fresh(view, view, phase), "draft": deepcopy(view["draft"]),
        "source_language": view["source_language"],
    }


def back(view):
    return [button(view, "back_sections", "str_sections")]


async def handle_section_action(callback, state, saved, view, action, index, *, bot=None, event_update=None):
    target = view.get("structure", {})
    if action in ("sec_add", "sec_custom"):
        if view["phase"] != "structure_sections" or editor.recovery_rows(view, await state.get_data()):
            return
        mode, page = ("custom" if action == "sec_custom" else "base"), 0
    elif action == "sec_move":
        if view["phase"] != "structure_questions" or not view.get("custom_section"):
            return
        if editor.recovery_rows(view, await state.get_data()):
            return
        mode, page = "move", 0
    elif view["phase"] != "section_phase":
        return
    elif action == "sec_phase":
        if index not in view["phase_choices"]:
            return
        phase = PHASES[index]
        mode = view["section_mode"]
        if mode == "move":
            await review_move(callback, state, saved, view, phase, bot=bot, event_update=event_update)
            return
        view = {**form_view(view, "section_name"), "work_phase": phase, "section_mode": mode}
        language = view["language"]
        text = (
            selected_phase(phase, language, custom=mode == "custom")
            + "\n" + tr("original_language", language) + " · " + language_name(view["source_language"])
            + "\n\n" + tr("enter_name", language)
        )
        await cards.show(callback, state, saved, view, text, [back(view)])
        return
    else:
        mode, page = view["section_mode"], index
        if not 0 <= page * PAGE_SIZE < len(PHASES):
            return

    view = {**form_view(view, "section_phase"), "section_mode": mode}
    if mode == "move":
        view["structure"] = deepcopy(target)
    choices = range(page * PAGE_SIZE, min((page + 1) * PAGE_SIZE, len(PHASES)))
    view["phase_choices"] = list(choices)
    language = view["language"]
    rows = [[InlineKeyboardButton(
        text=phase_text(PHASES[index], language), callback_data=cards.cb(view, "sec_phase", index),
    )] for index in choices]
    paging = []
    if page:
        paging.append(button(view, "previous", "sec_page", page - 1))
    if (page + 1) * PAGE_SIZE < len(PHASES):
        paging.append(button(view, "next", "sec_page", page + 1))
    if paging:
        rows.append(paging)
    prompt = "pick_phase" if mode == "base" else "pick_phase_anchor"
    await cards.show(callback, state, saved, view, tr(prompt, language), rows + [back(view)])


def selected_phase(phase, language, *, custom):
    title = phase_text(phase, language)
    return tr("after_base_phase", language) + " · " + title if custom else title


async def review_move(callback, state, saved, view, phase, *, bot, event_update):
    draft = view["draft"]
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            result = await TemplateDraftSectionBotApi(service).prepare_section_move(
                template_id=UUID(draft["template_id"]), version_id=UUID(draft["version_id"]),
                expected_row_version=draft["version_row_version"], expected_definition_hash=draft["definition_hash"],
                section_id=UUID(view["structure"]["section_id"]), phase=phase, **cards.binding(view),
            )
    except Exception as error:
        status = getattr(error, "status_code", None)
        key = "conflict" if status == 409 else "invalid_order" if status == 422 else "unavailable"
        next_view = form_view(view, "structure_blocked")
        await cards.show(callback, state, saved, next_view, tr(key, view["language"]), [
            [button(next_view, "refresh_structure", "str_refresh")], *cards.back_rows(next_view),
        ])
        return

    next_view = {
        **cards.fresh(view, result, "header_review"), "draft": deepcopy(draft),
        "header_request": deepcopy(result["request"]),
    }
    language = next_view["language"]
    text = (
        escape(result["label"]) + "\n\n" + selected_phase(result["original"], language, custom=True)
        + "\n→\n" + selected_phase(phase, language, custom=True)
    )
    await cards.show(callback, state, saved, next_view, text, [
        [editor.button(next_view, "save", "hdr_save")], back(next_view),
    ])


async def section_name_input(message, state):
    if (
        not private(message) or not isinstance(getattr(message, "text", None), str)
        or message.text.startswith("/") or await state.get_state() is not None
    ):
        return False
    data = await state.get_data()
    view = data.get(cards.VIEW)
    return (
        cards.shell.bound(data, view, message.from_user.id, data.get("last_menu_message_id"))
        and view.get("phase") == "section_name"
    )


async def section_name_message(message, state, bot=None, event_update=None):
    async with lock_for(bot, message.from_user.id):
        if not await section_name_input(message, state):
            return
        data = await state.get_data()
        view, saved = data[cards.VIEW], cards.snapshot(data)
        language = view["language"]
        try:
            title = text_value("title", message.text)
        except ValueError:
            await message.answer(tr("enter_name", language))
            return
        draft, phase = view["draft"], view["work_phase"]
        custom = view.get("section_mode") == "custom"
        try:
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                result = await TemplateDraftSectionBotApi(service).prepare_section(
                    template_id=UUID(draft["template_id"]), version_id=UUID(draft["version_id"]),
                    expected_row_version=draft["version_row_version"],
                    expected_definition_hash=draft["definition_hash"],
                    phase=phase, title=title, **({"custom": True} if custom else {}), **cards.binding(view),
                )
        except Exception as error:
            cards.logger.warning(
                "construction_bot_draft_section_prepare_failed error_type=%s status=%s code=%s",
                type(error).__name__, getattr(error, "status_code", None), getattr(error, "code", None),
            )
            key = {
                "ROW_VERSION_CONFLICT": "conflict",
                "TEMPLATE_ORDER_INVALID": "order_full",
                "TEMPLATE_GATE_LANGUAGE_UNAVAILABLE": "gate_locale_missing",
            }.get(getattr(error, "code", None))
            if key is None:
                key = "invalid_change" if getattr(error, "status_code", None) == 422 else "unavailable"
            view = form_view(view, "structure_blocked")
            await editor.show(message, state, saved, view, tr(key, language), [
                [button(view, "refresh_structure", "str_refresh")], *cards.back_rows(view),
            ])
            return

        next_view = {
            **cards.fresh(view, result, "header_review"),
            "draft": deepcopy(draft), "header_request": deepcopy(result["request"]),
        }
        language = next_view["language"]
        gate_title, *options = result["gate"]
        text = (
            tr("add_custom_phase" if custom else "add_section", language)
            + "\n\n" + selected_phase(phase, language, custom=custom)
            + "\n" + escape(title) + "\n\n" + tr("initial_gate", language)
            + "\n" + escape(gate_title) + "\n" + escape(" · ".join(options))
        )
        await editor.show(message, state, saved, next_view, text, [
            [editor.button(next_view, "save", "hdr_save")], back(next_view),
        ])

# CON_032_TELEGRAM_ADD_BASE_SECTION_V1

# CON_039A_TELEGRAM_CUSTOM_PHASES_V1
