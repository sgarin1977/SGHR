"""Manage base commercial mappings from an exact published work-type card."""
from copy import deepcopy
from html import escape
from uuid import UUID, uuid4

from handlers.construction import construction_work_catalog as catalog
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_work_catalog_bot_api import PAGE_SIZE
from api.routes.construction_work_type_commercial_mappings import CommercialMappingCreateRequest
from services.construction.construction_work_type_commercial_mapping_bot_api import prepare_mapping_patch
from ui.construction_work_catalog import tr


def valid_scope(view):
    return view.get("mapping_source") is not None and view["phase"].startswith("mapping_")


def fresh(view, phase):
    return {**view, "phase": phase, "nonce": uuid4().hex}


def button(view, key, action):
    return catalog.shell.button(tr(key, view["language"]), catalog.cb(view, action))


def back_rows(view):
    return [[button(view, "map_to_type", "map_back")], *catalog.navigation_rows(view)]


def mapping_slot(view):
    return catalog.slot(view) + ":" + view["mapping_source"]["version_id"]


def selectors(view):
    source = view["mapping_source"]
    return {"source": source["source"], "version_id": UUID(source["version_id"])}


def heading(view):
    source = view["mapping_source"]
    return tr("map_title", view["language"]) + "\n\n" + escape(source["label"]) + f" · v{source['version']}"


def period(item, language):
    return " · ".join(
        tr("map_" + field, language) + " " + escape(item[field] or tr("map_without_limit", language))
        for field in ("valid_from", "valid_until")
    )


async def listing(event, state, saved, view, api, *, after_id=None):
    view = {**fresh(view, "mapping_list"), "mapping_editing": False}
    if (saved.get(catalog.MAPPING_PENDING) or {}).get(mapping_slot(view)) is not None:
        await catalog.show(event, state, saved, view, tr("pending", view["language"]), [
            [button(view, "map_retry", "map_retry")], *back_rows(view),
        ])
        return
    page = await api.list_mappings(after_id=after_id, **selectors(view), **catalog.binding(view))
    language = page["language"]
    view.update(language=language, mapping_ids=[item["id"] for item in page["items"]],
                mapping_next=page["next_after_id"])
    rows = []
    for index, item in enumerate(page["items"]):
        title = item["target_name"] or tr("map_target_missing", language)
        status = tr("active" if item["active"] else "inactive", language)
        rows.append([catalog.shell.button(f"{title[:65]} · {status}", catalog.cb(view, f"map_read{index}"))])
    text = heading(view)
    if not rows:
        text += "\n\n" + tr("map_empty", language)
    rows.append([button(view, "map_create", "map_create")])
    if page["next_after_id"] is not None:
        rows.append([button(view, "next", "map_next")])
    if after_id is not None:
        rows.append([button(view, "first", "map_open")])
    await catalog.show(event, state, saved, view, text, rows + back_rows(view))


async def detail(event, state, saved, view, api, mapping_id):
    result = await api.read_mapping(mapping_id=mapping_id, **selectors(view), **catalog.binding(view))
    item, language = result["item"], result["language"]
    view = {**fresh(view, "mapping_card"), "language": language, "mapping_item": item}
    text = heading(view) + "\n\n" + escape(item["target_name"] or tr("map_target_missing", language))
    text += "\n" + tr("active" if item["active"] else "inactive", language)
    text += "\n" + period(item, language)
    await catalog.show(event, state, saved, view, text, [
        [button(view, "map_edit_target", "map_edit_target")],
        [button(view, "map_disable" if item["active"] else "map_enable", "map_toggle")],
        [button(view, "map_edit_valid_from", "map_valid_from")],
        [button(view, "map_edit_valid_until", "map_valid_until")],
        [button(view, "map_title", "map_open")], *back_rows(view),
    ])


async def target_list(event, state, saved, view, api, *, cursor=None):
    result = await api.list_items(cursor=cursor, **catalog.binding(view))
    view = {**fresh(view, "mapping_targets"), "language": result["language"],
            "mapping_targets": result["items"], "mapping_target_cursor": result["next_cursor"]}
    rows = [
        [catalog.shell.button(item["name"][:85], catalog.cb(view, f"map_target{index}"))]
        for index, item in enumerate(result["items"])
    ]
    if result["next_cursor"] is not None:
        rows.append([button(view, "next", "map_targets_next")])
    if cursor is not None:
        rows.append([button(view, "first", "map_create")])
    await catalog.show(event, state, saved, view, heading(view) + "\n\n" + tr("map_choose_target", view["language"]), [
        *rows, [button(view, "map_title", "map_open")], *back_rows(view),
    ])


async def date_form(event, state, saved, view, field):
    creating = view["phase"] == "mapping_review"
    item = view["mapping_body"] if creating else view["mapping_item"]
    language = view["language"]
    view = {**fresh(view, "mapping_date"), "mapping_date_field": field, "mapping_new_date": creating}
    value = item[field] or tr("map_without_limit", language)
    text = heading(view) + "\n\n" + tr("map_" + field, language) + " · " + escape(value)
    text += "\n\n" + tr("map_date_prompt", language)
    rows = [[button(view, "map_clear_date", "map_clear_date")]] if item[field] is not None else []
    back = button(view, "previous", "map_new_review") if creating else button(view, "map_to_mapping", "map_current")
    await catalog.show(event, state, saved, view, text, [*rows, [back], *back_rows(view)])


async def review_create(event, state, saved, view, body):
    language = view["language"]
    try:
        body = CommercialMappingCreateRequest.model_validate(body).model_dump(mode="json")
    except ValueError:
        await event.answer(tr("map_invalid_period", language))
        return
    view = {**fresh(view, "mapping_review"), "mapping_body": body, "mapping_editing": False}
    text = heading(view) + "\n\n" + escape(view["mapping_target"]["name"])
    text += "\n" + tr("active" if body["active"] else "inactive", language) + "\n" + period(body, language)
    await catalog.show(event, state, saved, view, text, [
        [button(view, "map_edit_valid_from", "map_valid_from")],
        [button(view, "map_edit_valid_until", "map_valid_until")],
        [button(view, "save", "map_save")], [button(view, "map_title", "map_open")], *back_rows(view),
    ])


async def review_update(event, state, saved, view, *, fields, target_name=None):
    item, language = view["mapping_item"], view["language"]
    try:
        patch, desired, changed = prepare_mapping_patch(item, fields)
    except ValueError:
        if view["phase"] != "mapping_date":
            raise
        await event.answer(tr("map_invalid_period", language))
        return
    original_name = item["target_name"] or tr("map_target_missing", language)
    target_name = target_name or original_name
    text = heading(view) + "\n\n"
    text += escape(original_name) + " → " + escape(target_name) if original_name != target_name else escape(target_name)
    text += "\n" + tr("active" if desired["active"] else "inactive", language)
    text += "\n" + period(desired, language)
    view = {**fresh(view, "mapping_review"), "mapping_editing": True,
            "mapping_body": patch, "mapping_target": {"name": target_name}}
    rows = [[button(view, "save", "map_save")]] if changed else []
    if not changed:
        view["phase"] = "mapping_unchanged"
        text += "\n\n" + tr("map_unchanged", language)
    await catalog.show(event, state, saved, view, text, [
        *rows, [button(view, "map_to_mapping", "map_current")], *back_rows(view),
    ])


async def edit_date_message(message, state, saved, view):
    await change_date(message, state, saved, view, message.text.strip())


async def change_date(event, state, saved, view, value):
    fields = {view["mapping_date_field"]: value}
    if view.get("mapping_new_date"):
        await review_create(event, state, saved, view, {**view["mapping_body"], **fields})
    else:
        await review_update(event, state, saved, view, fields=fields)


async def save(event, state, saved, view, api, *, retry=False):
    operations = deepcopy(saved.get(catalog.MAPPING_PENDING) or {})
    slot = mapping_slot(view)
    if retry:
        operation = operations.get(slot)
        if operation is None:
            return
    else:
        if view["phase"] != "mapping_review" or slot in operations:
            return
        operation = {
            "body": deepcopy(view["mapping_body"]), "key": uuid4().hex,
            "name": view["mapping_target"]["name"],
        }
        if view.get("mapping_editing"):
            operation["before"] = deepcopy(view["mapping_item"])
        operations[slot] = operation
    if catalog.snapshot(await state.get_data()) != saved:
        return
    sending = fresh(view, "mapping_sending")
    await state.update_data(**{catalog.VIEW: sending, catalog.MAPPING_PENDING: operations})
    saved = {**saved, catalog.VIEW: deepcopy(sending), catalog.MAPPING_PENDING: deepcopy(operations)}
    try:
        send = api.update_mapping if "before" in operation else api.create_mapping
        result = await send(request=deepcopy(operation), **catalog.binding(view))
    except Exception as error:
        if catalog.snapshot(await state.get_data()) != saved:
            return
        status, code = getattr(error, "status_code", None), getattr(error, "code", None)
        definite = status in (400, 422) or code in ("WORK_MAPPING_CONFLICT", "ROW_VERSION_CONFLICT")
        view = fresh(view, "mapping_list")
        if definite:
            operations.pop(slot, None)
            await state.update_data(**{catalog.MAPPING_PENDING: operations})
            saved = {**saved, catalog.MAPPING_PENDING: deepcopy(operations)}
            key = {"WORK_MAPPING_CONFLICT": "map_overlap", "ROW_VERSION_CONFLICT": "map_stale"}.get(
                code, "unavailable",
            )
            rows = [[button(view, "map_title", "map_open")]]
            if "before" in operation:
                view["mapping_item"] = operation["before"]
                rows.insert(0, [button(view, "map_to_mapping", "map_current")])
        else:
            key = "pending"
            rows = [[button(view, "map_retry", "map_retry")]]
        await catalog.show(event, state, saved, view, tr(key, view["language"]), rows + back_rows(view))
        return

    if catalog.snapshot(await state.get_data()) != saved:
        return
    operations.pop(slot, None)
    await state.update_data(**{catalog.MAPPING_PENDING: operations})
    saved = {**saved, catalog.MAPPING_PENDING: deepcopy(operations)}
    language = result["language"]
    view = {**fresh(view, "mapping_saved"), "language": language}
    text = tr("map_saved", language) + "\n\n" + heading(view) + "\n" + escape(operation["name"])
    view["mapping_item"] = {**result["item"], "target_name": operation["name"]}
    await catalog.show(event, state, saved, view, text, [
        [button(view, "map_to_mapping", "map_current")],
        [button(view, "map_title", "map_open")], *back_rows(view),
    ])


async def handle(event, state, saved, view, api, action):
    phase = view["phase"]
    if action == "map_open" and phase in ("master_card", "orgtype_card"):
        source = view.get("mapping_origin")
        if source is not None:
            await listing(event, state, saved, {**view, "mapping_source": source}, api)
        return
    if not valid_scope(view):
        return
    if action == "map_back":
        if view["mapping_source"]["source"] == "MASTER":
            await catalog.master_card(event, state, saved, view, api, view["master_selected"],
                                      offset=view["master_offset"])
        else:
            await catalog.org_type_card(event, state, saved, view, api, view["orgtype_selected"],
                                        offset=view["orgtype_offset"])
    elif action == "map_current" and view.get("mapping_item") is not None:
        if (saved.get(catalog.MAPPING_PENDING) or {}).get(mapping_slot(view)) is not None:
            await listing(event, state, saved, view, api)
        else:
            await detail(event, state, saved, view, api, UUID(view["mapping_item"]["id"]))
    elif action == "map_edit_target" and phase == "mapping_card":
        await target_list(event, state, saved, {**view, "mapping_editing": True}, api)
    elif action == "map_toggle" and phase == "mapping_card":
        await review_update(event, state, saved, view, fields={"active": not view["mapping_item"]["active"]})
    elif action in ("map_valid_from", "map_valid_until") and (
        phase == "mapping_card" or (phase == "mapping_review" and not view.get("mapping_editing"))
    ):
        await date_form(event, state, saved, view, action.removeprefix("map_"))
    elif action == "map_clear_date" and phase == "mapping_date":
        await change_date(event, state, saved, view, None)
    elif action == "map_new_review" and phase == "mapping_date" and view.get("mapping_new_date"):
        await review_create(event, state, saved, view, view["mapping_body"])
    elif action == "map_open":
        await listing(event, state, saved, view, api)
    elif action == "map_next" and phase == "mapping_list" and view.get("mapping_next") is not None:
        await listing(event, state, saved, view, api, after_id=UUID(view["mapping_next"]))
    elif action == "map_create" and phase in ("mapping_list", "mapping_targets"):
        if (saved.get(catalog.MAPPING_PENDING) or {}).get(mapping_slot(view)) is None:
            await target_list(event, state, saved, view, api)
    elif action == "map_targets_next" and phase == "mapping_targets" and view["mapping_target_cursor"]:
        await target_list(event, state, saved, view, api, cursor=view["mapping_target_cursor"])
    elif phase == "mapping_list" and action in (f"map_read{i}" for i in range(PAGE_SIZE)):
        index = int(action.removeprefix("map_read"))
        if index < len(view.get("mapping_ids", ())):
            await detail(event, state, saved, view, api, UUID(view["mapping_ids"][index]))
    elif phase == "mapping_targets" and action in (f"map_target{i}" for i in range(PAGE_SIZE)):
        index = int(action.removeprefix("map_target"))
        if index >= len(view["mapping_targets"]):
            return
        target = view["mapping_targets"][index]
        try:
            item = await api.select_target(item_id=UUID(target["id"]), **catalog.binding(view))
        except ConstructionApiClientError as error:
            if error.status_code == 422:
                await catalog.show(event, state, saved, view, tr("map_target_inactive", view["language"]), [
                    [button(view, "map_choose_target", "map_create")], *back_rows(view),
                ])
                return
            raise
        if view.get("mapping_editing"):
            await review_update(
                event, state, saved, {**view, "language": item["language"]},
                fields={"organization_work_item_id": target["id"]}, target_name=item["name"],
            )
            return
        language = item["language"]
        view = {**fresh(view, "mapping_active"), "language": language,
                "mapping_target": {"id": target["id"], "name": item["name"]}}
        await catalog.show(event, state, saved, view, heading(view) + "\n\n" + escape(item["name"]), [
            [button(view, "active", "map_active"), button(view, "inactive", "map_inactive")],
            [button(view, "map_title", "map_open")], *back_rows(view),
        ])
    elif phase == "mapping_active" and action in ("map_active", "map_inactive"):
        source = view["mapping_source"]
        target = view["mapping_target"]
        body = {
            "work_type_source": source["source"], "work_type_version_id": source["version_id"],
            "organization_work_item_id": target["id"],
            "valid_from": None, "valid_until": None, "active": action == "map_active",
        }
        await review_create(event, state, saved, view, body)
    elif action == "map_save" or (action == "map_retry" and phase == "mapping_list"):
        await save(event, state, saved, view, api, retry=action == "map_retry")

# CON_039H_TELEGRAM_BASE_MAPPINGS_V1

# CON_039H_TELEGRAM_BASE_MAPPING_EDITS_V1
