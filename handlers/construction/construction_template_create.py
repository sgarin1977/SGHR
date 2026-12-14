"""Create an organization template through the keyed Platform API."""
from copy import deepcopy
from html import escape
from uuid import uuid4

from aiogram.filters import BaseFilter
from aiogram.types import InlineKeyboardButton

from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_drafts as drafts
from handlers.construction.construction_lead_create import lock_for, private
from handlers.construction.construction_template_draft_header import show
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_template_draft_bot_api import TemplateDraftBotApi
from services.construction.construction_template_draft_header_bot_api import text_value
from ui.construction_template_draft_header import tr as header_tr
from ui.platform_organization_create import LANGUAGE_NAMES, language_name

SOURCE_LANGUAGES = tuple(LANGUAGE_NAMES)


def back(view):
    return [cards.button(view, "drafts", "drafts")]


def creation_rows(view, data):
    pending = drafts.state_map(data, cards.INITIAL_PENDING).get(drafts.slot(view))
    if pending:
        return [[drafts.button(view, "retry", "ownretry")]]
    return [[cards.button(view, "create_template", "ownnew")]]


async def choose_language(callback, state, saved, view):
    view = cards.fresh(view, view, "own_language")
    buttons = [
        InlineKeyboardButton(text=language_name(code), callback_data=cards.cb(view, "ownlang", index))
        for index, code in enumerate(SOURCE_LANGUAGES)
    ]
    rows = [buttons[start:start + 2] for start in range(0, len(buttons), 2)]
    await cards.show(callback, state, saved, view,
                     header_tr("original_language", view["language"]), rows + [back(view)])


async def ask_title(callback, state, saved, view, source_language):
    view = {**cards.fresh(view, view, "own_title"), "source_language": source_language}
    text = cards.tr("create_template", view["language"]) + "\n\n" + language_name(source_language)
    text += "\n\n" + cards.tr("enter_template_title", view["language"])
    await cards.show(callback, state, saved, view, text, [back(view)])


class InitialTemplateTitle(BaseFilter):
    async def __call__(self, message, state):
        if (
            not private(message) or not isinstance(getattr(message, "text", None), str)
            or message.text.startswith("/") or await state.get_state() is not None
        ):
            return False
        data = await state.get_data()
        view = data.get(cards.VIEW)
        return (
            cards.shell.bound(data, view, message.from_user.id, data.get("last_menu_message_id"))
            and view.get("phase") == "own_title"
        )


async def initial_title_message(message, state, bot=None):
    async with lock_for(bot, message.from_user.id):
        if not await InitialTemplateTitle()(message, state):
            return
        data = await state.get_data()
        view, saved = data[cards.VIEW], cards.snapshot(data)
        try:
            title = text_value("title", message.text)
        except ValueError:
            await message.answer(cards.tr("enter_template_title", view["language"]))
            return
        source = view["source_language"]
        view = {**cards.fresh(view, view, "own_review"), "source_language": source, "title": title}
        text = cards.tr("create_template", view["language"]) + "\n\n" + escape(title)
        text += "\n" + language_name(source)
        await show(message, state, saved, view, text, [
            [drafts.button(view, "confirm", "ownsave")], back(view),
        ])


async def submit(callback, state, saved, view, *, retry, bot, event_update):
    data = await state.get_data()
    if not cards.same(data, saved):
        return
    operations = drafts.state_map(data, cards.INITIAL_PENDING)
    slot = drafts.slot(view)
    operation = operations.get(slot)
    if retry:
        if not isinstance(operation, dict):
            return
    else:
        if view["phase"] != "own_review" or operation is not None:
            return
        key = uuid4().hex
        operation = {
            "code": "TEMPLATE_" + key.upper(), "source_language": view["source_language"],
            "title": view["title"], "description": None, "key": key,
        }
        operations[slot] = deepcopy(operation)

    sending = cards.fresh(view, view, "sending")
    await state.update_data(**{cards.VIEW: sending, cards.INITIAL_PENDING: operations})
    saved = {**saved, cards.VIEW: deepcopy(sending), cards.INITIAL_PENDING: deepcopy(operations)}
    if not cards.same(await state.get_data(), saved):
        return

    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
            result = await TemplateDraftBotApi(service).create_initial_template(
                request=deepcopy(operation), **cards.binding(view),
            )
    except Exception as error:
        cards.logger.warning(
            "construction_bot_initial_template_failed error_type=%s status=%s code=%s",
            type(error).__name__, getattr(error, "status_code", None), getattr(error, "code", None),
        )
        if not cards.same(await state.get_data(), saved):
            return
        definite = (
            getattr(error, "status_code", None) in (400, 422)
            or getattr(error, "code", None) == "TEMPLATE_VERSION_CONFLICT"
        )
        view = cards.fresh(view, view, "own_error" if definite else "own_pending")
        if definite:
            operations.pop(slot, None)
            await state.update_data(**{cards.INITIAL_PENDING: operations})
            saved = {**saved, cards.INITIAL_PENDING: deepcopy(operations)}
        text = (cards.tr("create_template_failed", view["language"]) if definite
                else drafts.tr("pending", view["language"]))
        rows = [back(view)]
        if not definite:
            rows.insert(0, [drafts.button(view, "retry", "ownretry")])
        await cards.show(callback, state, saved, view, text, rows)
        return

    if not cards.same(await state.get_data(), saved):
        return
    operations.pop(slot, None)
    await state.update_data(**{cards.INITIAL_PENDING: operations})
    saved = {**saved, cards.INITIAL_PENDING: deepcopy(operations)}
    item = result["item"]
    view = {
        **cards.fresh(view, result, "draft_created"),
        "known_draft": {name: item[name] for name in ("template_id", "version_id")},
    }
    await cards.show(callback, state, saved, view, drafts.tr("created", view["language"]), [
        [drafts.button(view, "open_created", "draftopen")], back(view),
    ])


async def handle_initial_action(callback, state, saved, view, action, index, *, bot, event_update):
    if action == "ownnew" and view["phase"] == "drafts":
        if not drafts.state_map(await state.get_data(), cards.INITIAL_PENDING).get(drafts.slot(view)):
            await choose_language(callback, state, saved, view)
    elif action == "ownlang" and view["phase"] == "own_language":
        await ask_title(callback, state, saved, view, SOURCE_LANGUAGES[index])
    elif action in ("ownsave", "ownretry"):
        await submit(
            callback, state, saved, view, retry=action == "ownretry",
            bot=bot, event_update=event_update,
        )

# CON_031_TELEGRAM_CREATE_TEMPLATE_V1
