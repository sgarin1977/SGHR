"""Published organization template list and exact-version cards."""
from copy import deepcopy
from html import escape
import logging
from uuid import UUID, uuid4

from aiogram import F, Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from handlers.construction import construction_stage2_settings as shell
from handlers.construction.construction_lead_create import private, lock_for
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_organization_templates_bot_api import OrganizationTemplatesBotApi
from services.construction.construction_language_bot_api import problem
from ui.construction_organization_templates import tr
from ui.construction_template_draft_structure import binding_text, question_detail_text, tr as structure_tr
from ui.construction_unit_catalog import tr as page_tr
from ui.construction_template_translation import template_heading
from utils.telegram_cleanup import edit_or_replace_menu_message

router = Router(name="construction_organization_templates_bot")
logger = logging.getLogger(__name__)
VIEW = "construction_organization_templates_bot_view"
CONTEXT = "construction_suite_context"
PENDING = "construction_template_draft_pending_creates"
DRAFTS = "construction_template_draft_known_selectors"
HEADER_PENDING = "construction_template_draft_header_pending"
PUBLISH_PENDING = "construction_template_publication_pending"
INITIAL_PENDING = "construction_initial_template_pending"
INITIAL_ACTIONS = ("ownnew", "ownlang", "ownsave", "ownretry")
PUBLISH_ACTIONS = ("pubreview", "pubconfirm", "pubretry", "pubcancel", "pubopen")
KEYS = (VIEW, PENDING, DRAFTS, HEADER_PENDING, PUBLISH_PENDING, INITIAL_PENDING, CONTEXT, shell.VIEW, "last_menu_message_id")
HEADER_ACTIONS = ("hdr_title", "hdr_description", "hdr_clear", "hdr_save", "hdr_retry", "hdr_back")
DRAFT_ACTIONS = ("draftnew", "draftcreate", "draftretry", "draftopen", "draftrefresh", "draftcheck")
STRUCTURE_ACTIONS = (
    "str_sections", "str_sp", "str_section", "str_qp",
    "str_question", "str_refresh", "str_draft", "str_label",
    "str_active", "str_required", "str_order",
    "sec_add", "sec_page", "sec_phase", "sec_custom", "sec_move",
    "q_add", "q_type", "q_required", "q_optional",
    "q_options_done", "q_review_page", "q_detail", "q_units", "q_unit_page", "q_unit",
    "cond_open", "cond_src", "cond_sp", "cond_value", "cond_vp", "cond_clear", "cond_back",
    "str_bounds", "str_bound",
    "setting_open", "setting_pick",
    "opt_open", "opt_page", "opt_pick", "opt_add",
    "detail_open", "detail_field",
    "rule_open", "rule_field", "rule_reset", "rule_check", "rule_clear", "rule_page", "rule_back",
    "wb_open", "wb_master", "wb_org", "wb_next", "wb_pick", "wb_current", "wb_pin", "wb_clear", "wb_back",
)


def snapshot(data):
    return {key: deepcopy(data.get(key)) for key in KEYS}


def same(data, saved):
    return all(data.get(key) == saved.get(key) for key in KEYS)


def binding(view):
    return {
        "telegram_user_id": view["telegram_user_id"],
        "tenant_id": UUID(view["tenant_id"]),
        "expected_user_id": UUID(view["actor_user_id"]),
    }


def fresh(view, result, phase):
    return {
        "telegram_user_id": view["telegram_user_id"], "tenant_id": view["tenant_id"],
        "actor_user_id": result["actor_user_id"], "language": result["language"],
        "menu_id": view["menu_id"], "phase": phase, "nonce": uuid4().hex,
    }


def cb(view, action, index=None):
    value = "OTC:" + action + ":" + view["nonce"]
    return value if index is None else value + ":" + str(index)


def button(view, key, action):
    return InlineKeyboardButton(
        text=tr(key, view["language"]), callback_data=cb(view, action),
    )


def back_rows(view):
    return [
        [button(view, "list", "list")],
        [InlineKeyboardButton(
            text=shell.tr("title", view["language"]), callback_data="C2:open",
        )],
    ]


async def show(callback, state, saved, view, text, rows):
    if not same(await state.get_data(), saved):
        return
    sent = await edit_or_replace_menu_message(
        callback=callback, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    if not same(await state.get_data(), saved):
        return
    await state.update_data(**{
        VIEW: {**view, "menu_id": sent.message_id},
        shell.VIEW: {}, "last_menu_message_id": sent.message_id,
    })


async def navigation_middleware(handler, event, data):
    state = data.get("state")
    if state is not None and private(event) and not (event.data or "").startswith("OTC:"):
        if (await state.get_data()).get(VIEW):
            await state.update_data(**{VIEW: {}})
    return await handler(event, data)


async def listing(callback, state, saved, view, api, cursor=None):
    result = await api.list_templates(cursor=cursor, **binding(view))
    view = fresh(view, result, "list")
    view["choices"] = [
        {name: item[name] for name in ("template_id", "version_id", "version", "content_hash")}
        for item in result["items"]
    ]
    view["next_cursor"] = result["next_cursor"]
    text = tr("title", view["language"])
    if not result["items"]:
        text += "\n\n" + tr("empty", view["language"])
    rows = [
        [InlineKeyboardButton(
            text=("⏸ " if not item["active"] else "") + item["display_title"][:74] + f' · v{item["version"]}',
            callback_data=cb(view, "open", index),
        )]
        for index, item in enumerate(result["items"])
    ]
    if result["next_cursor"] is not None:
        rows.append([button(view, "next", "next")])
    rows.append([button(view, "drafts", "drafts")])
    from handlers.construction.construction_template_drafts import recovery_rows
    rows.extend(recovery_rows(view, await state.get_data()))
    from handlers.construction.construction_template_draft_header import recovery_rows as header_recovery
    rows.extend(header_recovery(view, await state.get_data()))
    from handlers.construction.construction_template_publish import recovery_rows as publication_recovery
    rows.extend(publication_recovery(view, await state.get_data()))
    await show(callback, state, saved, view, text, rows + back_rows(view))


async def draft_listing(callback, state, saved, view, api, *, after_version_id=None):
    result = await api.list_drafts(after_version_id=after_version_id, **binding(view))
    view = fresh(view, result, "drafts")
    view["choices"] = [
        {name: item[name] for name in ("template_id", "version_id")}
        for item in result["items"]
    ]
    view["next_after_version_id"] = result["next_after_version_id"]
    text = tr("drafts", view["language"])
    if not result["items"]:
        text += "\n\n" + tr("drafts_empty", view["language"])
    rows = [
        [InlineKeyboardButton(
            text=f'{item["title"][:74]} · v{item["version"]}',
            callback_data=cb(view, "draftpick", index),
        )]
        for index, item in enumerate(result["items"])
    ]
    if view["next_after_version_id"] is not None:
        rows.append([button(view, "next", "draftnext")])
    from handlers.construction.construction_template_create import creation_rows
    rows.extend(creation_rows(view, await state.get_data()))
    await show(callback, state, saved, view, text, rows + back_rows(view))


async def card(callback, state, saved, view, api, choice):
    result = await api.get_template(
        version_id=UUID(choice["version_id"]), **binding(view),
    )
    item = result["item"]
    if any(item[name] != choice[name] for name in choice):
        raise problem(409, "SOURCE_CONTEXT_CHANGED")
    view = fresh(view, result, "card")
    view["choice"] = deepcopy(choice)
    language = view["language"]
    text = template_heading(item, language)
    text += (
        "\n\n" + tr("active" if item["active"] else "inactive", language)
        + "\n" + tr("version", language) + ": " + str(item["version"])
        + "\n" + tr("sections", language) + ": " + str(item["section_count"])
        + "\n" + tr("questions", language) + ": " + str(item["question_count"])
    )
    from handlers.construction.construction_template_drafts import (
        attach_navigation, draft_card_rows,
    )
    data = await state.get_data()
    view = attach_navigation(view, item, data)
    from handlers.construction.construction_template_draft_header import recovery_rows as header_recovery
    from handlers.construction.construction_template_publish import recovery_rows as publication_recovery
    await show(callback, state, saved, view, text, [
        *draft_card_rows(view, data),
        *header_recovery(view, data),
        *publication_recovery(view, data),
        [button(view, "published_structure", "pubstruct")],
        [button(view, "refresh_version", "refresh")],
        *back_rows(view),
    ])


PUBLISHED_PAGE_SIZE = 6
PUBLISHED_OPTION_PAGE_SIZE = 10
PUBLISHED_TEXT_LIMIT = 3500


def published_option_lines(options, labels, *, start=0):
    return [
        f"   {position}. {escape(labels[option['label_key']])}"
        for position, option in enumerate(options, start + 1)
    ]


def published_text_length(lines):
    return len("\n".join(lines).encode("utf-16-le")) // 2



async def published_structure(callback, state, saved, view, api, action, index):
    phase = view["phase"]
    option_question = None
    option_page = 0
    binding_question = None
    binding_cursor = None
    if action == "pubstruct":
        if phase != "card":
            return
        section_index, page = None, 0
    elif action == "pubsection":
        if phase != "published_sections" or index not in view["published_indices"]:
            return
        section_index, page = index, 0
    elif action == "pubsections":
        if phase != "published_questions":
            return
        section_index, page = None, view["published_section_page"]
    elif action == "pubpage":
        if phase not in ("published_sections", "published_questions"):
            return
        section_index, page = view["published_section"], index
    elif action == "puboptions":
        if phase != "published_questions" or index not in view.get("published_option_indices", ()):
            return
        section_index, page = view["published_section"], view["published_question_page"]
        option_question = index
    elif action == "puboptpage":
        if phase != "published_options":
            return
        section_index, page = view["published_section"], view["published_question_page"]
        option_question, option_page = view["published_option_question"], index
    elif action == "pubbind":
        if phase != "published_questions" or index not in view.get("published_binding_indices", ()):
            return
        section_index, page = view["published_section"], view["published_question_page"]
        binding_question = page * PUBLISHED_PAGE_SIZE + index
    elif action == "pubbindnext":
        if phase != "published_binding" or not view.get("published_binding_cursor"):
            return
        section_index, page = view["published_section"], view["published_question_page"]
        binding_question = view["published_binding_question"]
        binding_cursor = view["published_binding_cursor"]
    elif action == "pubquestions":
        if phase not in ("published_options", "published_binding"):
            return
        section_index, page = view["published_section"], view["published_question_page"]
    else:
        return

    choice = view["choice"]
    result = await api.get_template(
        version_id=UUID(choice["version_id"]), include_structure=True, **binding(view),
    )
    item = result["item"]
    if any(item[name] != value for name, value in choice.items()):
        raise problem(409, "SOURCE_CONTEXT_CHANGED")
    definition = item["definition"]
    source = item["source_language"]
    labels = definition["labels"][source]
    sections = definition["sections"]
    language = result["language"]
    next_view = {
        **fresh(view, result, "published_sections" if section_index is None else "published_questions"),
        "choice": deepcopy(choice), "published_section": section_index,
        "published_section_page": page if section_index is None else view["published_section_page"],
    }
    lines = [
        escape(item["title"]),
        tr("version", language) + " · " + str(item["version"]),
        structure_tr("original_language", language) + " · " + source,
    ]
    rows = []
    if section_index is None:
        entries = sections
        lines.extend(("", tr("sections", language)))
    else:
        section = sections[section_index]
        entries = section["questions"]
        lines.extend(("", escape(labels[section["label_key"]]), tr("questions", language)))

    if binding_question is not None:
        if not 0 <= binding_question < len(entries):
            return
        question = entries[binding_question]
        if question.get("work_type_source") not in ("MASTER", "ORGANIZATION"):
            return
        resolved = await api.published_work_binding(
            question, expected_language=language, cursor=binding_cursor, **binding(view),
        )
        next_view.update(
            phase="published_binding", published_question_page=page,
            published_binding_question=binding_question,
            published_binding_cursor=resolved["next_cursor"],
        )
        lines.extend((
            "", f"{binding_question + 1}. {escape(labels[question['label_key']])}",
            binding_text(question, language).strip(),
        ))
        if resolved["label"] is not None:
            lines.append(escape(resolved["label"]))
        elif resolved["next_cursor"] is not None:
            lines.append(structure_tr("binding_partial", language))
            rows.append([InlineKeyboardButton(
                text=structure_tr("binding_continue", language),
                callback_data=cb(next_view, "pubbindnext"),
            )])
        else:
            key = "pinned_missing" if question["work_type_version_policy"] == "PINNED" else "binding_unavailable"
            lines.append(structure_tr(key, language))
        rows.append([InlineKeyboardButton(
            text=structure_tr("back_questions", language), callback_data=cb(next_view, "pubquestions"),
        )])
        rows.append([button(next_view, "published_card", "pubcard")])
        await show(callback, state, saved, next_view, "\n".join(lines), rows + back_rows(next_view))
        return

    if option_question is not None:
        if not 0 <= option_question < len(entries):
            return
        question = entries[option_question]
        options = question["options"]
        start = option_page * PUBLISHED_OPTION_PAGE_SIZE
        if not 0 <= start < len(options):
            return
        stop = min(start + PUBLISHED_OPTION_PAGE_SIZE, len(options))
        pages = (len(options) + PUBLISHED_OPTION_PAGE_SIZE - 1) // PUBLISHED_OPTION_PAGE_SIZE
        next_view.update(
            phase="published_options", published_option_question=option_question,
            published_question_page=page,
        )
        lines.extend((
            "", escape(labels[question["label_key"]]),
            structure_tr("options", language) + " · " + str(len(options)),
            f"{option_page + 1}/{pages}",
        ))
        lines.extend(published_option_lines(options[start:stop], labels, start=start))
        paging = []
        if option_page:
            paging.append(InlineKeyboardButton(
                text=page_tr("previous", language),
                callback_data=cb(next_view, "puboptpage", option_page - 1),
            ))
        if stop < len(options):
            paging.append(InlineKeyboardButton(
                text=page_tr("next", language),
                callback_data=cb(next_view, "puboptpage", option_page + 1),
            ))
        if paging:
            rows.append(paging)
        rows.append([InlineKeyboardButton(
            text=structure_tr("back_questions", language), callback_data=cb(next_view, "pubquestions"),
        )])
        rows.append([button(next_view, "published_card", "pubcard")])
        await show(callback, state, saved, next_view, "\n".join(lines), rows + back_rows(next_view))
        return

    start = page * PUBLISHED_PAGE_SIZE
    if not 0 <= start < len(entries):
        return
    stop = min(start + PUBLISHED_PAGE_SIZE, len(entries))
    pages = (len(entries) + PUBLISHED_PAGE_SIZE - 1) // PUBLISHED_PAGE_SIZE
    lines.append(f"{page + 1}/{pages}")
    if section_index is None:
        next_view["published_indices"] = list(range(start, stop))
        for pos in range(start, stop):
            section = sections[pos]
            title = labels[section["label_key"]]
            prefix = "⏸ " if not section["active"] else ""
            rows.append([InlineKeyboardButton(
                text=f"{prefix}{pos + 1}. {title[:80]}",
                callback_data=cb(next_view, "pubsection", pos),
            )])
    else:
        next_view["published_question_page"] = page
        next_view["published_option_indices"] = []
        next_view["published_binding_indices"] = []
        option_blocks = []
        for pos in range(start, stop):
            question = entries[pos]
            title = escape(labels[question["label_key"]])
            prefix = "⏸ " if not question["active"] else ""
            lines.extend(("", f"{prefix}{pos + 1}. {title}"))
            lines.append(structure_tr(question["question_type"], language))
            lines.append(
                structure_tr("required", language) + " · "
                + structure_tr("yes" if question["required"] else "no", language)
            )
            if question.get("work_type_source"):
                local_index = pos - start
                next_view["published_binding_indices"].append(local_index)
                source = structure_tr("binding_" + question["work_type_source"], language)
                policy = "binding_PINNED" if question["work_type_version_policy"] == "PINNED" else "binding_current"
                label = f"{pos + 1}. {source} · {structure_tr(policy, language)}"
                rows.append([InlineKeyboardButton(
                    text=label, callback_data=cb(next_view, "pubbind", local_index),
                )])
            if question["show_if"] is not None:
                lines.append(structure_tr("condition", language))
            if question["options"]:
                lines.append(structure_tr("options", language) + " · " + str(len(question["options"])))
                option_blocks.append((len(lines), pos, published_option_lines(question["options"], labels)))
            details = question_detail_text(question, language)
            if details:
                lines.append(details.strip())

        # Reserve space for all question headings before adding any option names.
        size = published_text_length(lines)
        inline = []
        for position, pos, names in option_blocks:
            extra = published_text_length(names) + 1
            if size + extra <= PUBLISHED_TEXT_LIMIT:
                inline.append((position, names))
                size += extra
            else:
                next_view["published_option_indices"].append(pos)
                rows.append([InlineKeyboardButton(
                    text=f"{pos + 1}. {structure_tr('rule_option', language)}",
                    callback_data=cb(next_view, "puboptions", pos),
                )])
        for position, names in reversed(inline):
            lines[position:position] = names

    paging = []
    if page:
        paging.append(InlineKeyboardButton(
            text=page_tr("previous", language), callback_data=cb(next_view, "pubpage", page - 1),
        ))
    if stop < len(entries):
        paging.append(InlineKeyboardButton(
            text=page_tr("next", language), callback_data=cb(next_view, "pubpage", page + 1),
        ))
    if paging:
        rows.append(paging)
    if section_index is not None:
        rows.append([button(next_view, "sections", "pubsections")])
    rows.append([button(next_view, "published_card", "pubcard")])
    await show(callback, state, saved, next_view, "\n".join(lines), rows + back_rows(next_view))


async def open_templates(callback, state, source, parent, service):
    if not shell.unchanged(await state.get_data(), source):
        return
    await listing(
        callback, state, snapshot(await state.get_data()),
        parent, OrganizationTemplatesBotApi(service),
    )


@router.callback_query(F.data.startswith("OTC:"))
async def templates_callback(callback, state, bot=None, event_update=None):
    if not private(callback):
        await callback.answer(show_alert=True)
        return
    await callback.answer()
    async with lock_for(bot, callback.from_user.id):
        if await state.get_state() is not None:
            return
        data = await state.get_data()
        view = deepcopy(data.get(VIEW))
        parts = callback.data.split(":")
        if (
            len(parts) not in (3, 4)
            or not shell.bound(data, view, callback.from_user.id, callback.message.message_id)
            or view.get("nonce") != parts[2]
            or view.get("phase") == "sending"
        ):
            return
        action, index = parts[1], None
        if action in ("open", "draftpick", "str_section", "str_question", "rule_field", "detail_field", "wb_pick", "pubbind"):
            if len(parts) != 4 or parts[3] not in {str(n) for n in range(6)}:
                return
            index = int(parts[3])
        elif action == "rule_page":
            if (
                len(parts) != 4 or not parts[3].isascii() or not parts[3].isdecimal()
                or len(parts[3]) > 6 or str(int(parts[3])) != parts[3]
            ):
                return
            index = int(parts[3])
        elif action == "ownlang":
            if len(parts) != 4 or parts[3] not in {str(n) for n in range(len(SOURCE_LANGUAGES))}:
                return
            index = int(parts[3])
        elif action in ("puboptions", "puboptpage", "pubsection", "pubpage", "setting_open", "setting_pick", "opt_page", "opt_pick", "str_sp", "str_qp", "sec_page", "sec_phase", "q_type", "q_review_page", "q_detail",
                        "q_unit_page", "q_unit", "cond_src", "cond_sp", "cond_value", "cond_vp", "str_bound"):
            if (
                len(parts) != 4 or not parts[3].isascii()
                or not parts[3].isdecimal() or len(parts[3]) > 3
                or str(int(parts[3])) != parts[3] or int(parts[3]) >= 334
            ):
                return
            index = int(parts[3])
        elif len(parts) != 3 or action not in ("list", "next", "refresh", "drafts", "draftnext", "pubstruct", "pubsections", "pubcard", "pubquestions", "pubbindnext") + DRAFT_ACTIONS + HEADER_ACTIONS + STRUCTURE_ACTIONS + PUBLISH_ACTIONS + INITIAL_ACTIONS:
            return
        if action in ("open", "next") and view.get("phase") != "list":
            return
        if action in ("draftpick", "draftnext") and view.get("phase") != "drafts":
            return
        if action == "refresh" and view.get("phase") != "card":
            return
        saved = snapshot(data)
        try:
            if action in INITIAL_ACTIONS:
                await handle_initial_action(
                    callback, state, saved, view, action, index, bot=bot, event_update=event_update,
                )
                return
            if action in PUBLISH_ACTIONS:
                from handlers.construction.construction_template_publish import handle_publication_action
                await handle_publication_action(
                    callback, state, saved, view, action,
                    bot=bot, event_update=event_update,
                )
                return
            if action in STRUCTURE_ACTIONS:
                from handlers.construction.construction_template_draft_structure import handle_structure_action
                await handle_structure_action(
                    callback, state, saved, view, action, index,
                    bot=bot, event_update=event_update,
                )
                return
            if action in HEADER_ACTIONS:
                from handlers.construction.construction_template_draft_header import handle_header_action
                await handle_header_action(
                    callback, state, saved, view, action,
                    bot=bot, event_update=event_update,
                )
                return
            if action in DRAFT_ACTIONS:
                from handlers.construction.construction_template_drafts import handle_draft_action
                await handle_draft_action(
                    callback, state, saved, view, action,
                    bot=bot, event_update=event_update,
                )
                return
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                api = OrganizationTemplatesBotApi(service)
                if action in (
                    "pubstruct", "pubsection", "pubpage", "pubsections",
                    "puboptions", "puboptpage", "pubquestions", "pubbind", "pubbindnext",
                ):
                    await published_structure(callback, state, saved, view, api, action, index)
                elif action == "pubcard":
                    if view["phase"] in ("published_sections", "published_questions", "published_options", "published_binding"):
                        await card(callback, state, saved, view, api, deepcopy(view["choice"]))
                elif action == "drafts":
                    await draft_listing(callback, state, saved, view, api)
                elif action == "draftnext":
                    position = view.get("next_after_version_id")
                    if position is not None:
                        await draft_listing(
                            callback, state, saved, view, api, after_version_id=UUID(position),
                        )
                elif action == "draftpick":
                    choices = view.get("choices", [])
                    if index >= len(choices):
                        return
                    from handlers.construction.construction_template_drafts import (
                        TemplateDraftBotApi, open_draft,
                    )
                    selected = {**view, "known_draft": deepcopy(choices[index])}
                    await open_draft(
                        callback, state, saved, selected, TemplateDraftBotApi(service),
                        refresh=False,
                    )
                elif action == "open":
                    choices = view.get("choices", [])
                    if index >= len(choices):
                        return
                    choice = deepcopy(choices[index])
                    await card(callback, state, saved, view, api, choice)
                elif action == "refresh":
                    await card(callback, state, saved, view, api, deepcopy(view["choice"]))
                elif action == "next":
                    if view.get("next_cursor") is not None:
                        await listing(callback, state, saved, view, api, view["next_cursor"])
                else:
                    await listing(callback, state, saved, view, api)
        except Exception as error:
            logger.warning(
                "construction_bot_organization_templates_failed error_type=%s status=%s code=%s",
                type(error).__name__, getattr(error, "status_code", None),
                getattr(error, "code", None),
            )
            view = {
                key: view[key] for key in (
                    "telegram_user_id", "tenant_id", "actor_user_id", "language", "menu_id",
                )
            }
            view.update(phase="blocked", nonce=uuid4().hex)
            notice = "denied" if getattr(error, "status_code", None) in (401, 403, 404) else "unavailable"
            await show(callback, state, saved, view,
                       tr(notice, view["language"]), back_rows(view))


# CON_STAGE2_DRAFT_HEADER_INPUT_V1
from handlers.construction.construction_template_draft_header import HeaderInput, header_message
router.message.register(header_message, HeaderInput())
from handlers.construction.construction_template_create import (
    InitialTemplateTitle, SOURCE_LANGUAGES, handle_initial_action, initial_title_message,
)
router.message.register(initial_title_message, InitialTemplateTitle())


async def draft_section_name_filter(message, state):
    from handlers.construction.construction_template_draft_section import section_name_input
    return await section_name_input(message, state)


async def draft_section_name_message(message, state, bot=None, event_update=None):
    from handlers.construction.construction_template_draft_section import section_name_message
    await section_name_message(message, state, bot=bot, event_update=event_update)


router.message.register(draft_section_name_message, draft_section_name_filter)


async def draft_question_filter(message, state):
    from handlers.construction.construction_template_draft_question import question_input
    return await question_input(message, state)


async def draft_question_message(message, state, bot=None, event_update=None):
    from handlers.construction.construction_template_draft_question import question_message
    await question_message(message, state, bot=bot, event_update=event_update)


router.message.register(draft_question_message, draft_question_filter)


async def draft_rule_filter(message, state):
    from handlers.construction.construction_template_draft_rules import rule_input
    return await rule_input(message, state)


async def draft_rule_message(message, state, bot=None):
    from handlers.construction.construction_template_draft_rules import rule_message
    await rule_message(message, state, bot=bot)


router.message.register(draft_rule_message, draft_rule_filter)





# CON_031_TELEGRAM_SERVER_DRAFT_LIST_V1

# CON_031_TELEGRAM_CREATE_TEMPLATE_V1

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
