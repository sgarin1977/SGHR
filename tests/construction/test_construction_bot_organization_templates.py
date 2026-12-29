"""Local immutable organization reads, localization and selector binding."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from test_construction_bot_tax_profiles import screen
from test_construction_02_starter_template_catalog import definition
from services.construction.construction_organization_template_definitions import (
    validate_organization_template_definition,
)
from services.construction.construction_organization_templates_bot_api import OrganizationTemplatesBotApi
from services.construction.construction_api_client import (
    ConstructionApiClient, ConstructionApiClientError, PlatformApiClientSession,
)
from handlers.construction import construction_organization_templates as handler
from handlers.construction import construction_stage2_settings as shell
from ui.construction_organization_templates import LABELS


def version(tenant):
    raw = definition()
    raw["labels"]["uk"] = {
        "title": "Шаблон організації", "description": "Власна копія",
    }
    checked = validate_organization_template_definition(raw, source_language="en")
    payload = checked.payload()
    stamp = datetime.now(timezone.utc).isoformat()
    return {
        "tenant_id": str(tenant), "template_id": str(UUID(int=301)),
        "code": "ORG_TEMPLATE", "active": True, "template_row_version": 1,
        "version_id": str(UUID(int=3001)), "version": 1, "version_row_version": 2,
        "source_starter_version_id": str(UUID(int=1001)),
        "definition_schema_version": 1, "source_language": "en",
        "title": "Starter", "description": "Structure without prices",
        "content_hash": checked.content_hash, "created_by": str(uuid4()),
        "created_at": stamp, "updated_at": stamp, "published_at": stamp,
        "definition": payload,
        "section_references": [
            {
                "id": str(uuid4()), "code": section["code"], "row_version": 1,
                "questions": [
                    {"id": str(uuid4()), "code": question["code"], "row_version": 1}
                    for question in section["questions"]
                ],
            }
            for section in payload["sections"]
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "list", "version", "inactive", "empty", "foreign_list", "foreign_version",
    "hash", "reference", "duplicate_question", "language", "denied",
])
async def test_existing_read_contract_rejects_foreign_or_incoherent_data(case):
    tenant, user = uuid4(), uuid4()
    item, calls = version(tenant), []
    if case in ("foreign_list", "foreign_version"):
        item["tenant_id"] = str(uuid4())
    elif case == "hash":
        item["content_hash"] = "0" * 64
    elif case == "reference":
        item["section_references"][0]["questions"][0]["code"] = "OTHER"
    elif case == "duplicate_question":
        refs = item["section_references"][0]["questions"]
        refs[1]["id"] = refs[0]["id"]
    elif case == "inactive":
        item["active"] = False

    def transport(request):
        calls.append(request)
        assert request.method == "GET"
        meta = {}
        if request.url.path.endswith("/translated-texts"):
            assert request.url.params.get_list("fields") == ["title", "description"]
            assert "language" not in request.url.params
            data = [{
                "tenant_id": str(tenant), "user_id": str(user),
                "template_id": item["template_id"], "version_id": item["version_id"],
                "field_name": field, "target_language": "pt" if case == "language" else "uk",
                "source_language": "en", "source_version": 1,
                "original_text": item[field], "display_text": translated,
                "translation_status": None, "origin": "PUBLISHED_LABEL",
                "cache_row_version": None, "cache_written": False,
            } for field, translated in (
                ("title", "Шаблон організації"), ("description", "Власна копія"),
            )]
        elif "/versions/" in request.url.path:
            data = item
        else:
            data = [] if case == "empty" else [{
                key: value for key, value in item.items()
                if key not in ("definition", "section_references")
            }]
            meta = {"pagination": {"next_cursor": None}}
        return httpx.Response(200, json={"data": data, "meta": meta, "request_id": "local"})

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(transport),
    ) as http:
        client = ConstructionApiClient(http=http)
        client.company_profile_capabilities = AsyncMock(return_value=NS(data={
            "tenant_id": str(tenant), "can_manage_settings": case != "denied",
            "can_manage_profile": False,
        }))
        entry = NS(
            _presentation=AsyncMock(return_value=(
                PlatformApiClientSession(user, tenant, SecretStr("local-only")),
                {"name": "Org", "language": "uk"},
            )),
            api=NS(construction=client),
        )
        api = OrganizationTemplatesBotApi(entry)
        binding = dict(telegram_user_id=123, tenant_id=tenant, expected_user_id=user)
        listing = case in ("list", "empty", "foreign_list", "language", "denied")
        call = (
            api.list_templates(**binding) if listing
            else api.get_template(version_id=UUID(item["version_id"]), **binding)
        )
        if case not in ("list", "version", "inactive", "empty"):
            with pytest.raises(ConstructionApiClientError) as caught:
                await call
            assert caught.value.status_code == (
                403 if case == "denied" else 409 if case == "language" else 502
            )
        else:
            result = await call
            if case == "empty":
                assert result["items"] == [] and len(calls) == 1
            elif listing:
                assert result["items"][0]["display_title"] == "Шаблон організації"
            else:
                assert result["item"]["question_count"] == 3
                assert result["item"]["section_count"] == 2
                assert result["item"]["active"] is (case != "inactive")
                assert "definition" not in result["item"]
                detail = await api.get_template(
                    version_id=UUID(item["version_id"]), include_structure=True, **binding,
                )
                assert detail["item"]["definition"] == item["definition"]
                assert "section_references" not in detail["item"]
                assert detail["item"]["content_hash"] == item["content_hash"]
    if case == "denied":
        assert calls == []


@pytest.fixture
def templates_screen(screen, monkeypatch):
    c = screen
    raw = version(c.tenant)
    c.item = {
        **{key: value for key, value in raw.items()
           if key not in ("definition", "section_references")},
        "display_title": "Шаблон організації", "display_description": "Власна копія",
        "section_count": 2, "question_count": 3,
    }
    c.page, c.cursor = [deepcopy(c.item)], None
    c.templates_api = NS(
        list_templates=AsyncMock(side_effect=lambda **kwargs: {
            **c.common, "items": deepcopy(c.page), "next_cursor": c.cursor,
        }),
        get_template=AsyncMock(side_effect=lambda **kwargs: {
            **c.common, "item": deepcopy(c.item),
        }),
    )
    monkeypatch.setattr(handler, "OrganizationTemplatesBotApi", lambda service: c.templates_api)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)

    @asynccontextmanager
    async def entry(**kwargs):
        yield NS()

    monkeypatch.setattr(handler, "construction_bot_api_entry", entry)
    return c


async def open_templates(c):
    await handler.open_templates(
        c.callback, c.state, shell.snapshot(c.data), c.parent, NS(),
    )


async def click(c, action, index=None):
    c.callback.message.message_id = c.data["last_menu_message_id"]
    c.callback.data = handler.cb(c.data[handler.VIEW], action, index)
    await handler.templates_callback(c.callback, c.state)


@pytest.mark.asyncio
async def test_open_and_refresh_keep_the_exact_selected_version(templates_screen):
    c = templates_screen
    c.item["version"] = c.page[0]["version"] = 5
    await open_templates(c)
    button = c.sent.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Шаблон організації · v5"
    chosen = c.item["version_id"]
    assert c.item["display_title"] not in repr(c.data[handler.VIEW])
    c.page[0].update(version_id=str(uuid4()), version=6)
    await click(c, "open", 0)
    assert c.templates_api.get_template.await_args.kwargs["version_id"] == UUID(chosen)
    assert c.data[handler.VIEW]["phase"] == "card"
    c.item["active"] = False
    c.item["template_row_version"] = 2
    await click(c, "refresh")
    assert c.templates_api.get_template.await_args.kwargs["version_id"] == UUID(chosen)
    assert c.data[handler.VIEW]["choice"]["version_id"] == chosen
    assert "Вимкнений" in c.sent.await_args.kwargs["text"]
    assert "Опублікована версія: 5" in c.sent.await_args.kwargs["text"]
    await open_templates(c)
    assert c.sent.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "Шаблон організації · v6"
    c.item = deepcopy(c.page[0])
    await click(c, "open", 0)
    assert c.templates_api.get_template.await_args.kwargs["version_id"] == UUID(c.item["version_id"])
    assert "Опублікована версія: 6" in c.sent.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_next_uses_the_original_cursor_and_empty_page_has_no_choices(templates_screen):
    c = templates_screen
    c.cursor = "opaque-server-cursor"
    await open_templates(c)
    c.page, c.cursor = [], None
    await click(c, "next")
    assert c.templates_api.list_templates.await_args.kwargs["cursor"] == "opaque-server-cursor"
    assert c.data[handler.VIEW]["choices"] == []
    await click(c, "open", 0)
    c.templates_api.get_template.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [("content_hash", "0" * 64), ("version", 6)])
async def test_changed_immutable_content_is_not_silently_replaced(templates_screen, field, value):
    c = templates_screen
    await open_templates(c)
    c.item[field] = value
    await click(c, "open", 0)
    assert c.data[handler.VIEW]["phase"] == "blocked"
    assert "choice" not in c.data[handler.VIEW]


@pytest.mark.asyncio
async def test_late_read_cannot_restore_another_tenant(templates_screen):
    c = templates_screen

    async def late(**kwargs):
        c.data[handler.CONTEXT]["tenant_id"] = str(uuid4())
        return {**c.common, "items": deepcopy(c.page), "next_cursor": None}

    c.templates_api.list_templates.side_effect = late
    await open_templates(c)
    c.sent.assert_not_awaited()
    assert handler.VIEW not in c.data


@pytest.mark.asyncio
async def test_group_and_stale_menu_cannot_read_versions(templates_screen):
    c = templates_screen
    await open_templates(c)
    c.callback.message.chat.type = "group"
    await click(c, "open", 0)
    c.callback.message.chat.type = "private"
    c.callback.message.message_id = 999
    c.callback.data = handler.cb(c.data[handler.VIEW], "open", 0)
    await handler.templates_callback(c.callback, c.state)
    c.templates_api.get_template.assert_not_awaited()


def test_labels_and_callback_size():
    assert all(len(values) == 7 for values in LABELS.values())
    assert len(handler.cb({"nonce": "a" * 32}, "open", 5).encode("utf-8")) <= 64


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["page", "empty", "foreign", "duplicate", "cursor", "behind", "denied"])
async def test_draft_list_reads_bounded_actor_context_and_validates_position(case):
    tenant, user, after = uuid4(), uuid4(), UUID(int=399)
    rows = [{
        "tenant_id": str(tenant), "template_id": str(UUID(int=301)),
        "version_id": str(UUID(int=400 + index)), "code": "ORG_TEMPLATE",
        "version": index + 1, "status": "DRAFT",
        "source_language": "uk", "title": "Збережена чернетка",
    } for index in range(6)]
    cursor = rows[-1]["version_id"]
    if case == "empty":
        rows, cursor = [], None
    elif case == "foreign":
        rows[0]["tenant_id"] = str(uuid4())
    elif case == "duplicate":
        rows[1]["version_id"] = rows[0]["version_id"]
    elif case == "cursor":
        cursor = rows[0]["version_id"]
    elif case == "behind":
        rows[0]["version_id"] = str(after)

    calls = []

    def transport(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.url.path == "/api/v1/construction/settings/measurement-templates/drafts"
        assert dict(request.url.params) == {"limit": "6", "after_version_id": str(after)}
        return httpx.Response(200, json={
            "data": rows, "meta": {"next_after_version_id": cursor}, "request_id": "local",
        })

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(transport),
    ) as http:
        client = ConstructionApiClient(http=http)
        client.company_profile_capabilities = AsyncMock(return_value=NS(data={
            "tenant_id": str(tenant), "can_manage_settings": case != "denied",
            "can_manage_profile": False,
        }))
        entry = NS(
            _presentation=AsyncMock(return_value=(
                PlatformApiClientSession(user, tenant, SecretStr("local-only")),
                {"name": "Org", "language": "uk"},
            )),
            api=NS(construction=client),
        )
        call = OrganizationTemplatesBotApi(entry).list_drafts(
            telegram_user_id=123, tenant_id=tenant, expected_user_id=user,
            after_version_id=after,
        )
        if case in ("page", "empty"):
            page = await call
            assert page["items"] == rows and page["next_after_version_id"] == cursor
            assert page["actor_user_id"] == str(user)
        else:
            with pytest.raises(ConstructionApiClientError) as caught:
                await call
            assert caught.value.status_code == (403 if case == "denied" else 502)
    assert len(calls) == (0 if case == "denied" else 1)

# CON_031_TELEGRAM_SERVER_DRAFT_LIST_V1


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["MASTER", "ORGANIZATION"])
@pytest.mark.parametrize("policy", ["PINNED", "CURRENT_PUBLISHED"])
async def test_con039j_published_question_binding(templates_screen, source, policy):
    c = templates_screen
    definition = version(c.tenant)["definition"]
    questions = definition["sections"][0]["questions"]
    question = questions[1]
    question.update(
        work_type_source=source, work_type_id=str(uuid4()),
        work_type_version_policy=policy,
        pinned_work_type_version_id=str(uuid4()) if policy == "PINNED" else None,
    )
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {**deepcopy(c.item), "definition": deepcopy(definition)},
    }
    c.templates_api.published_work_binding = AsyncMock(
        return_value={"label": "Фарбування <стін> · v3", "next_cursor": None},
    )
    await open_templates(c)
    await click(c, "open", 0)
    await click(c, "pubstruct")
    await click(c, "pubsection", 0)
    view = c.data[handler.VIEW]
    assert view["published_binding_indices"] == [1]
    assert "definition" not in view
    c.templates_api.published_work_binding.assert_not_awaited()
    markup = c.sent.await_args.kwargs["reply_markup"]
    binding_button = next(
        button for row in markup.inline_keyboard for button in row
        if button.callback_data == handler.cb(view, "pubbind", 1)
    )
    assert handler.structure_tr("binding_" + source, "uk") in binding_button.text
    policy_key = "binding_PINNED" if policy == "PINNED" else "binding_current"
    assert handler.structure_tr(policy_key, "uk") in binding_button.text
    await click(c, "pubbind", 0)
    c.templates_api.published_work_binding.assert_not_awaited()
    await click(c, "pubbind", 1)
    assert c.data[handler.VIEW]["phase"] == "published_binding"
    text = c.sent.await_args.kwargs["text"]
    assert "Measured area" in text
    assert "Фарбування &lt;стін&gt; · v3" in text
    assert handler.structure_tr(policy_key, "uk") in text
    assert question["work_type_id"] not in text
    assert c.templates_api.published_work_binding.await_args.args[0] == question
    assert c.templates_api.get_template.await_args.kwargs["version_id"] == UUID(c.item["version_id"])
    await click(c, "pubquestions")
    assert c.data[handler.VIEW]["phase"] == "published_questions"
    assert c.data[handler.VIEW]["published_question_page"] == 0
    await click(c, "pubbind", 1)
    await click(c, "pubcard")
    assert c.data[handler.VIEW]["phase"] == "card"


@pytest.mark.asyncio
async def test_con039j_published_binding_continuation_and_page_return(templates_screen):
    c = templates_screen
    definition = version(c.tenant)["definition"]
    questions = definition["sections"][0]["questions"]
    for pos in range(5):
        question = deepcopy(questions[1])
        question.update(code=f"EXTRA_{pos}", sort_order=30 + pos)
        questions.append(question)
    questions[6].update(
        work_type_source="ORGANIZATION", work_type_id=str(uuid4()),
        work_type_version_policy="CURRENT_PUBLISHED", pinned_work_type_version_id=None,
    )
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {**deepcopy(c.item), "definition": deepcopy(definition)},
    }
    c.templates_api.published_work_binding = AsyncMock(side_effect=[
        {"label": None, "next_cursor": "next-page"},
        {"label": "Власна робота · v4", "next_cursor": None},
    ])
    await open_templates(c)
    await click(c, "open", 0)
    await click(c, "pubstruct")
    await click(c, "pubsection", 0)
    await click(c, "pubpage", 1)
    assert c.data[handler.VIEW]["published_binding_indices"] == [0]
    await click(c, "pubbind", 0)
    assert c.data[handler.VIEW]["published_binding_question"] == 6
    assert "ще не завершено" in c.sent.await_args.kwargs["text"]
    await click(c, "pubbindnext")
    assert c.templates_api.published_work_binding.await_args.kwargs["cursor"] == "next-page"
    assert "Власна робота · v4" in c.sent.await_args.kwargs["text"]
    await click(c, "pubquestions")
    assert c.data[handler.VIEW]["published_question_page"] == 1
    assert "7. Measured area" in c.sent.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["MASTER", "ORGANIZATION"])
async def test_con039j_current_binding_uses_published_catalog(monkeypatch, source):
    from services.construction import construction_organization_templates_bot_api as service

    work = uuid4()
    target = {
        "work_type_id": str(work), "name": "Painting", "version": 5,
        "localized_name": "Фарбування", "settings": {"enabled": True, "label_override": None},
    }
    if source == "ORGANIZATION":
        target = {
            "work_type": {"id": str(work), "active": True},
            "latest_version": {"name": "Painting", "version": 5, "status": "PUBLISHED"},
            "localized_name": "Фарбування",
        }
    catalog = NS(
        list_master_types=AsyncMock(),
        list_org_types=AsyncMock(),
        get_master_type=AsyncMock(),
        get_org_type=AsyncMock(),
    )
    listing = catalog.list_master_types if source == "MASTER" else catalog.list_org_types
    listing.side_effect = [
        {"language": "uk", "items": [], "next_cursor": "later"},
        {"language": "uk", "items": [target], "next_cursor": None},
    ]
    monkeypatch.setattr(service, "WorkCatalogBotApi", lambda entry: catalog)
    api = OrganizationTemplatesBotApi(NS())
    question = {
        "work_type_source": source, "work_type_id": str(work),
        "work_type_version_policy": "CURRENT_PUBLISHED", "pinned_work_type_version_id": None,
    }
    binding = {"telegram_user_id": 123, "tenant_id": uuid4(), "expected_user_id": uuid4()}
    result = await api.published_work_binding(question, expected_language="uk", **binding)
    assert result == {"label": "Фарбування · v5", "next_cursor": None}
    assert [call.kwargs["cursor"] for call in listing.await_args_list] == [None, "later"]
    if source == "ORGANIZATION":
        assert all(call.kwargs["published_only"] is True for call in listing.await_args_list)
    catalog.get_org_type.assert_not_awaited()
    catalog.get_master_type.assert_not_awaited()


@pytest.mark.asyncio
async def test_con039j_pinned_binding_never_falls_back_to_current(monkeypatch):
    from services.construction import construction_organization_templates_bot_api as service

    work, pinned = uuid4(), uuid4()
    catalog = NS(
        get_org_type=AsyncMock(side_effect=ConstructionApiClientError(status_code=404, code="not_found")),
        list_org_types=AsyncMock(),
    )
    monkeypatch.setattr(service, "WorkCatalogBotApi", lambda entry: catalog)
    api = OrganizationTemplatesBotApi(NS())
    question = {
        "work_type_source": "ORGANIZATION", "work_type_id": str(work),
        "work_type_version_policy": "PINNED", "pinned_work_type_version_id": str(pinned),
    }
    binding = {"telegram_user_id": 123, "tenant_id": uuid4(), "expected_user_id": uuid4()}
    result = await api.published_work_binding(question, expected_language="uk", **binding)
    assert result == {"label": None, "next_cursor": None}
    catalog.get_org_type.assert_awaited_once_with(
        work_type_id=work, version_id=pinned, status="PUBLISHED", **binding,
    )
    catalog.list_org_types.assert_not_awaited()


@pytest.mark.asyncio
async def test_con039j_current_binding_stops_at_page_limit(monkeypatch):
    from services.construction import construction_organization_templates_bot_api as service

    async def page(*, cursor, **kwargs):
        return {"language": "uk", "items": [], "next_cursor": str(int(cursor or 0) + 1)}

    listing = AsyncMock(side_effect=page)
    monkeypatch.setattr(service, "WorkCatalogBotApi", lambda entry: NS(list_master_types=listing))
    api = OrganizationTemplatesBotApi(NS())
    question = {
        "work_type_source": "MASTER", "work_type_id": str(uuid4()),
        "work_type_version_policy": "CURRENT_PUBLISHED", "pinned_work_type_version_id": None,
    }
    result = await api.published_work_binding(
        question, expected_language="uk", telegram_user_id=123,
        tenant_id=uuid4(), expected_user_id=uuid4(),
    )
    assert listing.await_count == 5
    assert result == {"label": None, "next_cursor": "5"}


@pytest.mark.asyncio
async def test_con039i_published_structure_read_only(templates_screen):
    c = templates_screen
    raw = version(c.tenant)
    c.item["version"] = c.page[0]["version"] = 5
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {
            **deepcopy(c.item),
            **({"definition": deepcopy(raw["definition"])} if kwargs.get("include_structure") else {}),
        },
    }
    await open_templates(c)
    await click(c, "open", 0)
    chosen = c.item["version_id"]
    c.page[0].update(version=6, version_id=str(uuid4()))
    await click(c, "pubstruct")
    view = c.data[handler.VIEW]
    assert view["phase"] == "published_sections"
    assert view["published_indices"] == [0, 1]
    assert "definition" not in view
    assert c.templates_api.get_template.await_args.kwargs["version_id"] == UUID(chosen)
    assert c.templates_api.get_template.await_args.kwargs["include_structure"] is True
    keyboard = c.sent.await_args.kwargs["reply_markup"].inline_keyboard
    assert "Demolition" in keyboard[0][0].text
    await click(c, "pubsection", 2)
    assert c.data[handler.VIEW]["phase"] == "published_sections"
    await click(c, "pubsection", 0)
    text = c.sent.await_args.kwargs["text"]
    assert "Measured area" in text and "Опублікована версія · 5" in text
    assert "Мова оригіналу · en" in text
    assert "Число" in text and "Обов’язкове" in text
    assert "1. No" in text and "2. Yes" in text and "3. Needs clarification" in text
    assert text.index("3. Needs clarification") < text.index("Measured area")
    assert c.data[handler.VIEW]["phase"] == "published_questions"
    assert "definition" not in c.data[handler.VIEW]
    await click(c, "str_label")
    assert c.data[handler.VIEW]["phase"] == "published_questions"
    await click(c, "pubsections")
    await click(c, "pubcard")
    assert c.data[handler.VIEW]["phase"] == "card"
    assert c.data[handler.VIEW]["choice"]["version_id"] == chosen
    assert not c.data.get(handler.HEADER_PENDING)


@pytest.mark.asyncio
async def test_con039i_published_structure_rejects_changed_version(templates_screen):
    c = templates_screen
    await open_templates(c)
    await click(c, "open", 0)
    c.item["content_hash"] = "0" * 64
    await click(c, "pubstruct")
    assert c.data[handler.VIEW]["phase"] == "blocked"
    assert "choice" not in c.data[handler.VIEW]


@pytest.mark.asyncio
async def test_con039i_published_structure_paging(templates_screen):
    c = templates_screen
    raw = version(c.tenant)
    definition = raw["definition"]
    section = definition["sections"][0]
    for pos in range(5):
        question = deepcopy(section["questions"][1])
        question.update(code=f"EXTRA_{pos}", sort_order=30 + pos)
        section["questions"].append(question)
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {**deepcopy(c.item), "definition": deepcopy(definition)},
    }
    await open_templates(c)
    await click(c, "open", 0)
    await click(c, "pubstruct")
    await click(c, "pubsection", 0)
    assert "1/2" in c.sent.await_args.kwargs["text"]
    await click(c, "pubpage", 1)
    assert "2/2" in c.sent.await_args.kwargs["text"]
    assert "7. Measured area" in c.sent.await_args.kwargs["text"]
    await click(c, "pubpage", 2)
    assert "2/2" in c.sent.await_args.kwargs["text"]
    await click(c, "pubpage", 0)
    assert "1/2" in c.sent.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["SINGLE_CHOICE", "MULTI_CHOICE"])
async def test_published_option_names(templates_screen, kind):
    c = templates_screen
    definition = version(c.tenant)["definition"]
    labels = definition["labels"]
    labels["en"].update(red="Red <warm>", blue="Blue & white")
    labels["uk"].update(red="Червоний", blue="Синій")
    question = definition["sections"][0]["questions"][1]
    question.update(
        question_type=kind, unit_code=None, formula_type=None,
        options=[{"value": "RED", "label_key": "red"}, {"value": "BLUE", "label_key": "blue"}],
    )
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {**deepcopy(c.item), "definition": deepcopy(definition)},
    }
    await open_templates(c)
    await click(c, "open", 0)
    await click(c, "pubstruct")
    await click(c, "pubsection", 0)
    text = c.sent.await_args.kwargs["text"]
    assert "1. Red &lt;warm&gt;" in text
    assert "2. Blue &amp; white" in text
    assert "Червоний" not in text and "Синій" not in text
    assert "RED" not in text and "BLUE" not in text
    assert text.index("Measured area") < text.index("Red &lt;warm&gt;")
    assert c.data[handler.VIEW]["published_option_indices"] == []
    assert "definition" not in c.data[handler.VIEW]


@pytest.mark.asyncio
async def test_published_option_names_long_list_and_return(templates_screen):
    c = templates_screen
    definition = version(c.tenant)["definition"]
    section = definition["sections"][0]
    for pos in range(5):
        question = deepcopy(section["questions"][1])
        question.update(code=f"EXTRA_{pos}", sort_order=30 + pos)
        section["questions"].append(question)
    options = []
    for pos in range(128):
        key = f"option_{pos}"
        definition["labels"]["en"][key] = f"Name {pos + 1} " + "x" * 80
        options.append({"value": f"OPTION_{pos}", "label_key": key})
    section["questions"][6].update(
        question_type="MULTI_CHOICE", unit_code=None, formula_type=None, options=options,
    )
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {**deepcopy(c.item), "definition": deepcopy(definition)},
    }
    await open_templates(c)
    await click(c, "open", 0)
    await click(c, "pubstruct")
    await click(c, "pubsection", 0)
    await click(c, "pubpage", 1)
    view = c.data[handler.VIEW]
    assert view["published_option_indices"] == [6]
    assert "2/2" in c.sent.await_args.kwargs["text"]
    keyboard = c.sent.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(":puboptions:" in row[0].callback_data for row in keyboard)
    await click(c, "puboptions", 0)
    assert c.data[handler.VIEW]["phase"] == "published_questions"
    await click(c, "puboptions", 6)
    assert c.data[handler.VIEW]["phase"] == "published_options"
    assert "1/13" in c.sent.await_args.kwargs["text"]
    assert "1. Name 1 " in c.sent.await_args.kwargs["text"]
    assert "10. Name 10 " in c.sent.await_args.kwargs["text"]
    await click(c, "puboptpage", 12)
    text = c.sent.await_args.kwargs["text"]
    assert "13/13" in text and "128. Name 128 " in text
    assert handler.published_text_length([text]) <= 4096
    await click(c, "puboptpage", 13)
    assert c.sent.await_args.kwargs["text"] == text
    await click(c, "pubquestions")
    assert c.data[handler.VIEW]["phase"] == "published_questions"
    assert "2/2" in c.sent.await_args.kwargs["text"]
    assert c.data[handler.VIEW]["choice"]["version_id"] == c.item["version_id"]
    assert not c.data.get(handler.HEADER_PENDING)


@pytest.mark.asyncio
async def test_published_option_names_recheck_version(templates_screen):
    c = templates_screen
    definition = version(c.tenant)["definition"]
    question = definition["sections"][0]["questions"][1]
    question.update(question_type="SINGLE_CHOICE", unit_code=None, formula_type=None, options=[])
    for pos in range(40):
        key = f"option_{pos}"
        definition["labels"]["en"][key] = "x" * 100
        question["options"].append({"value": f"OPTION_{pos}", "label_key": key})
    c.templates_api.get_template.side_effect = lambda **kwargs: {
        **c.common, "item": {**deepcopy(c.item), "definition": deepcopy(definition)},
    }
    await open_templates(c)
    await click(c, "open", 0)
    await click(c, "pubstruct")
    await click(c, "pubsection", 0)
    await click(c, "puboptions", 1)
    assert c.data[handler.VIEW]["phase"] == "published_options"
    c.item["content_hash"] = "0" * 64
    await click(c, "puboptpage", 1)
    assert c.data[handler.VIEW]["phase"] == "blocked"
    assert "choice" not in c.data[handler.VIEW]
