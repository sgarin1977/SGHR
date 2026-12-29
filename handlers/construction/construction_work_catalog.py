"""Private, organization-bound navigation for the work catalog."""
from copy import deepcopy
from datetime import date
from html import escape
import re
from decimal import DecimalException
from uuid import UUID, uuid4

from aiogram import F, Router
from aiogram.filters import BaseFilter
from aiogram.types import InlineKeyboardMarkup

from handlers.construction import construction_stage2_settings as shell
from handlers.construction.construction_company_logo import LimitedBuffer
from handlers.construction.construction_lead_create import lock_for, private
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.construction.construction_work_catalog_bot_api import PAGE_SIZE, WorkCatalogBotApi, cost_plus_sale
from services.construction.construction_work_type_commercial_mapping_bot_api import CommercialMappingBotApi
from services.construction.construction_starter_template_definitions import PHASES, validate_survey_schema_for_publication
from handlers.construction.construction_template_draft_rules import parse_rule, formatted
from services.construction.construction_onboarding import ConstructionOnboardingValidationError
from services.construction.construction_master_work_types import validate_work_type_parameter_conditions
from services.construction.construction_organization_work_types import OrganizationWorkTypeParameterInput
from ui.construction_template_draft_structure import tr as question_tr
from services.construction.construction_work_price_import_bot_api import (
    DOCUMENT_MAX_SIZE_BYTES, WorkPriceImportBotApi,
)
from ui.construction_work_catalog import fact_text, import_preview_text, phase_text, tr, work_type_conditions
from ui.construction_template_drafts import tr as draft_tr
from ui.construction_template_publish import tr as publication_tr
from ui.construction_unit_catalog import unit_text
from utils.telegram_cleanup import edit_or_replace_menu_message


router = Router(name="construction_work_catalog")
PREFIX = "CW3:"
VIEW = "construction_work_catalog_view"
PENDING = "construction_work_catalog_pending"
MAPPING_PENDING = "construction_work_commercial_mapping_pending"
TYPE_PUBLICATIONS = "construction_work_type_publications"
KEYS = (*shell.KEYS, VIEW, PENDING, MAPPING_PENDING, TYPE_PUBLICATIONS)


def snapshot(data):
    return {key: deepcopy(data.get(key)) for key in KEYS}


def cb(view, action):
    return f"{PREFIX}{action}:{view['nonce']}"


def binding(view):
    return {
        "telegram_user_id": view["telegram_user_id"],
        "tenant_id": UUID(view["tenant_id"]),
        "expected_user_id": UUID(view["actor_user_id"]),
    }


async def navigation_middleware(handler, event, data):
    state = data.get("state")
    if state is not None and private(event) and not (event.data or "").startswith(PREFIX):
        if (await state.get_data()).get(VIEW):
            await state.update_data(**{VIEW: {}})
    return await handler(event, data)


async def show(callback, state, saved, view, text, rows):
    if snapshot(await state.get_data()) != saved:
        return
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if getattr(callback, "message", None) is not None:
        menu = await edit_or_replace_menu_message(callback=callback, text=text, reply_markup=markup)
    else:
        menu = await callback.answer(text, reply_markup=markup)
    if snapshot(await state.get_data()) == saved:
        await state.update_data(**{
            VIEW: {**view, "menu_id": menu.message_id},
            shell.VIEW: {}, "last_menu_message_id": menu.message_id,
        })


def navigation_rows(view):
    language = view["language"]
    return [
        [shell.button(tr("nav_settings", language), "C2:open")],
        [shell.button(tr("nav_organization", language), "CS_HOME")],
    ]


async def list_items(callback, state, saved, view, api, *, cursor=None):
    operation = (saved.get(PENDING) or {}).get(slot(view))
    if operation is not None:
        pending = {**view, "cursor": cursor, "phase": "pending", "nonce": uuid4().hex}
        await show(callback, state, saved, pending, tr("pending", view["language"]), pending_rows(pending))
        return
    result = await api.list_items(cursor=cursor, **binding(view))
    language = result["language"]
    view = {
        **view, "language": language, "nonce": uuid4().hex, "phase": "list",
        "cursor": cursor, "next_cursor": result["next_cursor"],
        "ids": [item["id"] for item in result["items"]],
        "can_edit": result.get("can_edit") is True, "creating": False,
    }
    text = tr("title", language) + "\n\n" + tr("items", language)
    rows = [
        [shell.button(" ".join(item["name"].split())[:80], cb(view, str(index)))]
        for index, item in enumerate(result["items"])
    ]
    if not rows:
        text += "\n\n" + tr("empty", language)
    if result["original"]:
        text += "\n\n" + tr("original", language)
    if view["can_edit"]:
        rows.insert(0, [shell.button(tr("create", language), cb(view, "create"))])
    if view["next_cursor"] is not None:
        rows.append([shell.button(tr("next", language), cb(view, "next"))])
    if cursor is not None:
        rows.append([shell.button(tr("first", language), cb(view, "first"))])
    rows.append([shell.button(tr("books", language), cb(view, "books"))])
    await show(callback, state, saved, view, text, rows + navigation_rows(view))


async def list_books(callback, state, saved, view, api, *, cursor=None):
    result = await api.list_books(cursor=cursor, **binding(view))
    language = result["language"]
    view = {
        **view, "language": language, "phase": "books", "nonce": uuid4().hex,
        "book_cursor": cursor, "book_next": result["next_cursor"],
        "book_creating": False, "book_can_edit": result.get("can_edit") is True,
        "book_ids": [item["id"] for item in result["items"]],
    }
    text = tr("books", language)
    rows = [
        [shell.button(
            " ".join(item["name"].split())[:72] + " · " + item["currency"],
            cb(view, "book" + str(index)),
        )]
        for index, item in enumerate(result["items"])
    ]
    if not rows:
        text += "\n\n" + tr("books_empty", language)
    if view["book_can_edit"]:
        rows.insert(0, [shell.button(tr("book_create", language), cb(view, "book_create"))])
    if view["book_next"] is not None:
        rows.append([shell.button(tr("next", language), cb(view, "books_next"))])
    if cursor is not None:
        rows.append([shell.button(tr("first", language), cb(view, "books_first"))])
    rows.append([shell.button(tr("items", language), cb(view, "work_list"))])
    await show(callback, state, saved, view, text, rows + navigation_rows(view))


def book_scope_text(item, geography, language):
    if item.get("region_name") is not None:
        scope = tr("book_region", language) + " · " + escape(item["region_name"][:300])
    else:
        scope = tr("book_city" if item.get("city_id") is not None else "book_country", language)
    if geography is not None:
        if geography["city_name"] is not None:
            scope += " · " + escape(geography["city_name"][:300])
        scope += " · " + escape(geography["country_name"][:300])
    return scope


async def book_card(callback, state, saved, view, api, book_id):
    result = await api.get_book(book_id=book_id, **binding(view))
    language = result["language"]
    item = result["item"]
    view = {
        **view, "language": language, "phase": "book", "nonce": uuid4().hex,
        "book": item, "book_geography": result["geography"],
        "book_creating": False, "book_can_edit": result.get("can_edit") is True,
    }
    scope = book_scope_text(item, view["book_geography"], language)
    text = (
        tr("books", language) + "\n\n" + escape(item["name"][:300])
        + "\n" + tr("book_currency", language) + ": " + item["currency"]
        + "\n" + tr("book_scope", language) + ": " + scope
        + "\n" + tr("book_period", language) + ": " + item["valid_from"] + " — " + item["valid_until"]
        + "\n" + tr("book_active" if item["active"] else "book_inactive", language)
    )
    rows = [
        [shell.button(tr("work_prices", language), cb(view, "work_prices"))],
        [shell.button(tr("books", language), cb(view, "books"))],
    ]
    if view["book_can_edit"]:
        status = "disable" if item["active"] else "enable"
        rows[0:0] = [
            [shell.button(tr("rename", language), cb(view, "book_name")),
             shell.button(tr("book_dates", language), cb(view, "book_dates"))],
            [shell.button(tr("book_currency_change", language), cb(view, "book_currency")),
             shell.button(tr(status, language), cb(view, "book_toggle"))],
            [shell.button(tr("book_scope_change", language), cb(view, "book_scope_edit"))],
            [shell.button(tr("import_prices", language), cb(view, "book_import"))],
        ]
    await show(callback, state, saved, view, text, rows + navigation_rows(view))


TYPE_SEARCH_PAGE_LIMIT = 5


def type_matches(item, *, master, filters):
    if master:
        settings = item["settings"]
        active = settings["enabled"]
        names = (settings.get("label_override"), item.get("localized_name"), item["name"], item.get("code"))
    else:
        work = item["work_type"]
        version = item["latest_version"]
        active = work.get("active")
        names = (item.get("localized_name"), version["name"] if version else None, work.get("code"))
    if "active" in filters and active is not filters["active"]:
        return False
    if "phase" in filters and item.get("survey_phase_code") != filters["phase"]:
        return False
    if "category" in filters:
        category = item.get("category_code")
        if not category or category.strip().casefold() != filters["category"].casefold():
            return False
    query = filters.get("query", "").casefold()
    return not query or any(query in value.casefold() for value in names if value)


async def type_catalog_page(api, view, *, master, cursor):
    filters = view.get("type_filters", {})
    published = not master and view.get("orgtype_published_only") is True
    load = api.list_master_types if master else api.list_org_types
    options = {"published_only": True} if published else {}
    if not master and ("phase" in filters or "category" in filters):
        options["include_classification"] = True
    seen = set()
    for _ in range(TYPE_SEARCH_PAGE_LIMIT):
        if cursor in seen:
            raise ValueError("Repeated work type catalog cursor.")
        seen.add(cursor)
        result = await load(cursor=cursor, **options, **binding(view))
        following = result["next_cursor"]
        if following is not None and following in seen:
            raise ValueError("Repeated work type catalog cursor.")
        if not filters:
            return result
        items = [
            item for item in result["items"]
            if type_matches(item, master=master, filters=filters)
        ]
        if items or following is None:
            return {**result, "items": items}
        cursor = following
    return {**result, "items": []}


def type_filter_controls(view):
    language = view["language"]
    filters = view.get("type_filters", {})
    rows = [[shell.button(tr("type_search", language), cb(view, "typefilter_search"))]]
    rows.append([
        shell.button(tr("type_filter_phase", language), cb(view, "typefilter_phase")),
        shell.button(tr("type_filter_category", language), cb(view, "typefilter_category")),
    ])
    if view["phase"] != "orgtype_list" or not view.get("orgtype_published_only"):
        choices = []
        for key, value in (("all", None), ("active", True), ("inactive", False)):
            label = tr("type_filter_" + key, language)
            if filters.get("active") is value:
                label = "✓ " + label
            choices.append(shell.button(label, cb(view, "typefilter_" + key)))
        rows.append(choices)
    if filters:
        rows.append([shell.button(tr("type_filter_reset", language), cb(view, "typefilter_reset"))])
    return rows


def type_catalog_text(view, title, *, empty, following):
    language = view["language"]
    filters = view.get("type_filters", {})
    lines = [title]
    if filters.get("query"):
        lines.extend(("", tr("type_search", language) + ": " + escape(filters["query"])))
    if filters.get("phase"):
        code = filters["phase"]
        label = phase_text(code, language) if code in PHASES else code
        lines.append(tr("type_filter_phase", language) + ": " + escape(label))
    if filters.get("category"):
        lines.append(tr("type_filter_category", language) + ": " + escape(filters["category"][:200]))
    if empty:
        key = "empty"
        if filters:
            key = "type_search_partial" if following is not None else "type_search_empty"
        lines.extend(("", tr(key, language)))
    return "\n".join(lines)


async def type_phase_picker(event, state, saved, view, *, offset=0):
    language = view["language"]
    draft = {
        **view, "phase": "type_phase_picker", "type_phase_offset": offset, "nonce": uuid4().hex,
    }
    selected = view.get("type_filters", {}).get("phase")
    rows = [[shell.button(tr("type_filter_any_phase", language), cb(draft, "typefilter_phase_all"))]]
    for index, code in enumerate(PHASES[offset:offset + PAGE_SIZE]):
        label = phase_text(code, language)
        if code == selected:
            label = "✓ " + label
        rows.append([shell.button(label, cb(draft, f"typefilter_pick{index}"))])
    navigation = []
    if offset:
        navigation.append(shell.button(tr("previous", language), cb(draft, "typefilter_prev")))
    if offset + PAGE_SIZE < len(PHASES):
        navigation.append(shell.button(tr("next", language), cb(draft, "typefilter_next")))
    if navigation:
        rows.append(navigation)
    rows.append([shell.button(tr("type_filter_phase_code", language), cb(draft, "typefilter_code"))])
    rows.append([shell.button(tr("cancel", language), cb(draft, "typefilter_cancel"))])
    await show(
        event, state, saved, draft, tr("work_phase_code", language),
        rows + navigation_rows(draft),
    )


async def type_filter_input(event, state, saved, view, field):
    language = view["language"]
    draft = {
        **view, "phase": "type_search_input", "type_filter_field": field, "nonce": uuid4().hex,
    }
    prompt = "type_search_prompt" if field == "query" else "type_filter_" + field + "_prompt"
    rows = []
    if field == "category":
        rows.append([shell.button(tr("type_filter_any_category", language), cb(draft, "typefilter_category_all"))])
    rows.append([shell.button(tr("cancel", language), cb(draft, "typefilter_cancel"))])
    await show(event, state, saved, draft, tr(prompt, language), rows + navigation_rows(draft))


async def type_filter_action(event, state, saved, view, api, action, *, query=None):
    phase = view["phase"]
    filters = dict(view.get("type_filters", {}))
    cursor = None
    if phase in ("type_search_input", "type_phase_picker"):
        origin = view["type_search_origin"]
        if action == "typefilter_cancel":
            cursor = view["master_cursor" if origin == "master_list" else "orgtype_cursor"]
        elif phase == "type_search_input":
            field = view.get("type_filter_field", "query")
            if action == "typefilter_apply" and query and field in ("query", "category", "phase"):
                filters[field] = query
            elif action == "typefilter_category_all" and field == "category":
                filters.pop("category", None)
            else:
                return
        else:
            offset = view["type_phase_offset"]
            if action == "typefilter_code":
                await type_filter_input(event, state, saved, view, "phase")
                return
            if action == "typefilter_prev" and offset >= PAGE_SIZE:
                await type_phase_picker(event, state, saved, view, offset=offset - PAGE_SIZE)
                return
            if action == "typefilter_next" and offset + PAGE_SIZE < len(PHASES):
                await type_phase_picker(event, state, saved, view, offset=offset + PAGE_SIZE)
                return
            if action == "typefilter_phase_all":
                filters.pop("phase", None)
            else:
                choices = PHASES[offset:offset + PAGE_SIZE]
                selected = next(
                    (code for index, code in enumerate(choices) if action == f"typefilter_pick{index}"),
                    None,
                )
                if selected is None:
                    return
                filters["phase"] = selected
    elif phase in ("master_list", "orgtype_list"):
        origin = phase
        draft = {**view, "type_search_origin": origin}
        if action == "typefilter_phase":
            await type_phase_picker(event, state, saved, draft)
            return
        if action in ("typefilter_search", "typefilter_category"):
            field = "query" if action == "typefilter_search" else "category"
            await type_filter_input(event, state, saved, draft, field)
            return
        if action == "typefilter_reset":
            filters.clear()
        elif action in ("typefilter_all", "typefilter_active", "typefilter_inactive"):
            if origin == "orgtype_list" and view.get("orgtype_published_only"):
                return
            if action == "typefilter_all":
                filters.pop("active", None)
            else:
                filters["active"] = action == "typefilter_active"
        else:
            return
    else:
        return
    view = {**view, "type_filters": filters}
    load = master_list if origin == "master_list" else org_type_list
    await load(event, state, saved, view, api, cursor=cursor)


async def master_list(event, state, saved, view, api, *, cursor=None):
    result = await type_catalog_page(api, view, master=True, cursor=cursor)
    language = result["language"]
    view = {
        **view, "language": language, "phase": "master_list", "nonce": uuid4().hex,
        "master_items": result["items"], "master_cursor": cursor, "master_next": result["next_cursor"],
    }
    rows = [
        [shell.button(
            (item["settings"]["label_override"] or item.get("localized_name") or item["name"])[:80],
            cb(view, f"master_pick{index}"),
        )]
        for index, item in enumerate(view["master_items"])
    ]
    text = type_catalog_text(
        view, tr("master_types", language), empty=not rows, following=view["master_next"],
    )
    rows.extend(type_filter_controls(view))
    if cursor is not None:
        rows.append([shell.button(tr("page_first", language), cb(view, "master_first"))])
    if view["master_next"] is not None:
        key = "type_search_more" if view.get("type_filters") and not result["items"] else "page_next"
        rows.append([shell.button(tr(key, language), cb(view, "master_next"))])
    rows.append([shell.button(tr("nav_work_types", language), cb(view, "master_back"))])
    await show(event, state, saved, view, text, rows + navigation_rows(view))


def fact_rows(view, result, offset):
    labels = result.get("localized_parameters", {})
    params = result["parameters"][offset:offset + PAGE_SIZE]
    view["fact_ids"] = [row.get("id") for row in params]
    return [
        [shell.button(" ".join(labels.get(row.get("parameter_code"), row["label"]).split())[:80],
                      cb(view, f"fact_{index}"))]
        for index, row in enumerate(params) if row.get("id")
    ]


async def fact_detail(event, state, saved, view, api, action):
    phase = view["phase"]
    if phase in ("master_card", "orgtype_card"):
        if action == "fact_info":
            identity = None
        elif action in tuple(f"fact_{i}" for i in range(len(view["fact_ids"]))):
            identity = view["fact_ids"][int(action[5:])]
            if not identity:
                return
        else:
            return
        view = {**view, "fact_origin": phase, "fact_id": identity, "fact_page": 0}
    elif phase == "fact_detail" and action in ("fact_back", "fact_next", "fact_prev"):
        if action == "fact_back":
            if view["fact_origin"] == "master_card":
                await master_card(event, state, saved, view, api, view["master_selected"],
                                  offset=view["master_offset"])
            else:
                await org_type_card(event, state, saved, view, api, view["orgtype_selected"],
                                    offset=view["orgtype_offset"])
            return
        view = {**view, "fact_page": view["fact_page"] + (1 if action == "fact_next" else -1)}
    else:
        return

    if view["fact_origin"] == "master_card":
        item = view["master_selected"]
        result = await api.get_master_type(
            work_type_id=UUID(item["work_type_id"]), version_id=UUID(item["version_id"]), **binding(view),
        )
    else:
        item = view["orgtype_selected"]
        version = item["latest_version"]
        result = await api.get_org_type(
            work_type_id=UUID(item["work_type"]["id"]), version_id=UUID(version["version_id"]),
            status=version["status"], **binding(view),
        )
        if version["status"] == "DRAFT" and result["version"]["row_version"] != view["orgtype_version"]["row_version"]:
            await org_type_card(event, state, saved, view, api, item, offset=view["orgtype_offset"])
            return
    if view["fact_id"] is None:
        text = work_type_conditions(result)
    else:
        param = next(row for row in result["parameters"] if row["id"] == view["fact_id"])
        unit = None
        if param["unit_code"] is not None:
            units = await api.catalog_units(result, **binding(view))
            unit = unit_text(next(row for row in units if row["code"] == param["unit_code"]))
        text = fact_text(result, param, unit)
    size = 1500
    pages = (len(text) + size - 1) // size
    page = view["fact_page"]
    if not 0 <= page < pages:
        return
    language = result["language"]
    view = {**view, "language": language, "phase": "fact_detail", "nonce": uuid4().hex}
    rows = []
    if page:
        rows.append([shell.button(tr("page_previous", language), cb(view, "fact_prev"))])
    if page + 1 < pages:
        rows.append([shell.button(tr("page_next", language), cb(view, "fact_next"))])
    if (
        view["fact_id"] is not None
        and view["fact_origin"] == "orgtype_card"
        and result["version"]["status"] == "DRAFT"
    ):
        rows.append([shell.button(tr("fact_edit", language), cb(view, "fact_edit"))])
    rows.append([shell.button(tr("previous", language), cb(view, "fact_back"))])
    message = text[page * size:(page + 1) * size]
    if pages > 1:
        message += f"\n\n{page + 1}/{pages}"
    await show(event, state, saved, view, message, rows + navigation_rows(view))


FACT_KINDS = ("NUMBER", "BOOLEAN", "TEXT", "SINGLE_CHOICE", "MULTI_CHOICE", "ELEMENT", "PHOTO", "DOCUMENT")
FACT_SOURCES = ("MEASURED", "DERIVED", "PROJECT", "USER_CONFIRMATION")


def fact_choices(view, field):
    language = view["language"]
    if field == "value_type":
        return [(kind, tr("fact_DOCUMENT", language) if kind == "DOCUMENT" else question_tr(kind, language))
                for kind in FACT_KINDS]
    if field == "source":
        return [(source, tr("fact_" + source, language)) for source in FACT_SOURCES]
    if field == "unit_code":
        return [(None, "—")] + [(row["code"], unit_text(row)) for row in view["fact_units"]]
    return [(True, tr("master_yes", language)), (False, tr("master_no", language))]


FACT_RULES = {"fact_when": "show_if", "fact_required_if": "required_rule", "fact_schema": "validation_schema"}


def fact_definitions(view, value):
    rows = [row for row in view["fact_draft"]["parameters"] if row["id"] != view["fact_target"]]
    rows.append(value)
    return [
        OrganizationWorkTypeParameterInput.model_validate({k: v for k, v in row.items() if k != "id"})
        for row in sorted(rows, key=lambda row: (row["sort_order"], row["parameter_code"]))
    ]


def check_fact_rules(view, value):
    definitions = fact_definitions(view, value)
    validate_work_type_parameter_conditions(definitions)
    for definition in definitions:
        validate_survey_schema_for_publication(definition.validation_schema, allow_boolean=True)


def fact_rule_prompt(view):
    language = view["language"]
    field = view["fact_field"]
    current = view["fact_value"][field]
    lines = [tr(view["fact_rule"], language), tr("fact_json", language)]
    if field == "validation_schema":
        lines.append('{"exclusiveMinimum": "0", "maximum": "20.5"}')
    else:
        previous = []
        for row in fact_definitions(view, view["fact_value"]):
            if row.parameter_code == view["fact_value"]["parameter_code"]:
                break
            previous.append(row)
        if previous:
            lines.append(formatted({"question_code": previous[0].parameter_code, "operator": "IS_SET"}))
            lines.append(tr("fact_prior", language))
            lines.extend(f"{row.label} · {row.parameter_code}" for row in previous)
    lines.append(formatted(current))
    return "\n\n".join(lines)[:1500]


async def apply_fact_rule(event, state, saved, view, text):
    field = view["fact_field"]
    try:
        rule = {"show_if": None, "required_rule": False, "validation_schema": {}}[field] if text is None else parse_rule(text)
        if field == "show_if" and rule is not None and not isinstance(rule, dict):
            raise ValueError("Invalid condition.")
        if field == "required_rule" and type(rule) not in (dict, bool):
            raise ValueError("Invalid required rule.")
        value = {**view["fact_value"], field: rule}
        check_fact_rules(view, value)
    except (ValueError, TypeError, ArithmeticError, RecursionError, ConstructionOnboardingValidationError):
        await fact_form(event, state, saved, view, "fact_rule", notice="fact_invalid")
        return
    await fact_form(event, state, saved, {**view, "fact_value": value}, "fact_form")


async def fact_form(event, state, saved, view, phase, *, notice=None):
    view = {**view, "phase": phase, "nonce": uuid4().hex}
    language = view["language"]
    draft = view["fact_draft"]
    value = view["fact_value"]
    rows = []

    def add(label, action):
        rows.append([shell.button(label, cb(view, action))])

    if phase == "fact_label":
        text = tr("fact_label", language) + " · " + draft["version"]["source_language"]
    elif phase == "fact_rule":
        text = fact_rule_prompt(view)
        add(tr("fact_clear", language), "fact_clear")
    elif phase == "fact_choice":
        text = value["label"]
        for index, (_, label) in enumerate(fact_choices(view, view["fact_field"])):
            add(label, f"fact_pick{index}")
    else:
        params = [row for row in draft["parameters"] if row["id"] != view["fact_target"]]
        unit = dict(fact_choices(view, "unit_code")).get(value["unit_code"])
        text = fact_text({**draft, "parameters": params + [value]}, value, unit)[:1500]
        if phase == "fact_form":
            add(tr("rename", language), "fact_name")
            add(question_tr("type", language), "fact_kind")
            add(tr("fact_source", language), "fact_source")
            add(question_tr("unit", language), "fact_unit")
            add(question_tr("required", language), "fact_required")
            for key in FACT_RULES:
                add(tr(key, language), key)
            add(tr("fact_review", language), "fact_review")
        elif phase == "fact_review":
            add(tr("retry" if view.get("fact_attempted") else "save", language), "fact_save")
    if notice:
        text += "\n\n" + tr(notice, language)
    if phase in ("fact_label", "fact_choice", "fact_rule", "fact_review") and value["label"] and not view.get("fact_attempted"):
        add(tr("previous", language), "fact_form")
    if not view.get("fact_attempted") or phase == "fact_blocked":
        add(tr("cancel", language), "fact_cancel")
    await show(event, state, saved, view, text, rows + navigation_rows(view))


async def fact_edit_action(event, state, saved, view, api, action):
    phase = view["phase"]
    if action in ("fact_add", "fact_edit"):
        if action == "fact_add" and phase != "orgtype_card":
            return
        if action == "fact_edit" and (
            phase != "fact_detail" or view.get("fact_origin") != "orgtype_card" or not view.get("fact_id")
        ):
            return
        item = view["orgtype_selected"]
        version = item["latest_version"]
        if version["status"] != "DRAFT":
            return
        draft = await api.get_org_type(
            work_type_id=UUID(item["work_type"]["id"]), version_id=UUID(version["version_id"]),
            status="DRAFT", **binding(view),
        )
        if draft["version"]["row_version"] != view["orgtype_version"]["row_version"]:
            await org_type_card(event, state, saved, view, api, item, offset=view["orgtype_offset"])
            return
        target = view["fact_id"] if action == "fact_edit" else None
        if target:
            value = deepcopy(next(row for row in draft["parameters"] if row["id"] == target))
            value.pop("id")
        else:
            order = max((row["sort_order"] for row in draft["parameters"]), default=0)
            if order >= 2**31 - 1:
                await event.message.answer(tr("fact_invalid", view["language"]))
                return
            value = {
                "parameter_code": "FACT_" + uuid4().hex.upper(), "label": "",
                "value_type": "NUMBER", "source": "MEASURED", "unit_code": None,
                "required_rule": True, "show_if": None, "validation_schema": {},
                "sort_order": min(order + 10, 2**31 - 1),
            }
        units = await api.catalog_units(draft, **binding(view))
        view = {**view, "fact_draft": draft, "fact_units": units, "fact_value": value,
                "fact_target": target, "fact_attempted": False}
        await fact_form(event, state, saved, view, "fact_form" if target else "fact_label")
        return
    if phase not in ("fact_form", "fact_label", "fact_choice", "fact_rule", "fact_review", "fact_blocked"):
        return
    if action == "fact_cancel" and (not view.get("fact_attempted") or phase == "fact_blocked"):
        await org_type_card(event, state, saved, view, api, view["orgtype_selected"], offset=view["orgtype_offset"])
        return
    if action == "fact_save" and phase == "fact_review":
        await save_fact(event, state, saved, view, api)
        return
    if view.get("fact_attempted"):
        return
    if action == "fact_form" and view["fact_value"]["label"]:
        await fact_form(event, state, saved, view, "fact_form")
    elif phase == "fact_form" and action == "fact_name":
        await fact_form(event, state, saved, view, "fact_label")
    elif phase == "fact_form" and action == "fact_review":
        try:
            check_fact_rules(view, view["fact_value"])
        except (ValueError, ArithmeticError, ConstructionOnboardingValidationError):
            await fact_form(event, state, saved, view, "fact_form", notice="fact_invalid")
            return
        await fact_form(event, state, saved, {**view, "fact_key": str(uuid4())}, "fact_review")
    elif phase == "fact_form" and action in ("fact_kind", "fact_source", "fact_unit", "fact_required"):
        field = {"fact_kind": "value_type", "fact_source": "source",
                 "fact_unit": "unit_code", "fact_required": "required_rule"}[action]
        await fact_form(event, state, saved, {**view, "fact_field": field}, "fact_choice")
    elif phase == "fact_form" and action in FACT_RULES:
        await fact_form(event, state, saved, {
            **view, "fact_rule": action, "fact_field": FACT_RULES[action],
        }, "fact_rule")
    elif phase == "fact_rule" and action == "fact_clear":
        await apply_fact_rule(event, state, saved, view, None)
    elif phase == "fact_choice":
        field = view["fact_field"]
        for index, (value, _) in enumerate(fact_choices(view, field)):
            if action == f"fact_pick{index}":
                await fact_form(event, state, saved, {
                    **view, "fact_value": {**view["fact_value"], field: value},
                }, "fact_form")
                break


async def save_fact(event, state, saved, view, api):
    if snapshot(await state.get_data()) != saved:
        return
    view = {**view, "fact_attempted": True}
    await state.update_data(**{VIEW: view})
    saved = {**saved, VIEW: deepcopy(view)}
    if snapshot(await state.get_data()) != saved:
        return
    try:
        await api.save_org_parameter(
            work_type_id=UUID(view["orgtype_selected"]["work_type"]["id"]),
            version_id=UUID(view["orgtype_selected"]["latest_version"]["version_id"]),
            expected_row_version=view["fact_draft"]["version"]["row_version"],
            parameter_id=UUID(view["fact_target"]) if view["fact_target"] else None,
            definition=view["fact_value"], key=UUID(view["fact_key"]), **binding(view),
        )
    except Exception as error:
        status = getattr(error, "status_code", None)
        if status in (400, 404, 422) or getattr(error, "code", None) == "WORK_TYPE_PARAMETER_CODE_CONFLICT":
            await fact_form(event, state, saved, {**view, "fact_attempted": False}, "fact_form", notice="fact_invalid")
        elif getattr(error, "code", None) == "ROW_VERSION_CONFLICT":
            await fact_form(event, state, saved, view, "fact_blocked", notice="master_conflict")
        else:
            await fact_form(event, state, saved, view, "fact_review", notice="pending")
        return
    await org_type_card(event, state, saved, view, api, view["orgtype_selected"], offset=view["orgtype_offset"])


async def master_card(event, state, saved, view, api, item, *, offset=0):
    result = await api.get_master_type(
        work_type_id=UUID(item["work_type_id"]), version_id=UUID(item["version_id"]), **binding(view),
    )
    language = result["language"]
    version, params = result["version"], result["parameters"]
    view = {
        **view, "language": language, "phase": "master_card", "nonce": uuid4().hex,
        "master_selected": item, "master_offset": offset, "master_more": offset + PAGE_SIZE < len(params),
        "master_can_edit": result.get("can_edit") is True,
        "mapping_origin": None,
    }
    lines = [
        tr("master_types", language), "", escape((result.get("localized_name") or version["name"])[:300]),
        tr("master_version", language) + " " + str(version["version"]),
        phase_text(version["survey_phase_code"], language),
    ]
    alias = item["settings"]["label_override"]
    if alias is not None and alias != version["name"]:
        lines.append(tr("master_alias", language) + " " + escape(alias[:300]))
    lines.append(tr("master_enabled" if item["settings"]["enabled"] else "master_disabled", language))
    lines.extend(("", f"{tr('master_parameters', language)}: {len(params)}"))
    rows = fact_rows(view, result, offset)
    rows.append([shell.button(tr("fact_info", language), cb(view, "fact_info"))])
    if offset:
        rows.append([shell.button(tr("page_previous", language), cb(view, "master_params_prev"))])
    if view["master_more"]:
        rows.append([shell.button(tr("page_next", language), cb(view, "master_params_next"))])
    if result.get("can_edit") is True:
        view["mapping_origin"] = {
            "source": "MASTER", "version_id": item["version_id"], "version": version["version"],
            "label": alias or result.get("localized_name") or version["name"],
        }
        rows.append([shell.button(tr("master_settings_title", language), cb(view, "master_settings"))])
        rows.append([shell.button(tr("map_title", language), cb(view, "map_open"))])
    rows.append([shell.button(tr("orgcopy_start", language), cb(view, "orgcopy_start"))])
    rows.append([shell.button(tr("master_types", language), cb(view, "master_return"))])
    await show(event, state, saved, view, "\n".join(lines), rows + navigation_rows(view))


async def master_action(event, state, saved, view, api, action):
    phase = view["phase"]
    if phase == "types_home" and action == "master_open":
        await master_list(event, state, saved, {**view, "type_filters": {}}, api)
    elif phase == "master_list":
        if action == "master_next" and view["master_next"] is not None:
            await master_list(event, state, saved, view, api, cursor=view["master_next"])
        elif action == "master_first":
            await master_list(event, state, saved, view, api)
        elif action == "master_back":
            await work_types_home(event, state, saved, view)
        else:
            for index, item in enumerate(view["master_items"]):
                if action == f"master_pick{index}":
                    await master_card(event, state, saved, view, api, item)
                    break
    elif phase == "master_card":
        offset = view["master_offset"]
        if action == "master_return":
            await master_list(event, state, saved, view, api, cursor=view["master_cursor"])
        elif action == "master_params_prev" and offset >= PAGE_SIZE:
            await master_card(event, state, saved, view, api, view["master_selected"], offset=offset - PAGE_SIZE)
        elif action == "master_params_next" and view["master_more"]:
            await master_card(event, state, saved, view, api, view["master_selected"], offset=offset + PAGE_SIZE)


async def work_types_home(event, state, saved, view):
    language = view["language"]
    view = {**view, "phase": "types_home", "nonce": uuid4().hex}
    rows = [
        [shell.button(tr("master_types", language), cb(view, "master_open"))],
        [shell.button(tr("org_types", language), cb(view, "orgtype_open"))],
        [shell.button(tr("orgcopy_new", language), cb(view, "orgcopy_new"))],
        [shell.button(tr("map_published_types", language), cb(view, "orgtype_published"))],
    ]
    await show(event, state, saved, view, tr("types_home", language), rows + navigation_rows(view))


async def open_work_types(callback, state, saved, parent):
    data = await state.get_data()
    if not shell.unchanged(data, saved) or parent.get("phase") != "menu":
        return
    view = {key: parent[key] for key in ("telegram_user_id", "tenant_id", "actor_user_id", "language", "menu_id")}
    await work_types_home(callback, state, snapshot(data), view)


async def org_type_list(event, state, saved, view, api, *, cursor=None):
    published = view.get("orgtype_published_only") is True
    result = await type_catalog_page(api, view, master=False, cursor=cursor)
    language = result["language"]
    view = {
        **view, "language": language, "phase": "orgtype_list", "nonce": uuid4().hex,
        "orgtype_items": result["items"], "orgtype_cursor": cursor, "orgtype_next": result["next_cursor"],
    }
    lines, rows = [tr("map_published_types" if published else "org_types", language)], []
    pending = (saved.get(TYPE_PUBLICATIONS) or {}).get(slot(view))
    if pending:
        translate = draft_tr if pending.get("revision") else publication_tr
        rows.append([shell.button(translate("retry", language), cb(view, "typepub_retry"))])
    for index, item in enumerate(view["orgtype_items"]):
        version = item["latest_version"]
        if version is None:
            lines.append(escape(item["work_type"]["code"][:64]) + " · " + tr("type_no_version", language))
            continue
        label = " ".join((item.get("localized_name") or version["name"]).split())[:58]
        label += " · " + tr("type_" + version["status"], language)
        rows.append([shell.button(label, cb(view, f"orgtype_pick{index}"))])
    lines[0] = type_catalog_text(
        view, lines[0], empty=not result["items"], following=view["orgtype_next"],
    )
    rows.extend(type_filter_controls(view))
    if cursor is not None:
        rows.append([shell.button(tr("page_first", language), cb(view, "orgtype_first"))])
    if view["orgtype_next"] is not None:
        key = "type_search_more" if view.get("type_filters") and not result["items"] else "page_next"
        rows.append([shell.button(tr(key, language), cb(view, "orgtype_next"))])
    rows.append([shell.button(tr("nav_work_types", language), cb(view, "orgtype_home"))])
    await show(event, state, saved, view, "\n".join(lines), rows + navigation_rows(view))


async def org_type_card(event, state, saved, view, api, item, *, offset=0):
    displayed = item["latest_version"]
    result = await api.get_org_type(
        work_type_id=UUID(item["work_type"]["id"]), version_id=UUID(displayed["version_id"]),
        status=displayed["status"], **binding(view),
    )
    language = result["language"]
    version, params = result["version"], result["parameters"]
    offset = min(offset, max(0, (len(params) - 1) // PAGE_SIZE * PAGE_SIZE))
    view = {
        **view, "language": language, "phase": "orgtype_card", "nonce": uuid4().hex,
        "orgtype_selected": item, "orgtype_version": version,
        "orgtype_offset": offset, "orgtype_more": offset + PAGE_SIZE < len(params),
        "mapping_origin": None,
    }
    lines = [
        tr("org_types", language), "", escape((result.get("localized_name") or version["name"])[:300]),
        tr("master_version", language) + " " + str(version["version"]) + " · " + tr("type_" + version["status"], language),
        phase_text(version["survey_phase_code"], language),
        tr("active" if result["work_type"]["active"] else "inactive", language),
        "", f"{tr('master_parameters', language)}: {len(params)}",
    ]
    rows = fact_rows(view, result, offset)
    rows.append([shell.button(tr("fact_info", language), cb(view, "fact_info"))])
    if offset:
        rows.append([shell.button(tr("page_previous", language), cb(view, "orgtype_prev_params"))])
    if view["orgtype_more"]:
        rows.append([shell.button(tr("page_next", language), cb(view, "orgtype_next_params"))])
    if version["status"] == "DRAFT":
        if not (saved.get(TYPE_PUBLICATIONS) or {}).get(slot(view)):
            rows.append([shell.button(publication_tr("begin", language), cb(view, "typepub_review"))])
        rows.append([shell.button(tr("fact_add", language), cb(view, "fact_add"))])
        rows.append([shell.button(tr("orgedit_title", language), cb(view, "orgedit_open"))])
    if version["status"] == "PUBLISHED" and not (saved.get(TYPE_PUBLICATIONS) or {}).get(slot(view)):
        view["revision_root_version"] = result["work_type"].get("row_version")
        if view["revision_root_version"] is not None:
            rows.append([shell.button(draft_tr("new", language), cb(view, "typepub_revision"))])
    if version["status"] == "PUBLISHED" and result.get("can_edit") is True:
        view["mapping_origin"] = {
            "source": "ORGANIZATION", "version_id": displayed["version_id"],
            "version": version["version"], "label": result.get("localized_name") or version["name"],
        }
        rows.append([shell.button(tr("map_title", language), cb(view, "map_open"))])
    rows.append([shell.button(tr("org_types", language), cb(view, "orgtype_return"))])
    await show(event, state, saved, view, "\n".join(lines), rows + navigation_rows(view))


async def type_publication(event, state, saved, view, api, action):
    phase, language = view["phase"], view["language"]
    operations = deepcopy(saved.get(TYPE_PUBLICATIONS) or {})
    owner = slot(view)
    pending = operations.get(owner)
    rows = []

    def add(label, callback):
        rows.append([shell.button(publication_tr(label, language), cb(view, callback))])

    if action == "typepub_list" and phase in ("typepub_review", "typepub_done", "typepub_blocked"):
        await org_type_list(event, state, saved, view, api, cursor=view.get("orgtype_cursor"))
        return
    if action == "typepub_open" and phase == "typepub_done":
        await org_type_card(event, state, saved, view, api, view["result_type"])
        return
    if action == "typepub_revision" and phase == "orgtype_card" and not pending:
        item = view["orgtype_selected"]
        version = view["orgtype_version"]
        root_version = view.get("revision_root_version")
        if version["status"] != "PUBLISHED" or type(root_version) is not int or root_version < 1:
            return
        operation = {
            "revision": True, "work_type_id": item["work_type"]["id"],
            "version_id": item["latest_version"]["version_id"], "version": version["version"],
            "root_version": root_version, "key": str(uuid4()),
        }
        view = {**view, "phase": "typepub_review", "nonce": uuid4().hex, "type_publication": operation}
        text = "\n\n".join((
            draft_tr("review", language), escape(version["name"][:300]),
            tr("master_version", language) + " " + str(version["version"]), draft_tr("note", language),
        ))
        rows.append([shell.button(draft_tr("confirm", language), cb(view, "typepub_confirm"))])
        rows.append([shell.button(tr("cancel", language), cb(view, "typepub_list"))])
        await show(event, state, saved, view, text, rows + navigation_rows(view))
        return
    if action == "typepub_review" and phase == "orgtype_card" and not pending:
        item = view["orgtype_selected"]
        before = view["orgtype_version"]
        if before["status"] != "DRAFT" or item["latest_version"]["status"] != "DRAFT":
            return
        work_id = item["work_type"]["id"]
        version_id = item["latest_version"]["version_id"]
        draft = await api.get_org_type(
            work_type_id=UUID(work_id), version_id=UUID(version_id), status="DRAFT", **binding(view),
        )
        version = draft["version"]
        if version != before or draft["language"] != language:
            await org_type_card(event, state, saved, view, api, item, offset=view["orgtype_offset"])
            return
        try:
            params = [OrganizationWorkTypeParameterInput.model_validate(
                {k: v for k, v in row.items() if k != "id"}
            ) for row in draft["parameters"]]
            validate_work_type_parameter_conditions(params)
            for param in params:
                validate_survey_schema_for_publication(param.validation_schema, allow_boolean=True)
        except (ValueError, ArithmeticError, ConstructionOnboardingValidationError):
            await show(event, state, saved, view, tr("fact_invalid", language), [
                [shell.button(tr("org_types", language), cb(view, "orgtype_return"))],
                *navigation_rows(view),
            ])
            return
        operation = {
            "work_type_id": work_id, "version_id": version_id, "version": version["version"],
            "expected_row_version": version["row_version"], "key": str(uuid4()),
        }
        view = {**view, "phase": "typepub_review", "nonce": uuid4().hex, "type_publication": operation}
        text = "\n".join((
            escape(version["name"][:300]), tr("master_version", language) + " " + str(version["version"]),
            phase_text(version["survey_phase_code"], language),
            tr("active" if draft["work_type"]["active"] else "inactive", language),
            tr("master_parameters", language) + " · " + str(len(params)),
        ))
        add("confirm", "typepub_confirm")
        rows.append([shell.button(tr("cancel", language), cb(view, "typepub_list"))])
        await show(event, state, saved, view, text, rows + navigation_rows(view))
        return
    if action == "typepub_confirm" and phase == "typepub_review" and not pending:
        operation = deepcopy(view["type_publication"])
    elif action == "typepub_retry" and phase in ("typepub_pending", "orgtype_list") and pending:
        operation = pending
    else:
        return
    if snapshot(await state.get_data()) != saved:
        return
    operations[owner] = operation
    view = {**view, "phase": "typepub_pending", "nonce": uuid4().hex}
    await state.update_data(**{VIEW: view, TYPE_PUBLICATIONS: operations})
    saved = {**saved, VIEW: deepcopy(view), TYPE_PUBLICATIONS: deepcopy(operations)}
    if snapshot(await state.get_data()) != saved:
        return
    try:
        if operation.get("revision"):
            created = await api.create_org_revision(
                work_type_id=UUID(operation["work_type_id"]), base_version_id=UUID(operation["version_id"]),
                base_version=operation["version"], expected_work_type_row_version=operation["root_version"],
                key=UUID(operation["key"]), **binding(view),
            )
        else:
            await api.publish_org_type(
                work_type_id=UUID(operation["work_type_id"]), version_id=UUID(operation["version_id"]),
                version=operation["version"], expected_row_version=operation["expected_row_version"],
                key=UUID(operation["key"]), **binding(view),
            )
    except Exception as error:
        status = getattr(error, "status_code", None)
        code = getattr(error, "code", None)
        if status not in (400, 404, 422) and code != "ROW_VERSION_CONFLICT":
            translate = draft_tr if operation.get("revision") else publication_tr
            rows.append([shell.button(translate("retry", language), cb(view, "typepub_retry"))])
            await show(event, state, saved, view, translate("pending", language),
                       rows + navigation_rows(view))
            return
        view = {**view, "phase": "typepub_blocked"}
        text = tr("master_conflict", language) if operation.get("revision") else publication_tr("blocked", language)
    else:
        view = {**view, "phase": "typepub_done"}
        if operation.get("revision"):
            latest = {"version_id": created["version_id"], "status": "DRAFT"}
            text = draft_tr("created", language) + "\n\n" + tr("master_version", language) + " " + str(created["version"])
            rows.append([shell.button(draft_tr("open_created", language), cb(view, "typepub_open"))])
        else:
            latest = {"version_id": operation["version_id"], "status": "PUBLISHED"}
            text = publication_tr("saved", language)
            add("open", "typepub_open")
        view["result_type"] = {"work_type": {"id": operation["work_type_id"]}, "latest_version": latest}
    if snapshot(await state.get_data()) != saved:
        return
    operations.pop(owner)
    await state.update_data(**{TYPE_PUBLICATIONS: operations})
    saved = {**saved, TYPE_PUBLICATIONS: deepcopy(operations)}
    rows.append([shell.button(tr("org_types", language), cb(view, "typepub_list"))])
    await show(event, state, saved, view, text, rows + navigation_rows(view))


async def org_type_action(event, state, saved, view, api, action):
    phase = view["phase"]
    if phase == "types_home" and action in ("orgtype_open", "orgtype_published"):
        view = {**view, "orgtype_published_only": action == "orgtype_published", "type_filters": {}}
        await org_type_list(event, state, saved, view, api)
    elif phase == "orgtype_list":
        if action == "orgtype_home":
            await work_types_home(event, state, saved, view)
        elif action == "orgtype_first":
            await org_type_list(event, state, saved, view, api)
        elif action == "orgtype_next" and view["orgtype_next"] is not None:
            await org_type_list(event, state, saved, view, api, cursor=view["orgtype_next"])
        else:
            for index, item in enumerate(view["orgtype_items"]):
                if action == f"orgtype_pick{index}" and item["latest_version"] is not None:
                    await org_type_card(event, state, saved, view, api, item)
                    break
    elif phase == "orgtype_card":
        offset = view["orgtype_offset"]
        if action == "orgtype_return":
            await org_type_list(event, state, saved, view, api, cursor=view["orgtype_cursor"])
        elif action == "orgtype_prev_params" and offset >= PAGE_SIZE:
            await org_type_card(event, state, saved, view, api, view["orgtype_selected"], offset=offset - PAGE_SIZE)
        elif action == "orgtype_next_params" and view["orgtype_more"]:
            await org_type_card(event, state, saved, view, api, view["orgtype_selected"], offset=offset + PAGE_SIZE)


ORG_COPY_PHASES = (
    "orgcopy_code", "orgcopy_language", "orgcopy_name", "orgcopy_category",
    "orgcopy_phase", "orgcopy_active", "orgcopy_review", "orgcopy_done",
)


async def start_own_type(event, state, saved, view, api):
    result = await api.read(**binding(view))
    languages = [
        (option["code"], option["native_name"] or option["label"])
        for option in result["item"]["languages"]
    ]
    if not languages:
        raise ValueError("Work type languages are missing.")
    seed = {
        "source_master_work_type_id": None,
        "parameters": [],
        "version": {
            "applicable_area_types": [],
            "applicable_element_types": [],
            "appearance_rule": None,
            "structural_risk": "NONE",
            "requires_engineer_rule": None,
            "requires_design_rule": None,
            "photo_policy": "NONE",
        },
    }
    draft = {
        **view, "language": result["language"], "orgcopy_seed": seed,
        "orgcopy_fields": {}, "orgcopy_languages": languages,
        "orgcopy_offset": 0, "orgcopy_attempted": False,
        "orgcopy_code_conflict": False, "orgtype_published_only": False,
    }
    await org_copy_screen(event, state, saved, draft, phase="orgcopy_code")


def own_type_choices(view, phase):
    if phase == "orgcopy_language":
        return view["orgcopy_languages"]
    return [(code, phase_text(code, view["language"])) for code in PHASES]


async def own_type_choice(event, state, saved, view, action):
    phase = view["phase"]
    options = own_type_choices(view, phase)
    offset = view["orgcopy_offset"]
    if action == "orgcopy_prev" and offset >= PAGE_SIZE:
        offset -= PAGE_SIZE
    elif action == "orgcopy_next" and offset + PAGE_SIZE < len(options):
        offset += PAGE_SIZE
    else:
        for index, (value, label) in enumerate(options[offset:offset + PAGE_SIZE]):
            if action != f"orgcopy_pick{index}":
                continue
            choosing_language = phase == "orgcopy_language"
            field = "source_language" if choosing_language else "survey_phase_code"
            seed = view["orgcopy_seed"]
            draft = {
                **view, "orgcopy_offset": 0,
                "orgcopy_seed": {
                    **seed, "version": {**seed["version"], field: value},
                },
            }
            if choosing_language:
                draft["orgcopy_language_label"] = label
            await org_copy_screen(
                event, state, saved, draft,
                phase="orgcopy_name" if choosing_language else "orgcopy_active",
            )
            return
        return
    await org_copy_screen(event, state, saved, {**view, "orgcopy_offset": offset}, phase=phase)


async def org_copy_screen(event, state, saved, view, *, phase, notice=None):
    language = view["language"]
    view = {**view, "phase": phase, "nonce": uuid4().hex}
    seed, fields = view["orgcopy_seed"], view["orgcopy_fields"]
    own = seed["source_master_work_type_id"] is None
    lines = [tr("orgcopy_new" if own else "orgcopy_start", language)]
    if not own:
        lines.extend(("", escape(seed["version"]["name"][:220])))
        lines.append(tr("master_version", language) + " " + str(view["orgcopy_version"]))
    if phase == "orgcopy_name":
        label = view["orgcopy_language_label"] if own else seed["version"]["source_language"]
        lines.extend(("", tr("orgcopy_new_name" if own else phase, language), escape(label)))
    elif phase == "orgcopy_category":
        lines.extend(("", tr("orgedit_input_category_code", language)))
    elif phase in ("orgcopy_language", "orgcopy_phase"):
        key = "source_language" if phase == "orgcopy_language" else "work_phase_code"
        lines.extend(("", tr(key, language)))
    elif phase == "orgcopy_review":
        lines.extend(("", escape(fields["name"]), tr("orgcopy_code_label", language) + " " + escape(fields["code"])))
        if own:
            version = seed["version"]
            lines.extend((
                tr("source_language", language) + ": " + escape(view["orgcopy_language_label"]),
                tr("orgedit_category", language) + ": " + escape(version["category_code"]),
                tr("work_phase_code", language) + ": " + phase_text(version["survey_phase_code"], language),
            ))
        lines.append(tr("active" if fields["active"] else "inactive", language))
        lines.append(f"{tr('master_parameters', language)}: {len(seed['parameters'])}")
    elif phase == "orgcopy_done":
        lines.extend(("", escape(fields["name"]), tr(phase, language)))
    else:
        lines.extend(("", tr(phase, language)))
    if notice:
        lines.extend(("", tr(notice, language)))
    rows = []
    if phase in ("orgcopy_language", "orgcopy_phase"):
        options = own_type_choices(view, phase)
        offset = view["orgcopy_offset"]
        for index, (_, label) in enumerate(options[offset:offset + PAGE_SIZE]):
            rows.append([shell.button(" ".join(label.split())[:80], cb(view, f"orgcopy_pick{index}"))])
        navigation = []
        if offset:
            navigation.append(shell.button(tr("previous", language), cb(view, "orgcopy_prev")))
        if offset + PAGE_SIZE < len(options):
            navigation.append(shell.button(tr("next", language), cb(view, "orgcopy_next")))
        if navigation:
            rows.append(navigation)
    if phase == "orgcopy_active":
        rows.append([
            shell.button(tr("active", language), cb(view, "orgcopy_on")),
            shell.button(tr("inactive", language), cb(view, "orgcopy_off")),
        ])
    if phase == "orgcopy_review":
        action = "retry" if view.get("orgcopy_attempted") else "save"
        rows.append([shell.button(tr(action, language), cb(view, "orgcopy_save"))])
        if notice == "orgcopy_duplicate":
            rows.append([shell.button(tr("orgcopy_change_code", language), cb(view, "orgcopy_recode"))])
    if phase == "orgcopy_done":
        rows.append([shell.button(tr("orgcopy_open", language), cb(view, "orgcopy_open"))])
        rows.append([shell.button(tr("org_types", language), cb(view, "orgcopy_list"))])
    elif not view.get("orgcopy_attempted"):
        rows.append([shell.button(tr("cancel", language), cb(view, "orgcopy_cancel"))])
    await show(event, state, saved, view, "\n".join(lines), rows + navigation_rows(view))


async def org_copy_action(event, state, saved, view, api, action):
    phase = view["phase"]
    if phase == "types_home" and action == "orgcopy_new":
        await start_own_type(event, state, saved, view, api)
    elif phase == "master_card" and action == "orgcopy_start":
        item = view["master_selected"]
        result = await api.org_type_seed(
            work_type_id=UUID(item["work_type_id"]), version_id=UUID(item["version_id"]), **binding(view),
        )
        view = {
            **view, "language": result["language"], "orgcopy_seed": result["seed"],
            "orgcopy_version": result["source_version"], "orgcopy_fields": {}, "orgcopy_attempted": False,
        }
        await org_copy_screen(event, state, saved, view, phase="orgcopy_code")
    elif phase not in ORG_COPY_PHASES:
        return
    elif phase in ("orgcopy_language", "orgcopy_phase") and action.startswith("orgcopy_") and action != "orgcopy_cancel":
        await own_type_choice(event, state, saved, view, action)
    elif phase == "orgcopy_active" and action in ("orgcopy_on", "orgcopy_off"):
        fields = {**view["orgcopy_fields"], "active": action == "orgcopy_on"}
        view = {**view, "orgcopy_fields": fields, "orgcopy_key": str(uuid4())}
        await org_copy_screen(event, state, saved, view, phase="orgcopy_review")
    elif phase == "orgcopy_review" and action == "orgcopy_save":
        await save_org_copy(event, state, saved, view, api)
    elif phase == "orgcopy_review" and action == "orgcopy_recode" and view.get("orgcopy_code_conflict"):
        fields = {key: value for key, value in view["orgcopy_fields"].items() if key != "code"}
        draft = {**view, "orgcopy_fields": fields, "orgcopy_attempted": False, "orgcopy_code_conflict": False}
        await org_copy_screen(event, state, saved, draft, phase="orgcopy_code")
    elif phase == "orgcopy_done" and action == "orgcopy_open":
        await org_type_card(event, state, saved, {**view, "orgtype_cursor": None}, api, view["orgcopy_created"])
    elif phase == "orgcopy_done" and action == "orgcopy_list":
        await org_type_list(
            event, state, saved, {**view, "type_filters": {}, "orgtype_published_only": False}, api,
        )
    elif action == "orgcopy_cancel" and not view.get("orgcopy_attempted"):
        if view["orgcopy_seed"]["source_master_work_type_id"] is None:
            await work_types_home(event, state, saved, view)
        else:
            await master_card(event, state, saved, view, api, view["master_selected"], offset=view["master_offset"])


async def save_org_copy(event, state, saved, view, api):
    if snapshot(await state.get_data()) != saved:
        return
    fields, seed = view["orgcopy_fields"], view["orgcopy_seed"]
    payload = {
        **seed, "code": fields["code"], "active": fields["active"],
        "version": {**seed["version"], "name": fields["name"]},
    }
    view = {**view, "orgcopy_attempted": True, "orgcopy_code_conflict": False}
    await state.update_data(**{VIEW: view})
    saved = {**saved, VIEW: deepcopy(view)}
    if snapshot(await state.get_data()) != saved:
        return
    try:
        created = await api.create_org_type(payload=payload, key=UUID(view["orgcopy_key"]), **binding(view))
    except Exception as error:
        duplicate = getattr(error, "code", None) == "WORK_TYPE_CODE_CONFLICT"
        view = {**view, "orgcopy_code_conflict": duplicate}
        notice = "orgcopy_duplicate" if duplicate else import_notice(error, fallback="pending")
        await org_copy_screen(event, state, saved, view, phase="orgcopy_review", notice=notice)
        return
    view = {**view, "language": created["language"], "orgcopy_created": {
        "work_type": {"id": created["work_type_id"]},
        "latest_version": {"version_id": created["version_id"], "status": created["status"]},
    }}
    await org_copy_screen(event, state, saved, view, phase="orgcopy_done")


ORG_EDIT_FIELDS = {"name": "rename", "category_code": "orgedit_category", "survey_phase_code": "work_phase_code"}
ORG_EDIT_PHASES = ("orgedit_fields", "orgedit_input", "orgedit_phase", "orgedit_review", "orgedit_blocked")


async def org_edit_screen(event, state, saved, view, *, phase, notice=None):
    language = view["language"]
    version = view["orgtype_version"]
    view = {**view, "phase": phase, "nonce": uuid4().hex}
    lines = [tr("orgedit_title", language), escape(version["name"][:240]), ""]
    rows = []

    def add(label, action):
        rows.append([shell.button(tr(label, language), cb(view, action))])

    if phase == "orgedit_fields":
        add("rename", "orgedit_name")
        add("orgedit_category", "orgedit_category")
        add("change_phase", "orgedit_phase")
    elif phase == "orgedit_input":
        lines.append(tr("orgedit_input_" + view["orgedit_field"], language))
    elif phase == "orgedit_phase":
        lines.append(tr("work_phase_code", language))
        offset = view["orgedit_offset"]
        for index, code in enumerate(PHASES[offset:offset + PAGE_SIZE]):
            rows.append([shell.button(phase_text(code, language), cb(view, f"orgedit_pick{index}"))])
        if offset:
            add("previous", "orgedit_prev")
        if offset + PAGE_SIZE < len(PHASES):
            add("next", "orgedit_next")
    elif phase == "orgedit_review":
        field, value = next(iter(view["orgedit_fields"].items()))
        old = version[field]
        if field == "survey_phase_code":
            old, value = phase_text(old, language), phase_text(value, language)
        lines.extend((tr(ORG_EDIT_FIELDS[field], language), escape(str(old)[:300]) + " → " + escape(str(value))))
        add("retry" if view.get("orgedit_attempted") else "save", "orgedit_save")

    if notice:
        lines.extend(("", tr(notice, language)))
    if phase == "orgedit_fields":
        add("previous", "orgedit_back")
    elif phase in ("orgedit_input", "orgedit_phase", "orgedit_review") and not view.get("orgedit_attempted"):
        add("cancel", "orgedit_cancel")
    else:
        add("orgedit_refresh", "orgedit_back")
    await show(event, state, saved, view, "\n".join(lines), rows + navigation_rows(view))


async def review_org_edit(event, state, saved, view, value):
    draft = {
        **view, "orgedit_fields": {view["orgedit_field"]: value},
        "orgedit_key": str(uuid4()), "orgedit_attempted": False,
    }
    await org_edit_screen(event, state, saved, draft, phase="orgedit_review")


async def org_edit_action(event, state, saved, view, api, action):
    phase = view["phase"]
    if phase == "orgtype_card" and action == "orgedit_open" and view["orgtype_version"]["status"] == "DRAFT":
        await org_edit_screen(event, state, saved, {**view, "orgedit_attempted": False}, phase="orgedit_fields")
    elif phase not in ORG_EDIT_PHASES:
        return
    elif action == "orgedit_back":
        await org_type_card(event, state, saved, view, api, view["orgtype_selected"], offset=view["orgtype_offset"])
    elif action == "orgedit_cancel" and not view.get("orgedit_attempted"):
        await org_edit_screen(event, state, saved, view, phase="orgedit_fields")
    elif phase == "orgedit_fields" and action in ("orgedit_name", "orgedit_category"):
        field = "name" if action == "orgedit_name" else "category_code"
        await org_edit_screen(event, state, saved, {**view, "orgedit_field": field}, phase="orgedit_input")
    elif phase == "orgedit_fields" and action == "orgedit_phase":
        draft = {**view, "orgedit_field": "survey_phase_code", "orgedit_offset": 0}
        await org_edit_screen(event, state, saved, draft, phase="orgedit_phase")
    elif phase == "orgedit_phase":
        offset = view["orgedit_offset"]
        if action == "orgedit_next" and offset + PAGE_SIZE < len(PHASES):
            await org_edit_screen(event, state, saved, {**view, "orgedit_offset": offset + PAGE_SIZE}, phase=phase)
        elif action == "orgedit_prev" and offset >= PAGE_SIZE:
            await org_edit_screen(event, state, saved, {**view, "orgedit_offset": offset - PAGE_SIZE}, phase=phase)
        else:
            for index, code in enumerate(PHASES[offset:offset + PAGE_SIZE]):
                if action == f"orgedit_pick{index}":
                    await review_org_edit(event, state, saved, view, code)
                    break
    elif phase == "orgedit_review" and action == "orgedit_save":
        await save_org_edit(event, state, saved, view, api)


async def save_org_edit(event, state, saved, view, api):
    if snapshot(await state.get_data()) != saved:
        return
    view = {**view, "orgedit_attempted": True}
    await state.update_data(**{VIEW: view})
    saved = {**saved, VIEW: deepcopy(view)}
    if snapshot(await state.get_data()) != saved:
        return
    try:
        result = await api.edit_org_definition(
            work_type_id=UUID(view["orgtype_selected"]["work_type"]["id"]), current=view["orgtype_version"],
            fields=view["orgedit_fields"], key=UUID(view["orgedit_key"]), **binding(view),
        )
    except Exception as error:
        conflict = getattr(error, "code", None) == "ROW_VERSION_CONFLICT"
        phase = "orgedit_blocked" if conflict else "orgedit_review"
        notice = "master_conflict" if conflict else import_notice(error, fallback="pending")
        await org_edit_screen(event, state, saved, view, phase=phase, notice=notice)
        return
    updated = {**view, "language": result["language"], "orgtype_version": result["version"], "orgedit_attempted": False}
    await org_edit_screen(event, state, saved, updated, phase="orgedit_fields", notice="master_saved")


def price_amount(value, currency, *, limit=850):
    display = value if len(value) <= limit else value[:limit - 1] + "…"
    return display + " " + currency


async def work_prices_screen(callback, state, saved, view, api, *, cursor=None):
    book = view["book"]
    result = await api.list_work_prices(book_id=UUID(book["id"]), cursor=cursor, **binding(view))
    language = result["language"]
    view = {
        **view, "language": language, "phase": "work_prices", "nonce": uuid4().hex,
        "price_ids": [item["id"] for item in result["items"]],
        "price_cursor": cursor, "price_next": result["next_cursor"],
        "price_can_edit": result.get("can_edit") is True,
        "price_can_change_model": result.get("can_edit_cost") is True,
        "price_entry_mode": "fixed",
    }
    text = tr("work_prices", language) + "\n\n" + escape(book["name"][:300])
    rows = [
        [shell.button(
            " ".join(item["name"].split())[:55] + " · " + price_amount(item["price"], item["currency"], limit=27),
            cb(view, "price" + str(index)),
        )]
        for index, item in enumerate(result["items"])
    ]
    if not rows:
        text += "\n\n" + tr("work_prices_empty", language)
    if view["price_can_edit"]:
        rows.insert(0, [shell.button(tr("add_fixed_price", language), cb(view, "add_fixed_price"))])
    if view["price_can_change_model"]:
        rows.insert(1, [shell.button(tr("add_cost_plus", language), cb(view, "add_cost_plus"))])
    if result["original"]:
        text += "\n\n" + tr("original", language)
    if view["price_next"] is not None:
        rows.append([shell.button(tr("next", language), cb(view, "prices_next"))])
    if cursor is not None:
        rows.append([shell.button(tr("first", language), cb(view, "prices_first"))])
    rows.append([shell.button(tr("book_back", language), cb(view, "price_book"))])
    await show(callback, state, saved, view, text, rows + navigation_rows(view))


async def work_price_card(callback, state, saved, view, api, price_id):
    result = await api.get_work_price(book_id=UUID(view["book"]["id"]), price_id=price_id, **binding(view))
    item, cost = result["item"], result["cost"]
    language = result["language"]
    view = {
        **view, "language": language, "phase": "work_price", "nonce": uuid4().hex,
        "price_can_edit": result.get("can_edit") is True and (cost is None or cost["pricing_model"] == "FIXED_SELL_PRICE"),
        "price_can_edit_cost": result.get("can_edit_cost") is True and cost is not None and cost["pricing_model"] == "FIXED_SELL_PRICE",
        "editing_fixed_cost": False, "price_entry_mode": "fixed",
        "price_can_change_model": result.get("can_edit_cost") is True and cost is not None,
        "price_target": {
            "item_id": item["id"], "work_item_id": item["organization_work_item_id"], "name": result["name"],
            "unit": result["unit"], "currency": item["currency"],
            "row_version": item["row_version"], "old_price": item["base_sell_price"],
            "old_cost": cost["internal_cost_unit"] if cost is not None else None,
            "model": cost["pricing_model"] if cost is not None else None,
        },
    }
    currency = item["currency"]
    text = (
        tr("work_prices", language) + " · " + escape(view["book"]["name"][:300])
        + "\n\n" + escape(result["name"][:300])
        + "\n" + tr("unit", language) + ": " + escape(result["unit"])
        + "\n" + tr("base_sell_price", language) + ": " + price_amount(item["base_sell_price"], currency)
    )
    if cost is not None:
        model = "cost_plus" if cost["pricing_model"] == "COST_PLUS" else "fixed_sell_price"
        text += "\n\n" + tr(model, language)
        value = cost["internal_cost_unit"]
        text += "\n" + tr("work_cost", language) + ": " + (
            price_amount(value, currency) if value is not None else "—"
        )
        if cost["markup_percent"] is not None:
            text += "\n" + tr("work_markup", language) + ": " + price_amount(cost["markup_percent"], "%")
    if result["original"]:
        text += "\n\n" + tr("original", language)
    rows = [[shell.button(tr("work_prices", language), cb(view, "work_prices"))]]
    if view["price_can_edit"]:
        rows.insert(0, [shell.button(tr("edit_fixed_price", language), cb(view, "edit_fixed_price"))])
    if view["price_can_edit_cost"]:
        rows.insert(0, [shell.button(tr("edit_fixed_cost", language), cb(view, "edit_fixed_cost"))])
    if view["price_can_change_model"]:
        rows.insert(0, [shell.button(tr("edit_cost_plus", language), cb(view, "edit_cost_plus"))])
        if cost["pricing_model"] == "COST_PLUS":
            rows.insert(1, [shell.button(tr("switch_fixed_price", language), cb(view, "switch_fixed_price"))])
    await show(callback, state, saved, view, text, rows + navigation_rows(view))


async def price_work_picker(callback, state, saved, view, api, *, cursor=None):
    result = await api.list_items(cursor=cursor, **binding(view))
    language = result["language"]
    view = {
        **view, "language": language, "phase": "price_work_picker", "nonce": uuid4().hex,
        "price_can_edit": result.get("can_edit") is True,
        "price_can_change_model": result.get("can_edit_cost") is True,
        "price_work_ids": [item["id"] for item in result["items"]],
        "price_work_next": result["next_cursor"], "price_work_cursor": cursor,
    }
    title = "add_cost_plus" if view.get("price_entry_mode") == "cost_plus" else "add_fixed_price"
    text = tr(title, language) + "\n\n" + escape(view["book"]["name"][:300])
    rows = []
    if can_write_reviewed_price(view):
        text += "\n\n" + tr("choose_priced_work", language)
        rows = [
            [shell.button(" ".join(item["name"].split())[:80], cb(view, "price_work" + str(index)))]
            for index, item in enumerate(result["items"])
        ]
        if not rows:
            text += "\n\n" + tr("empty", language)
        if result["original"]:
            text += "\n\n" + tr("original", language)
        if view["price_work_next"] is not None:
            rows.append([shell.button(tr("next", language), cb(view, "price_works_next"))])
        if cursor is not None:
            rows.append([shell.button(tr("first", language), cb(view, "price_works_first"))])
    else:
        text += "\n\n" + tr("denied", language)
    rows.append([shell.button(tr("cancel", language), cb(view, "price_cancel"))])
    await show(callback, state, saved, view, text, rows)


async def new_work_price(callback, state, saved, view, api, work_id):
    book = await api.get_book(book_id=UUID(view["book"]["id"]), **binding(view))
    work = await api.get_item(item_id=work_id, **binding(view))
    if not book.get("can_edit") or not work.get("can_edit") or book["language"] != work["language"]:
        raise ValueError("Work price context changed.")
    if view.get("price_entry_mode") == "cost_plus" and work.get("can_edit_cost") is not True:
        raise ValueError("Work cost authority changed.")
    view = {
        **view, "language": book["language"], "book": book["item"], "editing_fixed_cost": False,
        "price_target": {
            "item_id": None, "work_item_id": str(work_id), "name": work["name"],
            "unit": work["unit"], "currency": book["item"]["currency"],
        },
    }
    if view.get("price_entry_mode") == "cost_plus":
        await cost_plus_form(callback, state, saved, view)
    else:
        await fixed_price_form(callback, state, saved, view)


def can_write_reviewed_price(view):
    if view.get("price_entry_mode") in ("cost_plus", "switch_fixed"):
        return view.get("price_can_change_model") is True
    return view.get("price_can_edit_cost" if view.get("editing_fixed_cost") else "price_can_edit") is True


async def cost_plus_form(event, state, saved, view, *, cost=None, markup=None):
    language = view["language"]
    target = view["price_target"]
    currency = target["currency"]
    view = {**view, "phase": "price_review" if markup is not None else "price_input",
            "nonce": uuid4().hex, "price_cost": cost}
    text = (
        tr("cost_plus", language) + "\n\n" + escape(view["book"]["name"][:300])
        + "\n" + escape(target["name"][:300]) + " · " + escape(target["unit"][:160])
    )
    rows = []
    if cost is None:
        text += "\n\n" + tr("fixed_cost_prompt", language) + " · " + currency
    else:
        text += "\n\n" + tr("work_cost", language) + ": " + price_amount(cost, currency)
        if markup is None:
            text += "\n" + tr("markup_prompt", language)
        else:
            sale = cost_plus_sale(cost, markup)
            text += (
                "\n" + tr("work_markup", language) + ": " + price_amount(markup, "%")
                + "\n" + tr("base_sell_price", language) + ": " + price_amount(format(sale, "f"), currency)
            )
            body = {
                "pricing_model": "COST_PLUS", "internal_cost_unit": cost,
                "markup_percent": markup, "expected_currency": currency,
            }
            if target["item_id"] is None:
                body["organization_work_item_id"] = target["work_item_id"]
            else:
                body["expected_row_version"] = target["row_version"]
            view["fields"] = body
            rows.append([shell.button(tr("save", language), cb(view, "save"))])
    rows.append([shell.button(tr("cancel", language), cb(view, "price_cancel"))])
    await show(event, state, saved, view, text, rows)


async def fixed_price_form(event, state, saved, view, *, amount=None, clear_cost=False):
    language = view["language"]
    target = view["price_target"]
    currency = target["currency"]
    editing_cost = view.get("editing_fixed_cost") is True
    reviewing = amount is not None or clear_cost
    view = {**view, "phase": "price_review" if reviewing else "price_input", "nonce": uuid4().hex}
    switching = view.get("price_entry_mode") == "switch_fixed"
    title = "edit_fixed_cost" if editing_cost else ("edit_fixed_price" if target["item_id"] is not None else "add_fixed_price")
    if switching:
        title = "switch_fixed_price"
    text = (
        tr(title, language) + "\n\n" + escape(view["book"]["name"][:300])
        + "\n" + escape(target["name"][:300]) + " · " + escape(target["unit"][:160])
    )
    rows = []
    if not reviewing:
        prompt = "fixed_cost_prompt" if editing_cost else "fixed_price_prompt"
        text += "\n\n" + tr(prompt, language) + " · " + currency
        if editing_cost and target["old_cost"] is not None:
            rows.append([shell.button(tr("clear_fixed_cost", language), cb(view, "clear_fixed_cost"))])
    elif editing_cost:
        view["fields"] = {
            "internal_cost_unit": amount, "expected_currency": currency, "expected_row_version": target["row_version"],
        }
        current = "—" if target["old_cost"] is None else price_amount(target["old_cost"], currency)
        proposed = "—" if amount is None else price_amount(amount, currency)
        text += "\n\n" + tr("work_cost", language) + ": " + current + " → " + proposed
        rows.append([shell.button(tr("save", language), cb(view, "save"))])
    else:
        body = {"base_sell_price": amount, "expected_currency": currency}
        if switching:
            body["pricing_model"] = "FIXED_SELL_PRICE"
        if target["item_id"] is None:
            body["organization_work_item_id"] = target["work_item_id"]
            price_line = price_amount(amount, currency)
        else:
            body["expected_row_version"] = target["row_version"]
            price_line = price_amount(target["old_price"], currency) + " → " + price_amount(amount, currency)
        view["fields"] = body
        text += "\n\n" + tr("base_sell_price", language) + ": " + price_line
        rows.append([shell.button(tr("save", language), cb(view, "save"))])
    rows.append([shell.button(tr("cancel", language), cb(view, "price_cancel"))])
    await show(event, state, saved, view, text, rows)


async def card(callback, state, saved, view, api, item_id):
    result = await api.get_item(item_id=item_id, **binding(view))
    language = result["language"]
    view = {**view, "language": language, "nonce": uuid4().hex, "phase": "card", "creating": False}
    text = (
        tr("items", language) + "\n\n" + escape(result["name"][:300])
        + "\n" + tr("unit", language) + ": " + escape(result["unit"])
        + "\n" + tr("active" if result["active"] else "inactive", language)
    )
    phase = (result.get("item") or {}).get("work_phase_code")
    if phase is not None:
        text += "\n" + tr("work_phase_code", language) + ": " + phase_text(phase, language)
    if result["original"]:
        text += "\n\n" + tr("original", language)
    rows = [[shell.button(tr("items", language), cb(view, "list"))]]
    view["can_edit"] = result.get("can_edit") is True
    if view["can_edit"]:
        view["item"] = result["item"]
        status = "disable" if result["active"] else "enable"
        rows[0:0] = [[shell.button(tr("rename", language), cb(view, "rename")),
                      shell.button(tr(status, language), cb(view, "toggle"))]]
        rows.insert(1, [
            shell.button(tr("change_unit", language), cb(view, "unit")),
            shell.button(tr("change_phase", language), cb(view, "phase")),
        ])
    await show(callback, state, saved, view, text, rows + navigation_rows(view))


async def open_catalog(callback, state, saved, parent, service):
    data = await state.get_data()
    if not shell.unchanged(data, saved) or parent.get("phase") != "menu":
        return
    view = {key: parent[key] for key in ("telegram_user_id", "tenant_id", "actor_user_id", "language", "menu_id")}
    await list_items(callback, state, snapshot(data), view, WorkCatalogBotApi(service))


def slot(view):
    return view["tenant_id"] + ":" + view["actor_user_id"]


def pending_rows(view):
    language = view["language"]
    return [
        [shell.button(tr("retry", language), cb(view, "retry"))],
        *navigation_rows(view),
    ]


async def edit_form(event, state, saved, view, fields=None, *, choice_label=None):
    language = view["language"]
    view = {**view, "nonce": uuid4().hex, "phase": "input" if fields is None else "review"}
    rows = [[shell.button(tr("cancel", language), cb(view, "cancel"))]]
    if fields is None:
        text = tr("enter_name", language) + "\n\n" + escape(view["item"]["name"][:300])
    else:
        view["fields"] = fields
        if choice_label is not None:
            key = view["edit_key"]
            title = tr(CREATE_LABEL_KEYS.get(key, key), language)
            value = title + "\n" + escape(view["edit_labels"][key]) + " → " + escape(choice_label)
        elif "name" in fields:
            value = escape(fields["name"])
        else:
            value = tr("active" if fields["active"] else "inactive", language)
        text = tr("review", language) + "\n\n" + value
        rows.insert(0, [shell.button(tr("save", language), cb(view, "save"))])
    await show(event, state, saved, view, text, rows)



CREATE_STEPS = ("source_language", "name", "unit_code", "work_phase_code", "active")
CREATE_LABEL_KEYS = {"active": "status_label", "unit_code": "unit"}
EDIT_CHOICES = {"unit": "unit_code", "phase": "work_phase_code"}


def choice_buttons(view, options):
    offset = view["offset"]
    buttons = [
        [shell.button(" ".join(label.split())[:80], cb(view, "pick" + str(index)))]
        for index, (_, label) in enumerate(options[offset:offset + PAGE_SIZE])
    ]
    navigation = []
    if offset:
        navigation.append(shell.button("←", cb(view, "choices_prev")))
    if offset + PAGE_SIZE < len(options):
        navigation.append(shell.button("→", cb(view, "choices_next")))
    if navigation:
        buttons.append(navigation)
    return buttons


async def show_edit_choices(event, state, saved, view, *, offset=0):
    language = view["language"]
    key = view["edit_key"]
    view = {**view, "phase": "choose", "offset": offset, "nonce": uuid4().hex}
    text = tr(CREATE_LABEL_KEYS.get(key, key), language) + "\n\n" + escape(view["edit_labels"][key])
    rows = choice_buttons(view, view["options"][key])
    rows.append([shell.button(tr("cancel", language), cb(view, "cancel"))])
    await show(event, state, saved, view, text, rows)


async def open_edit_choices(callback, state, saved, view, api, key):
    language = view["language"]
    if key == "unit_code":
        catalog = await api.unit_options(**binding(view))
        language = catalog["language"]
        options = catalog["options"]
        current = next((label for value, label in options if value == view["item"][key]), None)
        if current is None:
            raise ValueError("Current work unit is missing from the catalog.")
    else:
        options = [(code, phase_text(code, language)) for code in PHASES]
        current = phase_text(view["item"][key], language)

    view = {
        **view, "language": language, "edit_key": key,
        "edit_labels": {key: current}, "options": {key: options},
    }
    await show_edit_choices(callback, state, saved, view)


async def creation_form(event, state, saved, view, *, step=0, offset=0):
    language = view["language"]
    view = {**view, "nonce": uuid4().hex, "step": step, "offset": offset}
    rows = [[shell.button(tr("cancel", language), cb(view, "cancel"))]]
    fields = view["fields"]
    labels = view["labels"]
    if step == len(CREATE_STEPS):
        view["phase"] = "review"
        text = tr("create_review", language) + "\n\n" + escape(fields["name"])
        for key in ("source_language", "unit_code", "work_phase_code", "active"):
            text += "\n" + tr(CREATE_LABEL_KEYS.get(key, key), language) + ": " + escape(labels[key])
        rows.insert(0, [shell.button(tr("save", language), cb(view, "save"))])
    else:
        key = CREATE_STEPS[step]
        text = tr("create", language) + "\n\n"
        if key == "name":
            view["phase"] = "input"
            text += tr("create_name", language) + "\n" + escape(labels["source_language"])
        else:
            view["phase"] = "choose"
            text += tr(CREATE_LABEL_KEYS.get(key, key), language)
            rows[0:0] = choice_buttons(view, view["options"][key])
    await show(event, state, saved, view, text, rows)


async def create_work(callback, state, saved, view, api):
    result = await api.creation_options(**binding(view))
    language = result["language"]
    options = {
        **result["options"],
        "work_phase_code": [(code, phase_text(code, language)) for code in PHASES],
        "active": [(True, tr("active", language)), (False, tr("inactive", language))],
    }
    options = {
        key: [(value, " ".join(label.split())[:80]) for value, label in choices]
        for key, choices in options.items()
    }
    if any(not choices or any(not label for _, label in choices) for choices in options.values()):
        raise ValueError("Work creation options are missing.")
    view = {
        **view, "language": language, "creating": True, "can_edit": True,
        "fields": {}, "labels": {}, "options": options,
    }
    await creation_form(callback, state, saved, view)


async def choose_option(callback, state, saved, view, action):
    offset = view["offset"]
    creating = view.get("creating")
    key = CREATE_STEPS[view["step"]] if creating else view["edit_key"]
    options = view["options"][key]
    if action in ("choices_prev", "choices_next"):
        following = offset + (PAGE_SIZE if action == "choices_next" else -PAGE_SIZE)
        if 0 <= following < len(options):
            if creating:
                await creation_form(callback, state, saved, view, step=view["step"], offset=following)
            else:
                await show_edit_choices(callback, state, saved, view, offset=following)
        return
    for index, (value, label) in enumerate(options[offset:offset + PAGE_SIZE]):
        if action == "pick" + str(index):
            if not creating:
                await edit_form(callback, state, saved, view, {key: value}, choice_label=label)
                return
            view = {
                **view, "fields": {**view["fields"], key: value},
                "labels": {**view["labels"], key: label},
            }
            await creation_form(callback, state, saved, view, step=view["step"] + 1)
            return


BOOK_SCOPES = ("country", "region", "city")
BOOK_CREATE_PHASES = ("book_create_input", "book_create_choice", "book_places", "book_currency", "book_review")
BOOK_INPUT_PROMPTS = {
    "book_name": "book_name_prompt", "book_region": "book_region_prompt", "book_dates": "book_dates_prompt",
}


async def book_draft_screen(event, state, saved, view, step):
    language = view["language"]
    view = {**view, "nonce": uuid4().hex, "book_step": step}
    title = tr("book_create" if view.get("book_creating") else "book_scope_change", language) + "\n\n"
    rows = []
    if step in BOOK_INPUT_PROMPTS:
        view["phase"] = "book_create_input"
        text = title + tr(BOOK_INPUT_PROMPTS[step], language)
    elif step == "scope":
        view["phase"] = "book_create_choice"
        text = title + tr("book_scope", language)
        rows = [[shell.button(tr("book_" + scope, language), cb(view, scope))] for scope in BOOK_SCOPES]
    elif step == "active":
        view["phase"] = "book_create_choice"
        text = title + tr("status_label", language)
        rows = [
            [shell.button(book_active_text(True, language), cb(view, "active"))],
            [shell.button(book_active_text(False, language), cb(view, "inactive"))],
        ]
    else:
        fields = view["book_draft"]
        scope = book_scope_text(fields, {
            "city_name": view["book_city_name"] if fields.get("city_id") is not None else None,
            "country_name": view["book_country"]["name"],
        }, language)
        if view.get("book_creating"):
            text = (
                title + escape(fields["name"])
                + "\n" + tr("book_currency", language) + ": " + fields["currency"]
                + "\n" + tr("book_scope", language) + ": " + scope
                + "\n" + tr("book_period", language) + ": " + fields["valid_from"] + " — " + fields["valid_until"]
                + "\n" + book_active_text(fields["active"], language)
            )
        else:
            current = book_scope_text(view["book"], view["book_geography"], language)
            fields = {key: fields.get(key) for key in ("country_id", "region_name", "city_id")}
            text = tr("book_review", language) + "\n\n" + current + " → " + scope
        view = {**view, "phase": "book_review", "fields": fields}
        rows = [[shell.button(tr("save", language), cb(view, "save"))]]
    rows.append([shell.button(tr("cancel", language), cb(view, "book_cancel"))])
    await show(event, state, saved, view, text, rows)


async def create_book_start(callback, state, saved, view, api):
    catalog = await api.currency_options(**binding(view))
    view = {
        **view, "book_creating": True, "book_can_edit": True, "book_draft": {},
        "book_currencies": catalog["currencies"], "language": catalog["language"],
    }
    await book_draft_screen(callback, state, saved, view, "book_name")


async def book_places_screen(event, state, saved, view, api, *, kind, page=0, query=None):
    country = view["book_country"] if kind == "cities" else None
    result = await api.book_place_options(
        kind=kind, country_id=UUID(country["id"]) if country is not None else None,
        query=query, page=page, **binding(view),
    )
    language = result["language"]
    view = {
        **view, "phase": "book_places", "nonce": uuid4().hex, "language": language,
        "book_place_kind": kind, "book_place_page": page, "book_place_query": query,
        "book_place_next": result["next_page"], "book_places": result["items"],
    }
    text = tr("book_city" if country is not None else "book_country", language)
    if country is not None:
        text += " · " + escape(country["name"][:200])
    text += "\n\n" + tr("book_place_prompt", language)
    if query:
        text += "\n" + tr("currency_search_query", language) + ": " + escape(query)
    if not result["items"]:
        text += "\n\n" + tr("book_place_empty", language)
    rows = [
        [shell.button(" ".join(option["name"].split())[:80], cb(view, "place" + str(index)))]
        for index, option in enumerate(result["items"])
    ]
    navigation = []
    if page:
        navigation.append(shell.button("←", cb(view, "places_prev")))
    if view["book_place_next"] is not None:
        navigation.append(shell.button("→", cb(view, "places_next")))
    if navigation:
        rows.append(navigation)
    if query:
        rows.append([shell.button(tr("book_place_clear", language), cb(view, "places_all"))])
    rows.append([shell.button(tr("cancel", language), cb(view, "book_cancel"))])
    await show(event, state, saved, view, text, rows)


async def choose_book_draft_option(callback, state, saved, view, api, action):
    if view["phase"] == "book_create_choice":
        if view["book_step"] == "scope" and action in BOOK_SCOPES:
            await book_places_screen(callback, state, saved, {**view, "book_scope_kind": action}, api, kind="countries")
        elif view["book_step"] == "active" and action in ("active", "inactive"):
            draft = {**view["book_draft"], "active": action == "active"}
            await book_draft_screen(callback, state, saved, {**view, "book_draft": draft}, "review")
        return

    kind = view["book_place_kind"]
    if action in ("places_all", "places_prev", "places_next"):
        query = view["book_place_query"] if action != "places_all" else None
        page = {"places_all": 0, "places_prev": view["book_place_page"] - 1,
                "places_next": view["book_place_next"]}[action]
        if page is not None and page >= 0:
            await book_places_screen(callback, state, saved, view, api, kind=kind, page=page, query=query)
        return
    for index, option in enumerate(view["book_places"]):
        if action != "place" + str(index):
            continue
        draft = dict(view["book_draft"])
        if kind == "countries":
            view = {**view, "book_country": option}
            if view["book_scope_kind"] == "city":
                await book_places_screen(callback, state, saved, view, api, kind="cities")
                return
            draft["country_id"] = option["id"]
        else:
            draft["city_id"] = option["id"]
            view = {**view, "book_city_name": option["name"][:200]}
        step = "book_dates" if view.get("book_creating") else "review"
        if view["book_scope_kind"] == "region":
            step = "book_region"
        await book_draft_screen(callback, state, saved, {**view, "book_draft": draft}, step)
        return


async def book_currency_screen(event, state, saved, view, *, query="", offset=0):
    language = view["language"]
    options = shell.filter_currencies(view["book_currencies"], query)
    shown = options[offset:offset + PAGE_SIZE]
    view = {
        **view, "phase": "book_currency", "nonce": uuid4().hex, "offset": offset,
        "book_currency_query": query, "book_currency_total": len(options),
        "book_currency_codes": [item["code"] for item in shown],
    }
    text = tr("book_currency", language)
    if not view.get("book_creating"):
        text += ": " + view["book"]["currency"]
    text += "\n\n" + tr("currency_search_prompt", language)
    if query:
        text += "\n" + tr("currency_search_query", language) + ": " + escape(query)
    if not options:
        text += "\n\n" + tr("currency_search_empty", language)
    rows = choice_buttons(view, [(item["code"], item["code"] + " · " + item["name"]) for item in options])
    if query:
        rows.append([shell.button(tr("currency_search_all", language), cb(view, "book_currency_all"))])
    rows.append([shell.button(tr("cancel", language), cb(view, "book_cancel"))])
    await show(event, state, saved, view, text, rows)


async def choose_book_currency(callback, state, saved, view, action):
    if action == "book_currency_all":
        await book_currency_screen(callback, state, saved, view)
        return
    if action in ("choices_prev", "choices_next"):
        offset = view["offset"] + (PAGE_SIZE if action == "choices_next" else -PAGE_SIZE)
        if 0 <= offset < view["book_currency_total"]:
            await book_currency_screen(
                callback, state, saved, view, query=view["book_currency_query"], offset=offset,
            )
        return
    for index, code in enumerate(view["book_currency_codes"]):
        if action == "pick" + str(index):
            if view.get("book_creating"):
                draft = {**view["book_draft"], "currency": code}
                await book_draft_screen(callback, state, saved, {**view, "book_draft": draft}, "scope")
            else:
                await book_form(callback, state, saved, view, "book_currency", fields={"currency": code})
            return


def book_active_text(active, language):
    return tr("book_active" if active else "book_inactive", language)


async def book_form(event, state, saved, view, action, *, fields=None):
    language = view["language"]
    book = view["book"]
    view = {**view, "nonce": uuid4().hex, "book_action": action}
    rows = [[shell.button(tr("cancel", language), cb(view, "book_cancel"))]]
    if action == "book_name":
        current = escape(book["name"][:300])
        prompt = tr("book_name_prompt", language)
        proposed = escape(fields["name"]) if fields is not None else None
    elif action == "book_dates":
        current = book["valid_from"] + " — " + book["valid_until"]
        prompt = tr("book_dates_prompt", language)
        proposed = fields["valid_from"] + " — " + fields["valid_until"] if fields is not None else None
    elif action == "book_currency":
        current = book["currency"]
        proposed = fields["currency"]
    else:
        current = book_active_text(book["active"], language)
        fields = {"active": not book["active"]}
        proposed = book_active_text(fields["active"], language)

    if fields is None:
        view["phase"] = "book_input"
        text = prompt + "\n\n" + current
    else:
        view = {**view, "phase": "book_review", "fields": fields}
        text = tr("book_review", language) + "\n\n" + current + " → " + proposed
        if action == "book_currency" and current != proposed:
            text += "\n\n" + tr("book_currency_effect", language)
        rows.insert(0, [shell.button(tr("save", language), cb(view, "save"))])
    await show(event, state, saved, view, text, rows)


def book_fields(action, value):
    if action in ("book_name", "book_region"):
        limit = 7000 if action == "book_name" else 600
        if not value or "\x00" in value or len(value.encode("utf-16-le")) > limit:
            raise ValueError("Invalid price book label.")
        return {"name" if action == "book_name" else "region_name": value}
    start, end = value.split()
    valid_from, valid_until = date.fromisoformat(start), date.fromisoformat(end)
    if (start, end) != (valid_from.isoformat(), valid_until.isoformat()) or valid_until < valid_from:
        raise ValueError("Invalid price book dates.")
    return {"valid_from": start, "valid_until": end}


async def save_edit(callback, state, view, api, *, retry):
    data = await state.get_data()
    operations = deepcopy(data.get(PENDING) or {})
    key = slot(view)
    if retry:
        operation = operations.get(key)
        if not isinstance(operation, dict):
            return
    else:
        if key in operations:
            return
        if view["phase"] == "price_review" and can_write_reviewed_price(view):
            target = view["price_target"]
            operation = {
                "resource": "work_price", "book_id": view["book"]["id"], "item_id": target["item_id"],
                "work_item_id": target["work_item_id"], "body": view["fields"], "key": uuid4().hex,
            }
        elif view["phase"] == "book_review" and view.get("book_can_edit") is True:
            book = None if view.get("book_creating") else view["book"]
            body = dict(view["fields"])
            if book is not None:
                body["expected_row_version"] = book["row_version"]
            operation = {
                "resource": "price_book", "item_id": book["id"] if book is not None else None,
                "body": body, "key": uuid4().hex,
            }
        elif view["phase"] != "review" or view.get("can_edit") is not True:
            return
        elif view.get("creating"):
            operation = {"item_id": None, "body": view["fields"], "key": uuid4().hex}
        else:
            operation = {
                "item_id": view["item"]["id"],
                "body": {"expected_row_version": view["item"]["row_version"], **view["fields"]},
                "key": uuid4().hex,
            }
        operations[key] = deepcopy(operation)

    view = {**view, "phase": "pending", "nonce": uuid4().hex}
    await state.update_data(**{VIEW: view, PENDING: operations})
    saved = snapshot(await state.get_data())
    language = view["language"]
    book_write = operation.get("resource") == "price_book"
    price_write = operation.get("resource") == "work_price"
    if price_write:
        result_phase, return_action, return_label = "price_done", "price_book", "book_back"
        view = {**view, "price_book_id": operation["book_id"]}
    elif book_write:
        result_phase, return_action, return_label = "book_done", "books", "books"
    else:
        result_phase, return_action, return_label = "done", "list", "items"
    try:
        request = {field: value for field, value in operation.items() if field != "resource"}
        if price_write:
            write = api.write_work_price
        elif book_write:
            write = api.create_book if operation["item_id"] is None else api.update_book
        else:
            write = api.create_item if operation["item_id"] is None else api.update_item
        result = await write(request=request, **binding(view))
    except Exception as error:
        if snapshot(await state.get_data()) != saved:
            return
        status, code = getattr(error, "status_code", None), getattr(error, "code", None)
        if status in (400, 404, 422) or status == 409 and code != "idempotency_in_progress":
            operations.pop(key, None)
            await state.update_data(**{PENDING: operations})
            view["phase"] = result_phase
            conflict = "price_conflict" if price_write else "book_conflict" if book_write else "conflict"
            notice = conflict if status in (404, 409) else "unavailable"
            if price_write and code == "PRICE_BOOK_CURRENCY_CHANGED":
                notice = "price_currency_changed"
            if price_write and code == "WORK_PRICE_ALREADY_EXISTS":
                notice = "price_duplicate"
            await show(callback, state, snapshot(await state.get_data()), view,
                       tr(notice, language),
                       [[shell.button(tr(return_label, language), cb(view, return_action))], *navigation_rows(view)])
        else:
            notice = "denied" if status in (401, 403) else "pending"
            await show(callback, state, saved, view, tr(notice, language), pending_rows(view))
        return
    if snapshot(await state.get_data()) != saved:
        return
    operations.pop(key, None)
    await state.update_data(**{PENDING: operations})
    view = {**view, "phase": result_phase, "language": result["language"]}
    language = view["language"]
    notice = "saved" if result["changed"] else "unchanged"
    if price_write:
        notice = "price_" + notice
    elif book_write:
        notice = "book_" + notice
    await show(callback, state, snapshot(await state.get_data()), view, tr(notice, language),
               [[shell.button(tr(return_label, language), cb(view, return_action))], *navigation_rows(view)])


IMPORT_PHASES = ("import_file", "import_sheet", "import_review", "import_job", "import_apply_review", "import_apply_job")


async def import_screen(event, state, saved, view, *, notice=None, progress=None, preview=None):
    language = view["language"]
    phase = view["phase"]
    view = {**view, "nonce": uuid4().hex}
    lines = [tr("import_prices", language), "", escape(view["book"]["name"][:300])]
    if "import_filename" in view:
        lines.append(escape(view["import_filename"]))
    if "import_sheet" in view:
        lines.append(tr("import_sheet_label", language) + " " + escape(view["import_sheet"]))
    status = tr(notice or phase, language)
    if progress is not None:
        status += f" · {progress}%"
    lines.extend(("", status))
    rows = []
    if preview is not None:
        offset = view["import_offset"]
        lines.extend(("", import_preview_text(preview, offset=offset, limit=PAGE_SIZE, language=language)))
        buttons = []
        if offset > 0:
            buttons.append(shell.button(tr("previous", language), cb(view, "import_previous")))
        if offset + PAGE_SIZE < len(preview.rows):
            buttons.append(shell.button(tr("next", language), cb(view, "import_next")))
        if buttons:
            rows.append(buttons)
    if phase == "import_review":
        rows.append([shell.button(tr("import_preview", language), cb(view, "import_submit"))])
    if phase == "import_job":
        if preview is not None and view.get("import_can_apply") is True:
            rows.append([shell.button(tr("import_apply", language), cb(view, "import_apply_open"))])
        rows.append([shell.button(tr("import_status", language), cb(view, "import_status"))])
    if phase == "import_apply_review":
        rows.append([shell.button(tr("import_apply_yes", language), cb(view, "import_apply_submit"))])
        if not view.get("import_apply_attempted"):
            rows.append([shell.button(tr("cancel", language), cb(view, "import_apply_cancel"))])
    if phase == "import_apply_job" and notice != "import_applied":
        rows.append([shell.button(tr("import_status", language), cb(view, "import_apply_status"))])
    rows.append([shell.button(tr("book_back", language), cb(view, "import_back"))])
    await show(event, state, saved, view, "\n".join(lines), rows + navigation_rows(view))


def import_notice(error, *, fallback="unavailable"):
    status = getattr(error, "status_code", None)
    return "denied" if status in (401, 403) else fallback


async def queue_import_preview(event, state, saved, view, api):
    try:
        queued = await api.submit_preview(
            book_id=UUID(view["book"]["id"]), source_file_id=UUID(view["import_source"]),
            sheet_name=view["import_sheet"], key=UUID(view["import_key"]), **binding(view),
        )
    except Exception as error:
        await import_screen(event, state, saved, view, notice=import_notice(error, fallback="import_retry"))
        return
    await import_screen(event, state, saved, {
        **view, "phase": "import_job", "import_id": str(queued.import_id), "import_job_id": str(queued.job_id),
    })


async def refresh_import_preview(event, state, saved, view, api, *, offset):
    job_id, import_id = UUID(view["import_job_id"]), UUID(view["import_id"])
    view = {**view, "import_has_next": False, "import_can_apply": False}
    preview = None
    try:
        job, file_id = await api.preview_status(job_id=job_id, import_id=import_id, **binding(view))
        if file_id is not None:
            if snapshot(await state.get_data()) != saved:
                return
            preview = await api.read_preview(
                file_id=file_id, job_id=job_id, import_id=import_id, book_id=UUID(view["book"]["id"]),
                source_file_id=UUID(view["import_source"]), sheet_name=view["import_sheet"], **binding(view),
            )
            if offset >= len(preview.rows):
                offset = 0
            view.update(
                import_offset=offset, import_has_next=offset + PAGE_SIZE < len(preview.rows),
                import_can_apply=view.get("book_can_edit") is True and not any(entry.issues for entry in preview.rows),
            )
    except Exception as error:
        await import_screen(event, state, saved, view, notice=import_notice(error))
        return
    key = {
        "QUEUED": "import_job", "RUNNING": "import_running", "RETRY": "import_job",
        "READY": "import_ready", "FAILED": "import_failed", "CANCELLED": "import_cancelled",
    }[job.status.value]
    if job.error_code == "WORK_PRICE_WORKBOOK_INVALID":
        key = "import_invalid"
    progress = job.progress if job.status.value == "RUNNING" else None
    await import_screen(event, state, saved, view, notice=key, progress=progress, preview=preview)


async def queue_import_apply(event, state, saved, view, api):
    if snapshot(await state.get_data()) != saved:
        return
    view = {**view, "import_apply_attempted": True}
    await state.update_data(**{VIEW: view})
    saved = {**saved, VIEW: deepcopy(view)}
    if snapshot(await state.get_data()) != saved:
        return
    try:
        queued = await api.submit_confirmation(
            import_id=UUID(view["import_id"]), preview_job_id=UUID(view["import_job_id"]),
            key=UUID(view["import_apply_key"]), **binding(view),
        )
    except Exception as error:
        await import_screen(event, state, saved, view, notice=import_notice(error, fallback="import_apply_retry"))
        return
    await import_screen(event, state, saved, {
        **view, "phase": "import_apply_job", "import_apply_job_id": str(queued.job_id),
    })


async def refresh_import_apply(event, state, saved, view, api):
    try:
        job = await api.apply_status(
            job_id=UUID(view["import_apply_job_id"]), import_id=UUID(view["import_id"]), **binding(view),
        )
    except Exception as error:
        await import_screen(event, state, saved, view, notice=import_notice(error))
        return
    key = {
        "QUEUED": "import_apply_job", "RUNNING": "import_apply_running", "RETRY": "import_apply_job",
        "READY": "import_applied", "FAILED": "import_apply_failed", "CANCELLED": "import_apply_cancelled",
    }[job.status.value]
    if job.error_code == "WORK_PRICE_IMPORT_PREVIEW_CHANGED":
        key = "import_apply_changed"
    elif job.error_code == "WORK_PRICE_IMPORT_PREVIEW_INVALID":
        key = "import_invalid"
    progress = job.progress if job.status.value == "RUNNING" else None
    await import_screen(event, state, saved, view, notice=key, progress=progress)

async def telegram_workbook(bot, document):
    filename = document.file_name
    size = document.file_size
    if (
        not isinstance(filename, str) or not filename.lower().endswith(".xlsx")
        or not 1 <= len(filename) <= 255 or filename != filename.strip()
        or "/" in filename or "\\" in filename or not filename.isprintable()
        or size is not None and (type(size) is not int or not 0 < size <= DOCUMENT_MAX_SIZE_BYTES)
    ):
        raise ValueError("Invalid workbook document.")

    telegram_file = await bot.get_file(document.file_id)
    actual_size = telegram_file.file_size
    if (
        not telegram_file.file_path
        or actual_size is not None and (type(actual_size) is not int or not 0 < actual_size <= DOCUMENT_MAX_SIZE_BYTES)
    ):
        raise ValueError("Invalid workbook file.")
    with LimitedBuffer(DOCUMENT_MAX_SIZE_BYTES) as destination:
        await bot.download_file(telegram_file.file_path, destination=destination)
        content = destination.getvalue()
    if (
        not content.startswith(b"PK\x03\x04")
        or size is not None and size != len(content)
        or actual_size is not None and actual_size != len(content)
    ):
        raise ValueError("Invalid workbook payload.")
    return filename, content


class ImportDocumentInput(BaseFilter):
    async def __call__(self, message, state):
        if (
            getattr(message, "document", None) is None or not private(message)
            or await state.get_state() is not None
        ):
            return False
        data = await state.get_data()
        view = data.get(VIEW)
        return (
            shell.bound(data, view, message.from_user.id, data.get("last_menu_message_id"))
            and view.get("phase") == "import_file" and view.get("book_can_edit") is True
        )


@router.message(ImportDocumentInput())
async def import_document_message(message, state, bot=None, event_update=None):
    async with lock_for(bot, message.from_user.id):
        if not await ImportDocumentInput()(message, state):
            return
        data = await state.get_data()
        view = data[VIEW]
        saved = snapshot(data)
        try:
            filename, content = await telegram_workbook(bot, message.document)
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                if snapshot(await state.get_data()) != saved:
                    return
                source_id = await WorkPriceImportBotApi(service).upload_source(
                    book_id=UUID(view["book"]["id"]), filename=filename, content=content, **binding(view),
                )
        except Exception as error:
            if snapshot(await state.get_data()) == saved:
                invalid = isinstance(error, ValueError) or getattr(error, "status_code", None) == 422
                key = import_notice(error, fallback="import_file" if invalid else "unavailable")
                await message.answer(tr(key, view["language"]))
            return
        await import_screen(message, state, saved, {
            **view, "phase": "import_sheet", "import_filename": filename, "import_source": str(source_id),
        })

class CatalogTextInput(BaseFilter):
    async def __call__(self, message, state):
        if (
            not private(message) or not isinstance(getattr(message, "text", None), str)
            or message.text.startswith("/") or await state.get_state() is not None
        ):
            return False
        data = await state.get_data()
        view = data.get(VIEW)
        return (
            shell.bound(data, view, message.from_user.id, data.get("last_menu_message_id"))
            and (
                view.get("phase") == "input" and view.get("can_edit") is True
                or view.get("phase") == "price_input" and can_write_reviewed_price(view)
                or view.get("phase") in ("orgcopy_code", "orgcopy_name", "orgcopy_category", "orgedit_input")
                or view.get("phase") in ("fact_label", "fact_rule")
                or view.get("phase") == "type_search_input"
                or view.get("phase") == "mapping_date"
                or view.get("phase") == "master_setting_input" and view.get("master_can_edit") is True
                or view.get("phase") == "import_sheet" and view.get("book_can_edit") is True
                or view.get("phase") in ("book_input", "book_currency", "book_create_input", "book_places")
                and view.get("book_can_edit") is True
            )
        )


@router.message(CatalogTextInput())
async def catalog_text_message(message, state, bot=None, event_update=None):
    async with lock_for(bot, message.from_user.id):
        if not await CatalogTextInput()(message, state):
            return
        data = await state.get_data()
        view = data[VIEW]
        if view["phase"] == "type_search_input":
            field = view.get("type_filter_field", "query")
            query = message.text.strip()
            prompt = "type_search_prompt" if field == "query" else "type_filter_" + field + "_prompt"
            if field == "phase":
                query = query.upper()
                valid = re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", query) is not None
            else:
                valid = bool(query) and query.isprintable() and (field == "category" or len(query) <= 120)
            if not valid:
                await message.answer(tr(prompt, view["language"]))
                return
            try:
                async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                    await type_filter_action(
                        message, state, snapshot(data), view, WorkCatalogBotApi(service),
                        "typefilter_apply", query=query,
                    )
            except Exception as error:
                await message.answer(tr(import_notice(error), view["language"]))
            return
        if view["phase"] == "master_setting_input":
            from handlers.construction.construction_master_work_type_settings import read_input

            await read_input(message, state, snapshot(data), view)
            return
        if view["phase"] == "mapping_date":
            from handlers.construction.construction_work_commercial_mappings import edit_date_message

            await edit_date_message(message, state, snapshot(data), view)
            return
        if view["phase"] == "fact_rule":
            await apply_fact_rule(message, state, snapshot(data), view, message.text)
            return
        if view["phase"] == "fact_label":
            label = message.text.strip()
            if not label or not label.isprintable() or len(label) > 120:
                await message.answer(tr("fact_label", view["language"]))
                return
            await fact_form(message, state, snapshot(data), {
                **view, "fact_value": {**view["fact_value"], "label": label},
            }, "fact_form")
            return
        if view["phase"] == "orgedit_input":
            value = message.text.strip()
            if not value or not value.isprintable() or len(value.encode("utf-16-le")) > 2000:
                await message.answer(tr(ORG_EDIT_FIELDS[view["orgedit_field"]], view["language"]))
                return
            await review_org_edit(message, state, snapshot(data), view, value)
            return
        if view["phase"] in ("orgcopy_code", "orgcopy_name", "orgcopy_category"):
            value = message.text.strip()
            current = view["phase"]
            seed = view["orgcopy_seed"]
            own = seed["source_master_work_type_id"] is None
            prompt = current
            if current == "orgcopy_category":
                prompt = "orgedit_input_category_code"
            elif current == "orgcopy_name" and own:
                prompt = "orgcopy_new_name"
            limit = 400 if own else 1200
            if not value or not value.isprintable() or len(value.encode("utf-16-le")) > limit:
                await message.answer(tr(prompt, view["language"]))
                return
            if current == "orgcopy_category":
                view = {
                    **view, "orgcopy_offset": 0,
                    "orgcopy_seed": {
                        **seed, "version": {**seed["version"], "category_code": value},
                    },
                }
                phase = "orgcopy_phase"
            else:
                field = "code" if current == "orgcopy_code" else "name"
                view = {**view, "orgcopy_fields": {**view["orgcopy_fields"], field: value}}
                if field == "code" and {"name", "active"} <= view["orgcopy_fields"].keys():
                    phase = "orgcopy_review"
                    view["orgcopy_key"] = str(uuid4())
                elif field == "code":
                    phase = "orgcopy_language" if own else "orgcopy_name"
                else:
                    phase = "orgcopy_category" if own else "orgcopy_active"
            await org_copy_screen(message, state, snapshot(data), view, phase=phase)
            return
        if view["phase"] == "import_sheet":
            sheet_name = message.text
            if not sheet_name.strip() or len(sheet_name) > 31 or "\x00" in sheet_name:
                await message.answer(tr("import_sheet", view["language"]))
                return
            view = {**view, "phase": "import_review", "import_sheet": sheet_name, "import_key": str(uuid4())}
            await import_screen(message, state, snapshot(data), view)
            return
        name = message.text.strip()
        if view["phase"] == "price_input":
            plus = view.get("price_entry_mode") == "cost_plus"
            prior_cost = view.get("price_cost") if plus else None
            if plus and prior_cost is not None:
                prompt = "markup_prompt"
            else:
                prompt = "fixed_cost_prompt" if plus or view.get("editing_fixed_cost") else "fixed_price_prompt"
            if len(name) > 256 or re.fullmatch(r"(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)", name) is None:
                await message.answer(tr(prompt, view["language"]))
                return
            amount = name.replace(",", ".")
            if plus:
                try:
                    await cost_plus_form(message, state, snapshot(data), view,
                                         cost=amount if prior_cost is None else prior_cost,
                                         markup=amount if prior_cost is not None else None)
                except (ValueError, DecimalException):
                    await message.answer(tr(prompt, view["language"]))
            else:
                await fixed_price_form(message, state, snapshot(data), view, amount=amount)
            return
        if view["phase"] == "book_places":
            saved = snapshot(data)
            try:
                shell.normalize_currency_query(message.text)
                async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                    await book_places_screen(
                        message, state, saved, view, WorkCatalogBotApi(service),
                        kind=view["book_place_kind"], query=" ".join(message.text.split()),
                    )
            except ValueError:
                await message.answer(tr("book_place_prompt", view["language"]))
            except Exception as error:
                if snapshot(await state.get_data()) == saved:
                    notice = "denied" if getattr(error, "status_code", None) in (401, 403) else "unavailable"
                    await message.answer(tr(notice, view["language"]))
            return
        if view["phase"] == "book_create_input":
            step = view["book_step"]
            try:
                fields = book_fields(step, name)
                if step == "book_name" and len(name.encode("utf-16-le")) > 6000:
                    raise ValueError("Price book name is too long for the review.")
            except ValueError:
                await message.answer(tr(BOOK_INPUT_PROMPTS[step], view["language"]))
                return
            view = {**view, "book_draft": {**view["book_draft"], **fields}}
            if step == "book_name":
                await book_currency_screen(message, state, snapshot(data), view)
            else:
                if step == "book_region":
                    following = "book_dates" if view.get("book_creating") else "review"
                else:
                    following = "active"
                await book_draft_screen(message, state, snapshot(data), view, following)
            return
        if view["phase"] == "book_currency":
            try:
                query = shell.normalize_currency_query(message.text)
            except ValueError:
                await message.answer(tr("currency_search_invalid", view["language"]))
                return
            await book_currency_screen(message, state, snapshot(data), view, query=query)
            return
        if view["phase"] == "book_input":
            action = view["book_action"]
            try:
                fields = book_fields(action, name)
            except ValueError:
                prompt = "book_name_prompt" if action == "book_name" else "book_dates_prompt"
                await message.answer(tr(prompt, view["language"]))
                return
            await book_form(message, state, snapshot(data), view, action, fields=fields)
            return
        creating = view.get("creating")
        if not name or "\x00" in name or len(name) > 3900 or creating and len(name.encode("utf-16-le")) > 7200:
            await message.answer(tr("create_name" if creating else "enter_name", view["language"]))
            return
        if creating:
            view = {**view, "fields": {**view["fields"], "name": name}}
            await creation_form(message, state, snapshot(data), view, step=view["step"] + 1)
        else:
            await edit_form(message, state, snapshot(data), view, {"name": name})


@router.callback_query(F.data.startswith(PREFIX))
async def catalog_callback(callback, state, bot=None, event_update=None):
    if not private(callback):
        await callback.answer(show_alert=True)
        return
    await callback.answer()
    async with lock_for(bot, callback.from_user.id):
        if await state.get_state() is not None:
            return
        data = await state.get_data()
        view = data.get(VIEW)
        parts = callback.data.split(":")
        if (
            len(parts) != 3 or not shell.bound(data, view, callback.from_user.id, callback.message.message_id)
            or view["nonce"] != parts[2]
        ):
            return
        action = parts[1]
        saved = snapshot(data)
        try:
            async with construction_bot_api_entry(bot=bot, event_update=event_update) as service:
                api = WorkCatalogBotApi(service)
                if action.startswith("typefilter_"):
                    await type_filter_action(callback, state, saved, view, api, action)
                elif action.startswith("typepub_"):
                    await type_publication(callback, state, saved, view, api, action)
                elif action.startswith("fact_"):
                    if action in ("fact_add", "fact_edit") or view["phase"] in (
                        "fact_label", "fact_form", "fact_choice", "fact_rule", "fact_review", "fact_blocked",
                    ):
                        await fact_edit_action(callback, state, saved, view, api, action)
                    else:
                        await fact_detail(callback, state, saved, view, api, action)
                elif action.startswith("map_"):
                    from handlers.construction import construction_work_commercial_mappings as mapping
                    await mapping.handle(callback, state, saved, view, CommercialMappingBotApi(service), action)
                elif action.startswith("orgedit_"):
                    await org_edit_action(callback, state, saved, view, api, action)
                elif action.startswith("orgcopy_"):
                    await org_copy_action(callback, state, saved, view, api, action)
                elif action.startswith("orgtype_"):
                    await org_type_action(callback, state, saved, view, api, action)
                elif action.startswith("master_setting"):
                    from handlers.construction import construction_master_work_type_settings as preferences

                    await preferences.handle(callback, state, saved, view, api, action)
                elif action.startswith("master_"):
                    await master_action(callback, state, saved, view, api, action)
                elif action in ("save", "retry"):
                    await save_edit(callback, state, view, api, retry=action == "retry")
                elif action == "create" and view["phase"] == "list" and view.get("can_edit") is True:
                    await create_work(callback, state, saved, view, api)
                elif action == "cancel" and view.get("creating") and view["phase"] in ("input", "choose", "review"):
                    await list_items(callback, state, saved, view, api, cursor=view.get("cursor"))
                elif action == "cancel" and view["phase"] in ("input", "choose", "review"):
                    await card(callback, state, saved, view, api, UUID(view["item"]["id"]))
                elif view["phase"] == "choose" and view.get("can_edit") is True:
                    await choose_option(callback, state, saved, view, action)
                elif action in EDIT_CHOICES and view["phase"] == "card" and view.get("can_edit") is True:
                    await open_edit_choices(callback, state, saved, view, api, EDIT_CHOICES[action])
                elif action in ("rename", "toggle") and view["phase"] == "card" and view.get("can_edit") is True:
                    fields = None if action == "rename" else {"active": not view["item"]["active"]}
                    await edit_form(callback, state, saved, view, fields)
                elif action == "list" and view["phase"] in ("card", "done"):
                    await list_items(callback, state, saved, view, api, cursor=view.get("cursor"))
                elif action == "book_create" and view["phase"] == "books" and view.get("book_can_edit") is True:
                    await create_book_start(callback, state, saved, view, api)
                elif action == "book_import" and view["phase"] == "book" and view.get("book_can_edit") is True:
                    await import_screen(callback, state, saved, {**view, "phase": "import_file"})
                elif action == "import_back" and view["phase"] in IMPORT_PHASES:
                    view = {key: value for key, value in view.items() if not key.startswith("import_")}
                    await book_card(callback, state, saved, view, api, UUID(view["book"]["id"]))
                elif (action == "import_submit" and view["phase"] == "import_review"
                      and view.get("book_can_edit") is True):
                    await queue_import_preview(callback, state, saved, view, WorkPriceImportBotApi(service))
                elif action == "import_apply_open" and view["phase"] == "import_job":
                    if view.get("import_can_apply") is True and view.get("book_can_edit") is True:
                        draft = {**view, "phase": "import_apply_review", "import_apply_key": str(uuid4())}
                        await import_screen(callback, state, saved, draft)
                elif view["phase"] == "import_apply_review":
                    if action == "import_apply_cancel" and not view.get("import_apply_attempted"):
                        draft = {**view, "phase": "import_job"}
                        await refresh_import_preview(
                            callback, state, saved, draft, WorkPriceImportBotApi(service),
                            offset=view.get("import_offset", 0),
                        )
                    elif action == "import_apply_submit" and view.get("import_can_apply") is True:
                        await queue_import_apply(callback, state, saved, view, WorkPriceImportBotApi(service))
                elif action == "import_apply_status" and view["phase"] == "import_apply_job":
                    await refresh_import_apply(callback, state, saved, view, WorkPriceImportBotApi(service))
                elif view["phase"] == "import_job" and action in ("import_status", "import_previous", "import_next"):
                    offset = view.get("import_offset", 0)
                    if action == "import_next":
                        if not view.get("import_has_next"):
                            return
                        offset += PAGE_SIZE
                    elif action == "import_previous":
                        if offset < PAGE_SIZE:
                            return
                        offset -= PAGE_SIZE
                    await refresh_import_preview(
                        callback, state, saved, view, WorkPriceImportBotApi(service), offset=offset,
                    )
                elif action == "book_scope_edit" and view["phase"] == "book" and view.get("book_can_edit") is True:
                    await book_draft_screen(callback, state, saved, {**view, "book_draft": {}}, "scope")
                elif action == "book_cancel" and view["phase"] in (*BOOK_CREATE_PHASES, "book_input"):
                    if view.get("book_creating"):
                        await list_books(callback, state, saved, view, api, cursor=view.get("book_cursor"))
                    else:
                        await book_card(callback, state, saved, view, api, UUID(view["book"]["id"]))
                elif view["phase"] in ("book_create_choice", "book_places") and view.get("book_can_edit") is True:
                    await choose_book_draft_option(callback, state, saved, view, api, action)
                elif view["phase"] == "book" and view.get("book_can_edit") is True and action in (
                    "book_name", "book_dates", "book_toggle",
                ):
                    await book_form(callback, state, saved, view, action)
                elif action == "book_currency" and view["phase"] == "book" and view.get("book_can_edit") is True:
                    catalog = await api.currency_options(**binding(view))
                    view = {**view, "book_currencies": catalog["currencies"], "language": catalog["language"]}
                    await book_currency_screen(callback, state, saved, view)
                elif view["phase"] == "book_currency" and view.get("book_can_edit") is True:
                    await choose_book_currency(callback, state, saved, view, action)
                elif action == "work_prices" and view["phase"] in ("book", "work_price", "prices_error"):
                    cursor = view.get("price_cursor") if view["phase"] == "work_price" else None
                    await work_prices_screen(callback, state, saved, view, api, cursor=cursor)
                elif action == "prices_first" and view["phase"] == "work_prices":
                    await work_prices_screen(callback, state, saved, view, api)
                elif action == "prices_next" and view["phase"] == "work_prices" and view["price_next"] is not None:
                    await work_prices_screen(callback, state, saved, view, api, cursor=view["price_next"])
                elif action == "price_book" and view["phase"] in ("work_prices", "prices_error", "price_done"):
                    book_id = view["price_book_id"] if view["phase"] == "price_done" else view["book"]["id"]
                    await book_card(callback, state, saved, view, api, UUID(book_id))
                elif view["phase"] == "work_prices" and action in ("add_fixed_price", "add_cost_plus"):
                    mode = "cost_plus" if action == "add_cost_plus" else "fixed"
                    view = {**view, "price_entry_mode": mode}
                    if can_write_reviewed_price(view):
                        await price_work_picker(callback, state, saved, view, api)
                elif action == "edit_cost_plus" and view["phase"] == "work_price" and view.get("price_can_change_model") is True:
                    await cost_plus_form(callback, state, saved, {**view, "price_entry_mode": "cost_plus"})
                elif (
                    action == "switch_fixed_price" and view["phase"] == "work_price"
                    and view.get("price_can_change_model") is True and view["price_target"]["model"] == "COST_PLUS"
                ):
                    await fixed_price_form(callback, state, saved, {**view, "price_entry_mode": "switch_fixed"})
                elif action == "edit_fixed_price" and view["phase"] == "work_price" and view.get("price_can_edit") is True:
                    await fixed_price_form(callback, state, saved, view)
                elif action == "edit_fixed_cost" and view["phase"] == "work_price" and view.get("price_can_edit_cost") is True:
                    await fixed_price_form(callback, state, saved, {**view, "editing_fixed_cost": True})
                elif (
                    action == "clear_fixed_cost" and view["phase"] == "price_input"
                    and view.get("editing_fixed_cost") is True and can_write_reviewed_price(view)
                    and view["price_target"]["old_cost"] is not None
                ):
                    await fixed_price_form(callback, state, saved, view, clear_cost=True)
                elif action == "price_cancel" and view["phase"] in ("price_work_picker", "price_input", "price_review"):
                    await work_prices_screen(callback, state, saved, view, api, cursor=view.get("price_cursor"))
                elif view["phase"] == "price_work_picker" and can_write_reviewed_price(view):
                    if action == "price_works_first":
                        await price_work_picker(callback, state, saved, view, api)
                    elif action == "price_works_next" and view["price_work_next"] is not None:
                        await price_work_picker(callback, state, saved, view, api, cursor=view["price_work_next"])
                    else:
                        for index, work_id in enumerate(view["price_work_ids"]):
                            if action == "price_work" + str(index):
                                await new_work_price(callback, state, saved, view, api, UUID(work_id))
                                break
                elif view["phase"] == "work_prices" and action in ("price" + str(index) for index in range(PAGE_SIZE)):
                    index = int(action[5:])
                    if index < len(view["price_ids"]):
                        await work_price_card(callback, state, saved, view, api, UUID(view["price_ids"][index]))
                elif action == "books" and view["phase"] in ("list", "book", "book_done", "books_error"):
                    cursor = view.get("book_cursor") if view["phase"] in ("book", "book_done") else None
                    await list_books(callback, state, saved, view, api, cursor=cursor)
                elif action == "books_first" and view["phase"] == "books":
                    await list_books(callback, state, saved, view, api)
                elif action == "books_next" and view["phase"] == "books" and view["book_next"] is not None:
                    await list_books(callback, state, saved, view, api, cursor=view["book_next"])
                elif action == "work_list" and view["phase"] in ("books", "books_error"):
                    await list_items(callback, state, saved, view, api, cursor=view.get("cursor"))
                elif view["phase"] == "books" and action in ("book" + str(index) for index in range(PAGE_SIZE)):
                    index = int(action[4:])
                    if index < len(view["book_ids"]):
                        await book_card(callback, state, saved, view, api, UUID(view["book_ids"][index]))
                elif action == "first":
                    await list_items(callback, state, saved, view, api)
                elif action == "next" and view["phase"] == "list" and view["next_cursor"] is not None:
                    await list_items(callback, state, saved, view, api, cursor=view["next_cursor"])
                elif action in tuple(map(str, range(PAGE_SIZE))) and view["phase"] == "list":
                    index = int(action)
                    if index < len(view["ids"]):
                        await card(callback, state, saved, view, api, UUID(view["ids"][index]))
        except Exception as error:
            language = view["language"]
            key = "denied" if getattr(error, "status_code", None) in (401, 403) else "unavailable"
            if view["phase"] in (
                "work_prices", "work_price", "prices_error", "price_work_picker", "price_input", "price_review",
            ) or action == "work_prices":
                view = {**view, "phase": "prices_error", "nonce": uuid4().hex}
                rows = [
                    [shell.button(tr("refresh", language), cb(view, "work_prices"))],
                    [shell.button(tr("book_back", language), cb(view, "price_book"))],
                ]
                await show(callback, state, saved, view, tr(key, language), rows + navigation_rows(view))
                return
            book_error = view["phase"] in (
                "books", "book", "book_input", "book_review", "book_currency", "book_done", "books_error",
            ) or view["phase"] in BOOK_CREATE_PHASES or action == "books"
            view = {**view, "phase": "books_error" if book_error else "error", "nonce": uuid4().hex}
            rows = [[shell.button(tr("refresh", language), cb(view, "books" if book_error else "first"))]]
            if book_error:
                rows.append([shell.button(tr("items", language), cb(view, "work_list"))])
            await show(callback, state, saved, view, tr(key, language), rows + navigation_rows(view))

# CON_039H_TELEGRAM_BASE_MAPPINGS_V1

# CON_039H_TELEGRAM_BASE_MAPPING_EDITS_V1

# CON_039F_TELEGRAM_MASTER_PREFERENCES_V1
