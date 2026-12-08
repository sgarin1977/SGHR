"""Select a price book from the current authorized Telegram project card."""
from copy import deepcopy
from html import escape
from uuid import UUID, uuid4

from aiogram import F, Router

from handlers.construction import construction_project_adjustments as project
from handlers.construction import construction_project_areas as areas
from handlers.construction.construction_lead_create import lock_for, private
from handlers.construction.construction_project_menu_recovery import answer_expired_project_menu
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_project_price_book_bot_api import ProjectPriceBookBotApi
from services.construction.construction_work_catalog_bot_api import WorkCatalogBotApi
from ui.construction_project_price_book import book_label, tr

router = Router(name="construction_project_price_book")
PREFIX = "PPB:"
VIEW = "construction_project_price_book_view"
KEYS = (*project.KEYS, VIEW)


def snapshot(data):
    return {key: deepcopy(data.get(key)) for key in KEYS}


def button(view, label, action):
    return areas.button(label, f"{PREFIX}{action}:{view['nonce']}")


async def navigation_middleware(handler, event, data):
    state = data.get("state")
    if state is not None and private(event) and not (event.data or "").startswith(PREFIX):
        if (await state.get_data()).get(VIEW):
            await state.update_data(**{VIEW: {}})
    return await handler(event, data)


async def show(callback, state, saved, parent, view, text, rows):
    if snapshot(await state.get_data()) != saved:
        return
    rows.append([areas.button(tr("project", view["language"]), parent["back"])])
    await areas.show(callback, state, text, rows, selected=parent, view=view, view_key=VIEW)


async def options(callback, state, saved, parent, view, api, catalog, *, manual=False, cursor=None):
    scope = project.binding(view)
    result = await api.read(recommendations=not manual, **scope)
    language = result["language"]
    selected_id = result["selected_book_id"]
    items = []
    next_cursor = None
    if manual:
        if result["can_select"] is not True:
            raise ConstructionApiClientError(status_code=403, code="permission_required")
        page = await catalog.list_books(cursor=cursor, active_only=True, **catalog_binding(scope))
        items = [item for item in page["items"] if result["currency"] in (None, item["currency"])]
        next_cursor = page["next_cursor"]
    else:
        items = result["recommendations"]["items"]

    current = next((item for item in items if item["id"] == selected_id), None)
    if current is None and selected_id is not None:
        try:
            current = (await catalog.get_book(book_id=UUID(selected_id), **catalog_binding(scope)))["item"]
        except ConstructionApiClientError:
            pass
    current_label = book_label(current, language, limit=300) if current is not None else tr(
        "selected" if selected_id is not None else "unset", language,
    )
    view = {
        **parent, "menu_id": view["menu_id"], "nonce": uuid4().hex, "language": language,
        "phase": "manual" if manual else "list", "name": result["project_name"],
        "expected_row_version": result["row_version"], "can_select": result["can_select"],
        "items": items, "next_cursor": next_cursor,
    }
    lines = [
        tr("title", language), escape(result["project_name"][:160]), "",
        tr("current", language) + " " + escape(current_label), "",
        tr("manual" if manual else "recommended", language),
    ]
    rows = []
    for index, item in enumerate(items):
        label = book_label(item, language)
        if item["id"] == selected_id:
            label = "✓ " + label
        if view["can_select"]:
            rows.append([button(view, label, f"pick{index}")])
        else:
            lines.append(escape(label))
    if not items:
        lines.append(tr("empty_page" if manual else "no_recommendations", language))
    if next_cursor is not None:
        rows.append([button(view, tr("next", language), "next")])
    if view["can_select"] and not manual:
        rows.append([button(view, tr("manual", language), "manual")])
    if manual:
        rows.append([button(view, tr("recommended", language), "list")])
    await show(callback, state, saved, parent, view, "\n".join(lines), rows)


def catalog_binding(scope):
    return {name: scope[name] for name in ("telegram_user_id", "tenant_id", "expected_user_id")}


def parse_action(data, callback):
    parts = callback.data.split(":")
    if len(parts) != 3:
        return None, None, None
    _, action, token = parts
    sender, menu = callback.from_user.id, callback.message.message_id
    if action == "open":
        parents = [
            parent for key in (areas.PROJECT, areas.FORM, areas.CATALOG)
            if (parent := areas.binding(data, key=key, token=token, sender=sender, menu=menu)) is not None
        ]
        if len(parents) == 1:
            parent = parents[0]
            return {**parent, "menu_id": menu, "language": callback.from_user.language_code or "ru"}, parent, "list"
        return None, None, None
    view = data.get(VIEW)
    parent = project.selected(data, view, sender, menu)
    if parent is None or view.get("nonce") != token:
        return None, None, None
    return view, parent, action


async def review(callback, state, saved, parent, view, item):
    language = view["language"]
    view = {**view, "phase": "review", "nonce": uuid4().hex, "candidate": item}
    lines = [tr("title", language), escape(view["name"][:160]), "", escape(book_label(item, language, limit=300))]
    if "valid_from" in item:
        lines.append(item["valid_from"] + " — " + item["valid_until"])
    lines.extend(("", tr("review", language)))
    rows = [[button(view, tr("save", language), "save")], [button(view, tr("cancel", language), "list")]]
    await show(callback, state, saved, parent, view, "\n".join(lines), rows)


@router.callback_query(F.data.startswith(PREFIX))
async def price_book_callback(callback, state, bot=None, event_update=None):
    if not private(callback):
        await callback.answer(show_alert=True)
        return
    await callback.answer()
    async with lock_for(bot, callback.from_user.id):
        if await state.get_state() is not None:
            return
        data = await state.get_data()
        view, parent, action = parse_action(data, callback)
        if view is None:
            await answer_expired_project_menu(callback)
            return
        saved = snapshot(data)
        try:
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                api, catalog = ProjectPriceBookBotApi(service), WorkCatalogBotApi(service)
                phase = view.get("phase")
                if action == "list":
                    await options(callback, state, saved, parent, view, api, catalog)
                elif action == "manual" and phase == "list" and view.get("can_select") is True:
                    await options(callback, state, saved, parent, view, api, catalog, manual=True)
                elif action == "next" and phase == "manual" and view.get("next_cursor"):
                    await options(callback, state, saved, parent, view, api, catalog, manual=True, cursor=view["next_cursor"])
                elif phase in ("list", "manual") and view.get("can_select") is True and action.startswith("pick"):
                    for index, item in enumerate(view["items"]):
                        if action == f"pick{index}":
                            await review(callback, state, saved, parent, view, item)
                            break
                elif action == "save" and phase == "review" and view.get("can_select") is True:
                    if snapshot(await state.get_data()) != saved:
                        return
                    item = view["candidate"]
                    await api.select(
                        price_book_id=UUID(item["id"]), expected_row_version=view["expected_row_version"],
                        **project.binding(view),
                    )
                    language = view["language"]
                    done = {**view, "phase": "done", "nonce": uuid4().hex}
                    text = tr("saved", language) + "\n" + escape(book_label(item, language, limit=300))
                    await show(callback, state, saved, parent, done, text, [
                        [button(done, tr("title", language), "list")],
                    ])
        except ConstructionApiClientError as error:
            language = view["language"]
            blocked = {**view, "phase": "blocked", "nonce": uuid4().hex}
            notice = "conflict" if error.status_code == 409 else "unavailable"
            await show(callback, state, saved, parent, blocked, tr(notice, language), [
                [button(blocked, tr("refresh", language), "list")],
            ])
