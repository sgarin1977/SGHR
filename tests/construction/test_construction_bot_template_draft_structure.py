"""Original structure navigation, canonical UUIDs and read-only HTTP."""
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from test_construction_bot_template_drafts import (
    screen, templates_screen, draft_screen, open_card, click, draft_data,
)
from test_construction_bot_organization_templates import version
from handlers.construction import construction_organization_templates as cards
from handlers.construction import construction_template_draft_structure as handler
from services.construction.construction_template_draft_structure_bot_api import TemplateDraftStructureBotApi
from services.construction.construction_template_draft_header_bot_api import digest
from services.construction.construction_api_client import (
    ConstructionApiClient, ConstructionApiClientError, PlatformApiClientSession,
)
from ui.construction_template_draft_structure import LABELS


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["read", "units", "foreign", "reference", "missing_label", "denied"])
async def test_structure_uses_exact_draft_get_and_canonical_units(case):
    tenant, user, draft_id = uuid4(), uuid4(), uuid4()
    raw = draft_data(version(tenant), draft_id)
    if case == "foreign":
        raw["tenant_id"] = str(uuid4())
    elif case == "reference":
        raw["section_references"][0]["questions"][0]["code"] = "OTHER"
    elif case == "missing_label":
        raw["definition"]["labels"]["en"].pop("area")
    calls = []

    def transport(request):
        calls.append(request)
        assert request.method == "GET" and not request.url.query
        data = raw
        if request.url.path.endswith("/settings/units"):
            data = {
                "tenant_id": str(tenant), "catalog_version": 1, "language_code": "uk",
                "label_source_version": 1,
                "units": [{
                    "code": "M2", "dimension": "AREA", "symbol": "м²",
                    "label_key": "construction.unit.m2",
                    "label": "Квадратний метр", "label_status": "provided",
                }],
            }
        return httpx.Response(200, json={"data": data, "meta": {}, "request_id": "local"})

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(transport),
    ) as http:
        client = ConstructionApiClient(http=http)
        client.company_profile_capabilities = AsyncMock(return_value=NS(data={
            "tenant_id": str(tenant), "can_manage_settings": case != "denied",
        }))
        entry = NS(
            _presentation=AsyncMock(return_value=(
                PlatformApiClientSession(user, tenant, SecretStr("local-only")),
                {"name": "Org", "language": "uk"},
            )),
            api=NS(construction=client),
        )
        api = TemplateDraftStructureBotApi(entry)
        binding = dict(telegram_user_id=123, tenant_id=tenant, expected_user_id=user)
        call = api.read_structure(
            template_id=UUID(raw["template_id"]), version_id=draft_id, **binding,
        )
        if case in ("foreign", "reference", "missing_label", "denied"):
            with pytest.raises(ConstructionApiClientError) as caught:
                await call
            assert caught.value.status_code == (403 if case == "denied" else 502)
        else:
            result = await call
            section = result["item"]["sections"][0]
            assert section["id"] == raw["section_references"][0]["id"]
            assert section["label"] == "Demolition"
            assert len(result["item"]["sections"]) == 2
            assert len(section["questions"]) == 2
            assert section["questions"][1]["has_condition"] is True
            if case == "units":
                unit = await api.unit_option(code="M2", expected_language="uk", **binding)
                assert unit["symbol"] == "м²"
    if case == "denied":
        assert calls == []


@pytest.fixture
def structure_screen(draft_screen, monkeypatch):
    c = draft_screen
    c.raw = draft_data(version(c.tenant), c.draft_id)
    c.raw["definition_hash"] = c.current["definition_hash"]
    c.reverse_sections = False
    c.reverse_questions = False
    c.structure_api = NS(
        read_draft=AsyncMock(side_effect=lambda **kwargs: {
            **c.common, "item": deepcopy(c.raw),
        }),
        unit_option=AsyncMock(return_value={
            "label": "Квадратний метр", "symbol": "м²",
        }),
    )

    async def read(**kwargs):
        result = await TemplateDraftStructureBotApi.read_structure(c.structure_api, **kwargs)
        if c.reverse_sections:
            result["item"]["sections"].reverse()
        if c.reverse_questions:
            for section in result["item"]["sections"]:
                section["questions"].reverse()
        return result

    c.structure_api.read_structure = AsyncMock(side_effect=read)
    monkeypatch.setattr(handler, "TemplateDraftStructureBotApi", lambda service: c.structure_api)

    @asynccontextmanager
    async def entry(**kwargs):
        yield NS()

    monkeypatch.setattr(handler, "construction_bot_api_entry", entry)
    return c


async def open_draft(c):
    await open_card(c)
    await click(c, "draftnew")
    await click(c, "draftcreate")
    await click(c, "draftopen")


@pytest.mark.asyncio
async def test_section_and_question_choices_pin_uuid_not_fresh_position(structure_screen):
    c = structure_screen
    await open_draft(c)
    await click(c, "str_sections")
    chosen_section = c.data[cards.VIEW]["choice_ids"][0]
    assert "Demolition" not in repr(c.data[cards.VIEW])
    c.reverse_sections = True
    await click(c, "str_section", 0)
    assert c.data[cards.VIEW]["structure"]["section_id"] == chosen_section
    chosen_question = c.data[cards.VIEW]["choice_ids"][1]
    c.reverse_questions = True
    await click(c, "str_question", 1)
    assert c.data[cards.VIEW]["structure"]["question_id"] == chosen_question
    text = c.sent.await_args.kwargs["text"]
    assert "Мова оригіналу: en" in text
    assert "Число" in text and "м²" in text
    assert "NUMBER" not in text and "M2" not in text
    c.structure_api.unit_option.assert_awaited_once()


@pytest.mark.asyncio
async def test_version_change_requires_explicit_structure_refresh(structure_screen):
    c = structure_screen
    await open_draft(c)
    await click(c, "str_sections")
    c.raw["version_row_version"] = 9
    await click(c, "str_section", 0)
    assert c.data[cards.VIEW]["phase"] == "structure_blocked"
    assert c.data[cards.VIEW]["draft"]["version_row_version"] == 8
    await click(c, "str_refresh")
    assert c.data[cards.VIEW]["phase"] == "structure_sections"
    assert c.data[cards.VIEW]["draft"]["version_row_version"] == 9


@pytest.mark.asyncio
async def test_question_pagination_keeps_the_section_and_selected_uuid(structure_screen):
    c = structure_screen
    section = c.raw["definition"]["sections"][0]
    references = c.raw["section_references"][0]["questions"]
    for number in range(7):
        question = deepcopy(section["questions"][1])
        question.update(
            code="EXTRA_" + str(number), label_key="extra_" + str(number),
            question_type="TEXT", sort_order=30 + number * 10,
            unit_code=None, formula_type=None, input_schema={},
            validation_schema={}, show_if=None,
        )
        section["questions"].append(question)
        c.raw["definition"]["labels"]["en"][question["label_key"]] = "Extra " + str(number)
        references.append({
            "id": str(uuid4()), "code": question["code"], "row_version": 1,
        })
    c.raw["definition_hash"] = digest(c.raw["definition"])
    c.current["definition_hash"] = c.raw["definition_hash"]
    c.current["question_count"] = 10
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    section_id = c.data[cards.VIEW]["structure"]["section_id"]
    assert len(c.data[cards.VIEW]["choice_ids"]) == 6
    await click(c, "str_qp", 1)
    assert c.data[cards.VIEW]["structure"]["section_id"] == section_id
    assert len(c.data[cards.VIEW]["choice_ids"]) == 3
    question_id = c.data[cards.VIEW]["choice_ids"][0]
    await click(c, "str_question", 0)
    assert c.data[cards.VIEW]["structure"]["question_id"] == question_id


@pytest.mark.asyncio
async def test_late_structure_read_does_not_restore_another_tenant(structure_screen):
    c = structure_screen
    await open_draft(c)
    c.sent.reset_mock()
    original = c.structure_api.read_structure.side_effect

    async def late(**kwargs):
        result = await original(**kwargs)
        c.data[cards.CONTEXT]["tenant_id"] = str(uuid4())
        return result

    c.structure_api.read_structure.side_effect = late
    await click(c, "str_sections")
    c.sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_group_and_old_menu_cannot_read_structure(structure_screen):
    c = structure_screen
    await open_draft(c)
    c.callback.message.chat.type = "group"
    await click(c, "str_sections")
    c.callback.message.chat.type = "private"
    c.callback.message.message_id = 999
    c.callback.data = cards.cb(c.data[cards.VIEW], "str_sections")
    await cards.templates_callback(c.callback, c.state)
    c.structure_api.read_structure.assert_not_awaited()


def test_all_controls_are_localized_and_callbacks_bounded():
    assert all(len(values) == 7 for values in LABELS.values())
    for action in ("str_sections", "str_section", "str_question", "str_qp", "str_refresh"):
        assert len(cards.cb({"nonce": "a" * 32}, action, 333).encode("utf-8")) <= 64

def addition_item(raw):
    return {
        **raw,
        "section_count": len(raw["definition"]["sections"]),
        "question_count": sum(len(row["questions"]) for row in raw["definition"]["sections"]),
    }


def test_section_phase_order_respects_existing_and_custom_phases():
    from services.construction.construction_template_draft_section_bot_api import section_order

    rows = [
        {"work_phase_code": "DEMOLITION", "sort_order": 10},
        {"work_phase_code": "CUSTOM", "after_base_phase_code": "DEMOLITION", "sort_order": 14},
        {"work_phase_code": "PAINT_FINISH", "sort_order": 20},
    ]
    assert 14 < section_order(rows, "PLASTER_PREP") < 20
    assert 10 < section_order(rows, "DEMOLITION") < 14
    rows[2]["sort_order"] = 15
    with pytest.raises(ConstructionApiClientError) as error:
        section_order(rows, "PLASTER_PREP")
    assert error.value.code == "TEMPLATE_ORDER_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_receipt", [False, True])
async def test_section_post_includes_gate_and_validates_scope(foreign_receipt):
    import json
    from services.construction.construction_template_draft_section_bot_api import (
        TemplateDraftSectionBotApi, prepare_request,
    )

    tenant, user, draft_id = uuid4(), uuid4(), uuid4()
    raw = addition_item(draft_data(version(tenant), draft_id))
    request, _ = prepare_request(raw, phase="CLEANING_WASTE", title="Cleaning")
    request["key"] = uuid4().hex
    expected = request["expected"]
    section_id = str(uuid4())

    def transport(call):
        assert call.method == "POST"
        assert call.url.path.endswith(f"/{raw['template_id']}/drafts/{draft_id}/sections")
        assert call.headers["Idempotency-Key"] == request["key"]
        body = json.loads(call.content)
        assert body == request["body"]
        gate, = body["section"]["questions"]
        assert gate["required"] is True and gate["active"] is True
        assert gate["question_type"] == "SINGLE_CHOICE"
        assert [option["value"] for option in gate["options"]] == ["NO", "YES", "NEEDS_CLARIFICATION"]
        assert body["labels"]["en"][gate["label_key"]] == "Is this phase needed?"
        saved = {
            **expected,
            "tenant_id": str(uuid4() if foreign_receipt else tenant),
            "version_row_version": raw["version_row_version"] + 1,
            "status": "DRAFT", "definition_schema_version": 1, "changed": True,
            "created_at": raw["created_at"], "updated_at": raw["updated_at"],
        }
        return httpx.Response(201, json={
            "data": {
                "draft": saved, "kind": "SECTION", "parent_section_id": None,
                "section_ids": [section_id], "question_ids": [str(uuid4())],
            },
            "meta": {}, "request_id": "append-local",
        })

    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(transport)) as http:
        client = ConstructionApiClient(http=http)
        client.company_profile_capabilities = AsyncMock(return_value=NS(data={
            "tenant_id": str(tenant), "can_manage_settings": True,
        }))
        entry = NS(
            _presentation=AsyncMock(return_value=(
                PlatformApiClientSession(user, tenant, SecretStr("local-only")),
                {"name": "Org", "language": "uk"},
            )),
            api=NS(construction=client),
        )
        call = TemplateDraftSectionBotApi(entry).append_section(
            request=request, telegram_user_id=123, tenant_id=tenant, expected_user_id=user,
        )
        if foreign_receipt:
            with pytest.raises(ConstructionApiClientError) as error:
                await call
            assert error.value.status_code == 502
        else:
            assert (await call)["section_id"] == section_id


@pytest.mark.asyncio
async def test_add_section_reviews_before_write_and_reuses_key(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_header as editor
    from handlers.construction import construction_template_draft_section as form
    from services.construction.construction_template_draft_section_bot_api import prepare_request

    c = structure_screen
    raw = addition_item(c.raw)
    request, gate = prepare_request(raw, phase="CLEANING_WASTE", title="Cleaning")
    prepare = AsyncMock(return_value={**c.common, "request": request, "gate": gate})
    section_id = str(uuid4())
    write = AsyncMock(side_effect=[
        ConstructionApiClientError(status_code=504, code="api_timeout"),
        {**c.common, "item": {**request["expected"], "version_row_version": 9}, "section_id": section_id},
    ])
    monkeypatch.setattr(form, "TemplateDraftSectionBotApi", lambda service: NS(prepare_section=prepare))
    monkeypatch.setattr(editor, "TemplateDraftHeaderBotApi", lambda service: NS(write_header=write))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    monkeypatch.setattr(editor, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "sec_add")
    await click(c, "sec_phase", 19)
    assert c.data[cards.VIEW]["phase"] == "section_phase"
    await click(c, "sec_page", 3)
    await click(c, "sec_phase", 19)
    c.message.text = "Cleaning"
    await form.section_name_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "header_review"
    assert prepare.await_args.kwargs["phase"] == "CLEANING_WASTE"
    assert prepare.await_args.kwargs["expected_row_version"] == raw["version_row_version"]
    assert "Needs clarification" in c.message.answer.await_args.args[0]
    write.assert_not_awaited()

    await click(c, "hdr_save")
    assert c.data[cards.VIEW]["phase"] == "header_pending"
    await click(c, "hdr_retry")
    original, replay = write.await_args_list
    assert original.kwargs["request"] == replay.kwargs["request"]
    assert c.data[cards.HEADER_PENDING] == {}
    assert c.data[cards.VIEW]["choice_ids"] == [section_id]
    assert c.data[cards.VIEW]["draft"]["version_row_version"] == 9

# CON_032_TELEGRAM_ADD_BASE_SECTION_V1


@pytest.mark.parametrize("kind", ["TEXT", "NUMBER", "BOOLEAN", "DATE"])
def test_simple_question_preparation_preserves_the_section_gate(kind):
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    original = deepcopy(raw["definition"])
    parent = raw["section_references"][0]["id"]
    request, _ = prepare_question_request(
        raw, section_id=UUID(parent), question_type=kind, required=False, title="New question",
    )
    question = request["body"]["question"]
    assert request["section_id"] == parent
    assert request["expected"]["section_count"] == raw["section_count"]
    assert request["expected"]["question_count"] == raw["question_count"] + 1
    assert question["question_type"] == kind and question["required"] is False
    assert question["sort_order"] > original["sections"][0]["questions"][-1]["sort_order"]
    assert raw["definition"] == original


@pytest.mark.asyncio
async def test_add_question_is_bound_to_section_and_retries_with_same_key(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_header as editor
    from handlers.construction import construction_template_draft_question as form
    from services.construction.construction_template_draft_section_bot_api import TemplateDraftSectionBotApi

    c = structure_screen
    raw = addition_item(c.raw)
    section_id = raw["section_references"][0]["id"]
    question_id = str(uuid4())
    client = NS(_request=AsyncMock())
    api = TemplateDraftSectionBotApi(NS(api=NS(construction=client)))
    api.read_draft = AsyncMock(return_value={**c.common, "item": raw})
    api.context = AsyncMock(return_value=(NS(tenant_id=c.tenant, user_id=c.user), c.common))
    monkeypatch.setattr(form, "TemplateDraftSectionBotApi", lambda service: api)
    monkeypatch.setattr(editor, "TemplateDraftHeaderBotApi", lambda service: NS(write_header=api.append_question))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    monkeypatch.setattr(editor, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "q_add")
    await click(c, "q_type", 1)
    await click(c, "q_optional")
    c.message.text = "Measured count"
    await form.question_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "header_review"
    client._request.assert_not_awaited()
    expected = c.data[cards.VIEW]["header_request"]["expected"]
    saved = {
        **expected, "tenant_id": str(c.tenant), "version_row_version": raw["version_row_version"] + 1,
        "status": "DRAFT", "definition_schema_version": 1, "changed": True,
        "created_at": raw["created_at"], "updated_at": raw["updated_at"],
    }

    def receipt(parent):
        return NS(meta={}, data={
            "draft": saved, "kind": "QUESTION", "parent_section_id": parent,
            "section_ids": [], "question_ids": [question_id],
        })

    client._request.side_effect = [
        ConstructionApiClientError(status_code=504, code="api_timeout"),
        receipt(str(uuid4())), receipt(section_id),
    ]
    await click(c, "hdr_save")
    assert c.data[cards.VIEW]["phase"] == "header_pending"
    await click(c, "hdr_retry")
    assert c.data[cards.VIEW]["phase"] == "header_pending"
    await click(c, "hdr_retry")
    first, wrong_parent, replay = client._request.await_args_list
    assert first == wrong_parent == replay
    assert first.args == ("POST", f"construction/settings/measurement-templates/{raw['template_id']}"
                                  f"/drafts/{raw['version_id']}/sections/{section_id}/questions")
    question = first.kwargs["json_body"]["question"]
    assert question["question_type"] == "NUMBER" and question["required"] is False
    assert c.data[cards.HEADER_PENDING] == {}
    assert c.data[cards.VIEW]["structure"]["section_id"] == section_id
    assert c.data[cards.VIEW]["choice_ids"] == [question_id]

# CON_033_TELEGRAM_ADD_SIMPLE_QUESTION_V1


@pytest.mark.parametrize("kind", ["SINGLE_CHOICE", "MULTI_CHOICE"])
def test_choice_question_prepares_ordered_versioned_labels(kind):
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    section_id = UUID(raw["section_references"][0]["id"])
    params = dict(section_id=section_id, question_type=kind, required=True, title="Material")
    with pytest.raises(ValueError):
        prepare_question_request(raw, **params)
    request, _ = prepare_question_request(raw, **params, options=["Brick", "Concrete"])
    body = request["body"]
    assert body["question"]["question_type"] == kind
    assert [row["value"] for row in body["question"]["options"]] == ["OPTION_1", "OPTION_2"]
    assert [body["labels"]["en"][row["label_key"]] for row in body["question"]["options"]] == [
        "Brick", "Concrete",
    ]
    assert raw["definition"]["labels"]["en"] != body["labels"]["en"]


@pytest.mark.asyncio
async def test_choice_question_options_take_multiple_messages_and_paginate(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_question as form
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    c = structure_screen
    raw = addition_item(c.raw)

    async def prepare(**kwargs):
        request, label = prepare_question_request(raw, **{
            name: kwargs[name] for name in ("section_id", "question_type", "required", "title", "options")
        })
        return {**c.common, "request": request, "section_label": label}

    api = NS(prepare_question=AsyncMock(side_effect=prepare))
    monkeypatch.setattr(form, "TemplateDraftSectionBotApi", lambda service: api)
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "q_add")
    await click(c, "q_type", 5)
    await click(c, "q_required")
    c.message.text = "Which materials are present?"
    await form.question_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "question_options"
    await click(c, "q_options_done")
    api.prepare_question.assert_not_awaited()

    options = [f"Material {index:02d}" for index in range(1, 11)]
    c.message.text = "\n".join(options[:6])
    await form.question_message(c.message, c.state)
    c.message.text = "x" * 121
    await form.question_message(c.message, c.state)
    assert c.data[cards.VIEW]["choice_labels"] == options[:6]
    c.message.text = "\n".join(options[6:])
    await form.question_message(c.message, c.state)
    assert c.data[cards.VIEW]["choice_labels"] == options
    api.prepare_question.assert_not_awaited()

    await click(c, "q_options_done")
    assert c.data[cards.VIEW]["phase"] == "header_review"
    assert api.prepare_question.await_args.kwargs["options"] == options
    assert api.prepare_question.await_args.kwargs["question_type"] == "MULTI_CHOICE"
    assert "Material 01" in c.sent.await_args.kwargs["text"]
    assert "Material 10" not in c.sent.await_args.kwargs["text"]
    frozen = deepcopy(c.data[cards.VIEW]["header_request"])
    await click(c, "q_review_page", 1)
    assert "Material 10" in c.sent.await_args.kwargs["text"]
    assert c.data[cards.VIEW]["header_request"] == frozen
    api.prepare_question.assert_awaited_once()

# CON_033_TELEGRAM_CHOICE_QUESTIONS_V1


@pytest.mark.parametrize("kind, settings, missing", [
    ("PHOTO", {"photo_policy": "OPTIONAL"}, "photo_policy"),
    ("CALCULATED", {"formula_type": "RECTANGLE"}, "formula_type"),
    ("ELEMENT", {}, None),
])
def test_extended_question_keeps_explicit_contract_fields(kind, settings, missing):
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    args = dict(
        section_id=UUID(raw["section_references"][0]["id"]),
        question_type=kind, required=True, title="Evidence",
    )
    if missing:
        with pytest.raises(ValueError):
            prepare_question_request(raw, **args)
    request, _ = prepare_question_request(raw, **args, **settings)
    question = request["body"]["question"]
    assert question["question_type"] == kind and question["required"] is True
    actual = {field: question[field] for field in ("photo_policy", "formula_type") if field in question}
    assert actual == settings


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, value, expected_text", [
    ("PHOTO", "OPTIONAL", "Необов’язкове"),
    ("CALCULATED", "WALL_NET_AREA", "Площа стіни без отворів"),
])
async def test_extended_question_requires_explicit_selection_and_reviews_it(
    structure_screen, monkeypatch, kind, value, expected_text,
):
    from handlers.construction import construction_template_draft_question as form
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    c = structure_screen
    raw = addition_item(c.raw)
    field, values = form.QUESTION_DETAILS[kind]

    async def prepare(**kwargs):
        keys = ("section_id", "question_type", "required", "title", "options", field)
        request, label = prepare_question_request(raw, **{key: kwargs[key] for key in keys})
        return {**c.common, "request": request, "section_label": label}

    api = NS(prepare_question=AsyncMock(side_effect=prepare))
    monkeypatch.setattr(form, "TemplateDraftSectionBotApi", lambda service: api)
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "q_add")
    await click(c, "q_type", form.AUTHORABLE_QUESTION_TYPES.index(kind))
    await click(c, "q_required")
    assert c.data[cards.VIEW]["phase"] == "question_detail"
    api.prepare_question.assert_not_awaited()
    await click(c, "q_detail", len(values))
    assert c.data[cards.VIEW]["phase"] == "question_detail"
    await click(c, "q_detail", values.index(value))
    c.message.text = "Record the result"
    await form.question_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "header_review"
    assert expected_text in c.message.answer.await_args.args[0]
    assert c.data[cards.VIEW]["header_request"]["body"]["question"][field] == value
    api.prepare_question.assert_awaited_once()

# CON_033_TELEGRAM_EXTENDED_QUESTION_TYPES_V1


@pytest.mark.parametrize("kind, extra", [
    ("NUMBER", {}),
    ("CALCULATED", {"formula_type": "RECTANGLE"}),
])
def test_numeric_question_accepts_only_canonical_units(kind, extra):
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    args = dict(
        section_id=UUID(raw["section_references"][0]["id"]),
        question_type=kind, required=True, title="Area", **extra,
    )
    request, _ = prepare_question_request(raw, **args, unit_code="M2")
    assert request["body"]["question"]["unit_code"] == "M2"
    request, _ = prepare_question_request(raw, **args)
    assert "unit_code" not in request["body"]["question"]
    with pytest.raises(ValueError):
        prepare_question_request(raw, **args, unit_code="m²")
    with pytest.raises(ValueError):
        prepare_question_request(
            raw, section_id=args["section_id"], question_type="TEXT",
            required=True, title="Area", unit_code="M2",
        )


@pytest.mark.asyncio
async def test_question_unit_is_selected_from_current_catalog_page(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_question as form
    from services.construction.construction_template_draft_section_bot_api import prepare_question_request

    c = structure_screen
    raw = addition_item(c.raw)

    async def prepare(**kwargs):
        keys = ("section_id", "question_type", "required", "title", "options", "unit_code")
        request, label = prepare_question_request(raw, **{key: kwargs[key] for key in keys})
        return {**c.common, "request": request, "section_label": label}

    answer = AsyncMock(side_effect=prepare)
    units = [{"code": code, "label": code, "symbol": None}
             for code in ("MM", "CM", "M", "KG", "G", "M3")]
    units.append({"code": "M2", "label": "Квадратний метр", "symbol": "м²"})
    read = AsyncMock(return_value={**c.common, "item": {"units": units}})
    monkeypatch.setattr(form, "TemplateDraftSectionBotApi", lambda service: NS(prepare_question=answer))
    monkeypatch.setattr(form, "ConstructionUnitCatalogBotApi", lambda service: NS(read=read))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "q_add")
    await click(c, "q_type", form.AUTHORABLE_QUESTION_TYPES.index("NUMBER"))
    await click(c, "q_required")
    await click(c, "q_units")
    await click(c, "q_unit", 7)
    assert c.data[cards.VIEW]["phase"] == "question_units"
    await click(c, "q_unit_page", 1)
    await click(c, "q_unit", 7)
    assert c.data[cards.VIEW]["phase"] == "question_text"
    c.message.text = "Area"
    await form.question_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "header_review"
    assert answer.await_args.kwargs["unit_code"] == "M2"
    assert "Квадратний метр — м²" in c.message.answer.await_args.args[0]
    assert c.data[cards.VIEW]["header_request"]["body"]["question"]["unit_code"] == "M2"
    read.assert_awaited_once_with(telegram_user_id=123, tenant_id=c.tenant, expected_user_id=c.user)

# CON_037_TELEGRAM_QUESTION_UNIT_V1


def test_condition_request_clears_only_show_if_and_rejects_forward_source_and_gate():
    from services.construction.construction_template_draft_label_bot_api import condition_request, editable_fields

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    first = raw["section_references"][0]["questions"]
    later = raw["section_references"][1]["questions"][0]
    change = condition_request(raw, first[1]["id"])
    body = change["request"]["body"]
    assert body["fields"] == {"show_if": None}
    assert editable_fields("QUESTION", body)
    assert not editable_fields("SECTION", body)
    assert raw["definition"]["sections"][0]["questions"][1]["show_if"]["value"] == "YES"
    for target, source in ((first[1], later), (first[0], first[1])):
        with pytest.raises(ConstructionApiClientError) as caught:
            condition_request(raw, target["id"], source_id=source["id"], value="YES")
        assert caught.value.status_code == 422


@pytest.mark.asyncio
async def test_condition_controls_pin_earlier_question_and_confirm_boolean_false(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_condition as form

    c = structure_screen
    section = c.raw["definition"]["sections"][0]
    flag = {
        **deepcopy(section["questions"][1]), "code": "HAS_ACCESS", "label_key": "access",
        "question_type": "BOOLEAN", "sort_order": 15, "unit_code": None,
        "formula_type": None, "input_schema": {}, "validation_schema": {}, "show_if": None,
    }
    section["questions"].insert(1, flag)
    c.raw["definition"]["labels"]["en"]["access"] = "Has access?"
    refs = c.raw["section_references"][0]["questions"]
    refs.insert(1, {"id": str(uuid4()), "code": "HAS_ACCESS", "row_version": 1})
    c.raw["definition_hash"] = c.current["definition_hash"] = digest(c.raw["definition"])
    c.current["question_count"] = 4
    api = NS(read_draft=AsyncMock(return_value={**c.common, "item": addition_item(c.raw)}))
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: api)
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 0)
    assert not any(button.callback_data.startswith("OTC:cond_open:")
                   for row in c.sent.await_args.kwargs["reply_markup"].inline_keyboard for button in row)
    await click(c, "str_qp", 0)
    await click(c, "str_question", 2)
    await click(c, "cond_open")
    assert c.data[cards.VIEW]["condition_choices"] == [refs[0]["id"], refs[1]["id"]]
    await click(c, "cond_src", 1)
    assert c.data[cards.VIEW]["condition_choices"] == [False, True]
    await click(c, "cond_value", 0)
    view = c.data[cards.VIEW]
    assert view["phase"] == "header_review"
    request = view["header_request"]
    assert request["item_id"] == refs[2]["id"]
    assert request["body"]["fields"] == {
        "show_if": {"question_code": "HAS_ACCESS", "operator": "EQ", "value": False},
    }
    assert "Has access?" in c.sent.await_args.kwargs["text"]

# CON_038_TELEGRAM_DISPLAY_CONDITION_V1


def test_numeric_bound_change_preserves_other_rules_and_decimal_precision():
    from services.construction.construction_template_draft_label_bot_api import (
        editable_fields, numeric_bound_request,
    )

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    question = raw["definition"]["sections"][0]["questions"][1]
    question["validation_schema"]["format"] = "decimal"
    question["input_schema"]["exclusiveMaximum"] = "20"
    identity = raw["section_references"][0]["questions"][1]["id"]

    change = numeric_bound_request(raw, identity, field="maximum", value="12,1234567890123456789")
    body = change["request"]["body"]
    assert editable_fields("QUESTION", body)
    assert body["fields"]["validation_schema"] == {
        "minimum": "0", "maximum": "12.1234567890123456789", "format": "decimal",
    }
    assert question["validation_schema"] == {"minimum": "0", "format": "decimal"}
    cleared = numeric_bound_request(raw, identity, field="minimum", value=None)
    assert cleared["request"]["body"]["fields"]["validation_schema"] == {"format": "decimal"}
    with pytest.raises(ConstructionApiClientError) as caught:
        numeric_bound_request(raw, identity, field="minimum", value="20")
    assert caught.value.code == "TEMPLATE_BOUNDS_CONFLICT"


@pytest.mark.asyncio
async def test_numeric_bound_uses_existing_header_preview(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_header as editor
    from services.construction.construction_template_draft_label_bot_api import numeric_bound_request

    c = structure_screen
    item = addition_item(c.raw)

    async def prepare(**kwargs):
        change = numeric_bound_request(item, kwargs["item_id"], field=kwargs["field"], value=kwargs["value"])
        return {**c.common, **change}

    write = AsyncMock()
    api = NS(
        read_draft=AsyncMock(return_value={**c.common, "item": item}),
        prepare_header=AsyncMock(side_effect=prepare), write_header=write,
    )
    monkeypatch.setattr(handler, "TemplateDraftLabelBotApi", lambda service: api)
    monkeypatch.setattr(editor, "TemplateDraftHeaderBotApi", lambda service: api)
    monkeypatch.setattr(editor, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 1)
    await click(c, "str_bounds")
    await click(c, "str_bound", 1)
    assert c.data[cards.VIEW]["header_edit"]["field"] == "maximum"
    c.message.text = "12,25"
    await editor.header_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "header_review"
    assert c.data[cards.VIEW]["header_request"]["body"]["fields"] == {
        "validation_schema": {"minimum": "0", "maximum": "12.25"},
    }
    assert "12.25" in c.message.answer.await_args.args[0]
    write.assert_not_awaited()

# CON_038_TELEGRAM_NUMERIC_BOUNDS_V1


def test_advanced_rule_validates_nested_conditions_and_isolated_schemas():
    from handlers.construction import construction_template_draft_rules as form
    from services.construction.construction_template_draft_label_bot_api import editable_fields, question_rule_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    identity = raw["section_references"][0]["questions"][1]["id"]
    rule = form.parse_rule('{"all":[{"any":[{"question_code":"DEMO_GATE","operator":"IS_SET"}]}]}')
    request = question_rule_request(raw, identity, "show_if", rule)
    assert editable_fields("QUESTION", request["body"])
    assert request["body"]["fields"] == {"show_if": rule}
    for field in ("input_schema", "validation_schema"):
        schema = {"type": "string", "format": "decimal", "minimum": "0.0000000001"}
        request = question_rule_request(raw, identity, field, schema)
        assert request["body"]["fields"] == {field: schema}
    with pytest.raises(ValueError):
        form.parse_rule('{"maximum":0.1}')
    with pytest.raises(ValueError):
        form.parse_rule('{"maximum":"1","maximum":"2"}')
    with pytest.raises(ConstructionApiClientError):
        question_rule_request(raw, identity, "show_if", {"question_code": "PAINT_GATE", "operator": "IS_SET"})


@pytest.mark.asyncio
async def test_advanced_rule_accumulates_json_and_previews_before_mutation(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_rules as form

    c = structure_screen
    read = AsyncMock(return_value={**c.common, "item": addition_item(c.raw)})
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: NS(read_draft=read))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 1)
    await click(c, "rule_open")
    await click(c, "rule_field", 0)
    assert c.data[cards.VIEW]["phase"] == "rule_input"
    assert "DEMO_GATE" in c.sent.await_args.kwargs["text"]

    c.message.text = '{"all": ['
    await form.rule_message(c.message, c.state)
    await click(c, "rule_check")
    assert c.data[cards.VIEW]["phase"] == "rule_input"
    c.message.text = '{"question_code": "DEMO_GATE", "operator": "IS_SET"}]}'
    await form.rule_message(c.message, c.state)
    await click(c, "rule_check")
    assert c.data[cards.VIEW]["phase"] == "header_review"
    request = c.data[cards.VIEW]["header_request"]
    assert request["body"]["fields"] == {
        "show_if": {"all": [{"question_code": "DEMO_GATE", "operator": "IS_SET"}]},
    }
    assert not c.data.get(cards.HEADER_PENDING)

# CON_038_TELEGRAM_ADVANCED_RULES_V1


@pytest.mark.parametrize("source, policy", [
    ("MASTER", "CURRENT_PUBLISHED"), ("ORGANIZATION", "PINNED"), (None, None),
])
def test_work_type_binding_request_writes_only_canonical_fields(source, policy):
    from services.construction.construction_template_draft_label_bot_api import (
        WORK_TYPE_BINDING_FIELDS, editable_fields, work_type_binding_request,
    )

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    question_id = raw["section_references"][0]["questions"][1]["id"]
    choice = None if source is None else {
        "source": source, "id": str(uuid4()), "version_id": str(uuid4()),
    }
    request = work_type_binding_request(raw, question_id, choice=choice, policy=policy)
    body = request["body"]
    assert editable_fields("QUESTION", body)
    assert set(body["fields"]) == set(WORK_TYPE_BINDING_FIELDS)
    assert body["fields"]["work_type_source"] == source
    assert body["fields"]["work_type_version_policy"] == policy
    assert body["fields"]["work_type_id"] == (None if choice is None else choice["id"])
    assert body["fields"]["pinned_work_type_version_id"] == (
        choice["version_id"] if policy == "PINNED" else None
    )


@pytest.mark.asyncio
async def test_question_binding_selects_the_exact_published_version_before_save(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_binding as form

    c = structure_screen
    work_type_id, version_id = str(uuid4()), str(uuid4())
    published = AsyncMock(return_value={
        **c.common, "next_cursor": None, "items": [{
            "work_type": {"id": work_type_id, "active": True},
            "latest_version": {"version_id": version_id, "version": 3, "name": "Wall coating"},
        }],
    })
    read = AsyncMock(return_value={**c.common, "item": addition_item(c.raw)})
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: NS(read_draft=read))
    monkeypatch.setattr(form, "WorkCatalogBotApi", lambda service: NS(list_org_types=published))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)

    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 1)
    await click(c, "wb_open")
    await click(c, "wb_org")
    assert published.await_args.kwargs["published_only"] is True
    await click(c, "wb_pick", 0)
    assert c.data[cards.VIEW]["phase"] == "work_binding_policy"
    await click(c, "wb_pin")
    view = c.data[cards.VIEW]
    assert view["phase"] == "header_review"
    assert view["header_request"]["body"]["fields"] == {
        "work_type_source": "ORGANIZATION", "work_type_id": work_type_id,
        "work_type_version_policy": "PINNED", "pinned_work_type_version_id": version_id,
    }
    assert "Wall coating · v3" in c.sent.await_args.kwargs["text"]
    assert not c.data.get(cards.HEADER_PENDING)

# CON_039_TELEGRAM_QUESTION_BINDING_V1


def test_add_and_move_custom_phase_preserves_base_phase_order():
    from services.construction.construction_template_draft_label_bot_api import editable_fields
    from services.construction.construction_template_draft_section_bot_api import (
        prepare_request, section_move_request,
    )
    from services.construction.construction_organization_template_definitions import (
        validate_organization_template_definition,
    )

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    request, _ = prepare_request(raw, phase="DEMOLITION", title="Company check", custom=True)
    body = request["body"]
    section = body["section"]
    assert section["work_phase_code"] == section["code"]
    assert section["after_base_phase_code"] == "DEMOLITION"
    assert 10 < section["sort_order"] < 20
    assert section["questions"][0]["work_phase_code"] == section["code"]

    identity = str(uuid4())
    raw["definition"]["labels"] = body["labels"]
    raw["definition"]["sections"].insert(1, section)
    raw["definition"] = validate_organization_template_definition(
        raw["definition"], source_language=raw["source_language"],
    ).payload()
    raw["section_references"].insert(1, {
        "id": identity, "code": section["code"], "row_version": 1,
        "questions": [{"id": str(uuid4()), "code": section["questions"][0]["code"], "row_version": 1}],
    })
    raw = addition_item(raw)
    moved = section_move_request(raw, section_id=identity, phase="PAINT_FINISH")
    patch = moved["request"]["body"]
    assert editable_fields("SECTION", patch)
    assert patch["fields"]["after_base_phase_code"] == "PAINT_FINISH"
    assert patch["fields"]["sort_order"] > 20
    assert set(patch["fields"]) == {"after_base_phase_code", "sort_order"}
    with pytest.raises(ConstructionApiClientError):
        section_move_request(raw, section_id=raw["section_references"][0]["id"], phase="PAINT_FINISH")


@pytest.mark.asyncio
async def test_telegram_custom_phase_picks_anchor_before_name(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_section as form
    from services.construction.construction_template_draft_section_bot_api import prepare_request

    c = structure_screen
    raw = addition_item(c.raw)

    async def prepare(**kwargs):
        request, gate = prepare_request(raw, **{key: kwargs[key] for key in ("phase", "title", "custom")})
        return {**c.common, "request": request, "gate": gate}

    preview = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(form, "TemplateDraftSectionBotApi", lambda service: NS(prepare_section=preview))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "sec_custom")
    await click(c, "sec_phase", 0)
    assert c.data[cards.VIEW]["section_mode"] == "custom"
    c.message.text = "Company check"
    await form.section_name_message(c.message, c.state)
    assert c.data[cards.VIEW]["phase"] == "header_review"
    assert preview.await_args.kwargs["custom"] is True
    assert c.data[cards.VIEW]["header_request"]["body"]["section"]["after_base_phase_code"] == "DEMOLITION"
    assert "Після базового етапу" in c.message.answer.await_args.args[0]
    assert not c.data.get(cards.HEADER_PENDING)

# CON_039A_TELEGRAM_CUSTOM_PHASES_V1


@pytest.mark.parametrize("field, value, fields", [
    ("ORG_CONSTANT", "org.height", {"default_source": "ORG_CONSTANT", "default_value": {"field": "org.height"}}),
    ("PROJECT_VALUE", "room.width", {"default_source": "PROJECT_VALUE", "default_value": {"field": "room.width"}}),
    ("PROJECT_VALUE", None, {"default_source": "NONE", "default_value": None}),
    ("help_media_ref", "guide.wall", {"help_media_ref": "guide.wall"}),
    ("help_media_ref", None, {"help_media_ref": None}),
])
def test_question_detail_patch(field, value, fields):
    from services.construction.construction_template_draft_label_bot_api import (
        editable_fields, question_detail_request,
    )

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    identity = raw["section_references"][0]["questions"][1]["id"]
    question = raw["definition"]["sections"][0]["questions"][1]
    question.update(default_source="ORG_CONSTANT", default_value={"field": "org.width"}, help_media_ref="guide.old")
    before = deepcopy(raw)
    request = question_detail_request(raw, identity, field, value)
    assert raw == before
    assert request["body"] == {"expected_row_version": 8, "fields": fields}
    assert editable_fields("QUESTION", request["body"])
    assert not editable_fields("SECTION", request["body"])
    question.update(fields)
    assert digest(raw["definition"]) == request["definition_hash"]


@pytest.mark.parametrize("field, value", [
    ("ORG_CONSTANT", "123"), ("PROJECT_VALUE", "price"), ("help_media_ref", "a/b"),
    ("help_text", "a" * 121), ("help_text", "a" + chr(10) + "b"), ("help_text", " "),
])
def test_question_detail_invalid(field, value):
    from services.construction.construction_template_draft_label_bot_api import question_detail_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    rows = raw["section_references"][0]["questions"]
    with pytest.raises((ValueError, ConstructionApiClientError)):
        question_detail_request(raw, rows[1]["id"], field, value)
    with pytest.raises(ConstructionApiClientError):
        question_detail_request(raw, rows[0]["id"], "PROJECT_VALUE", "room.height")


def test_question_help_preserves_shared_labels_and_removes_unused_translations():
    from services.construction.construction_template_draft_label_bot_api import (
        editable_fields, question_detail_request,
    )

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    identity = raw["section_references"][0]["questions"][1]["id"]
    definition = raw["definition"]
    question = definition["sections"][0]["questions"][1]
    question["help_text_key"] = "title"
    before = deepcopy(definition["labels"])
    request = question_detail_request(raw, identity, "help_text", "Measure both walls")
    body = request["body"]
    assert editable_fields("QUESTION", body)
    key = body["fields"]["help_text_key"]
    assert key != "title"
    assert body["labels"]["en"][key] == "Measure both walls"
    assert body["labels"]["uk"] == before["uk"]
    assert body["labels"]["en"]["title"] == before["en"]["title"]
    question.update(body["fields"])
    definition["labels"] = body["labels"]
    assert request["definition_hash"] == digest(definition)
    definition["labels"]["uk"][key] = "Виміряйте обидві стіни"
    cleared = question_detail_request(raw, identity, "help_text", None)["body"]
    assert cleared["fields"] == {"help_text_key": None}
    assert cleared["labels"] == before
    question.update(cleared["fields"])
    definition["labels"] = cleared["labels"]
    assert digest(definition) == question_detail_request(raw, identity, "help_text", None)["definition_hash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("index, text, field", [
    (0, "org.height", "default_source"), (1, "project.width", "default_source"),
    (2, "Measure <wall>", "help_text_key"), (3, "guide.wall", "help_media_ref"),
])
async def test_question_detail_review_and_retry(structure_screen, monkeypatch, index, text, field):
    from handlers.construction import construction_template_draft_rules as form
    from handlers.construction import construction_template_draft_header as editor

    c = structure_screen
    item = addition_item(c.raw)
    write = AsyncMock(side_effect=[TimeoutError(), {**c.common, "item": item}])
    api = NS(read_draft=AsyncMock(return_value={**c.common, "item": item}), write_header=write)
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: api)
    monkeypatch.setattr(form, "TemplateDraftStructureBotApi", lambda service: c.structure_api)
    monkeypatch.setattr(editor, "TemplateDraftHeaderBotApi", lambda service: api)
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    monkeypatch.setattr(editor, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 0)
    await click(c, "detail_open")
    await click(c, "detail_field", 0)
    assert c.data[cards.VIEW]["phase"] == "detail_menu"
    await click(c, "detail_field", 2)
    assert c.data[cards.VIEW]["phase"] == "rule_input"
    await click(c, "rule_back")
    await click(c, "str_qp", 0)
    await click(c, "str_question", 1)
    await click(c, "detail_open")
    await click(c, "detail_field", index)
    assert c.data[cards.VIEW]["phase"] == "rule_input"
    c.message.text = text
    await form.rule_message(c.message, c.state)
    await click(c, "rule_check")
    assert c.data[cards.VIEW]["phase"] == "header_review"
    request = c.data[cards.VIEW]["header_request"]
    assert field in request["body"]["fields"]
    assert request["item_id"] == item["section_references"][0]["questions"][1]["id"]
    if index == 2:
        assert "&lt;wall&gt;" in c.sent.await_args.kwargs["text"]
    write.assert_not_awaited()
    await click(c, "hdr_save")
    await click(c, "hdr_retry")
    assert write.await_count == 2
    assert write.await_args_list[0].kwargs == write.await_args_list[1].kwargs
    assert c.data[cards.VIEW]["phase"] == "header_saved"

@pytest.mark.parametrize("field", ["input_schema", "validation_schema"])
@pytest.mark.parametrize("schema", [
    {"pattern": "["},
    {"minLength": 8, "maxLength": 3},
    {"minItems": 2, "maxItems": 1},
    {"exclusiveMinimum": "2.5", "maximum": "2.5"},
    {"items": {"pattern": "["}},
    {"properties": {"width": {"minLength": 9, "maxLength": 2}}},
])
def test_con038_invalid_schema_before_review(field, schema):
    from services.construction.construction_template_draft_label_bot_api import question_rule_request

    raw = addition_item(draft_data(version(uuid4()), uuid4()))
    identity = raw["section_references"][0]["questions"][1]["id"]
    before = deepcopy(raw)
    with pytest.raises(ConstructionApiClientError) as caught:
        question_rule_request(raw, identity, field, schema)
    assert caught.value.status_code == 422
    assert raw == before


@pytest.mark.asyncio
@pytest.mark.parametrize("index, field", [(1, "input_schema"), (2, "validation_schema")])
async def test_con038_schema_fix_before_review(structure_screen, monkeypatch, index, field):
    from handlers.construction import construction_template_draft_rules as form

    c = structure_screen
    api = NS(read_draft=AsyncMock(return_value={**c.common, "item": addition_item(c.raw)}))
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: api)
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 1)
    await click(c, "rule_open")
    await click(c, "rule_field", index)
    c.message.text = '{"minLength": 8, "maxLength": 3}'
    await form.rule_message(c.message, c.state)
    await click(c, "rule_check")
    view = c.data[cards.VIEW]
    assert view["phase"] == "rule_input"
    assert "header_request" not in view
    assert form.tr("rule_invalid", view["language"]) in c.sent.await_args.kwargs["text"]
    await click(c, "rule_reset")
    c.message.text = '{"minimum": "1.25", "maximum": "4.75"}'
    await form.rule_message(c.message, c.state)
    await click(c, "rule_check")
    view = c.data[cards.VIEW]
    assert view["phase"] == "header_review"
    assert view["header_request"]["body"]["fields"] == {
        field: {"minimum": "1.25", "maximum": "4.75"},
    }
    assert not c.data.get(cards.HEADER_PENDING)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["MASTER", "ORGANIZATION"])
async def test_con039_reads_exact_published_version(monkeypatch, source):
    from services.construction import construction_organization_templates_bot_api as service

    work, pinned = uuid4(), uuid4()
    question = {
        "work_type_source": source, "work_type_id": str(work),
        "pinned_work_type_version_id": str(pinned),
    }
    result = {"language": "uk", "version": {"name": "Painting", "version": 2}}
    master = AsyncMock(return_value={**result, "localized_name": "Фарбування"})
    org = AsyncMock(return_value=result)
    monkeypatch.setattr(service, "WorkCatalogBotApi", lambda entry: NS(
        get_master_type=master, get_org_type=org,
    ))
    api = NS(entry=NS())
    binding = {"telegram_user_id": 123, "tenant_id": uuid4(), "expected_user_id": uuid4()}

    async def read():
        return await TemplateDraftStructureBotApi.pinned_work(
            api, question, expected_language="uk", **binding,
        )

    label = await read()
    args = dict(work_type_id=work, version_id=pinned, **binding)
    if source == "MASTER":
        assert label == "Фарбування · v2"
        master.assert_awaited_once_with(**args)
        org.assert_not_awaited()
        selected = master
    else:
        assert label == "Painting · v2"
        org.assert_awaited_once_with(status="PUBLISHED", **args)
        master.assert_not_awaited()
        selected = org
    selected.side_effect = ConstructionApiClientError(status_code=404, code="not_found")
    assert await read() is None
    selected.side_effect = ConstructionApiClientError(status_code=403, code="forbidden")
    with pytest.raises(ConstructionApiClientError) as caught:
        await read()
    assert caught.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("policy, label", [
    ("PINNED", "Wall <paint> · v2"), ("PINNED", None), ("CURRENT_PUBLISHED", None),
])
async def test_con039_question_card_shows_pinned_version(structure_screen, policy, label):
    c = structure_screen
    question = c.raw["definition"]["sections"][0]["questions"][1]
    question.update(
        work_type_source="ORGANIZATION", work_type_id=str(uuid4()),
        work_type_version_policy=policy,
        pinned_work_type_version_id=str(uuid4()) if policy == "PINNED" else None,
    )
    c.raw["definition_hash"] = c.current["definition_hash"] = digest(c.raw["definition"])
    c.structure_api.pinned_work = AsyncMock(return_value=label)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 1)
    text = c.sent.await_args.kwargs["text"]
    if policy == "PINNED":
        c.structure_api.pinned_work.assert_awaited_once()
        target = c.structure_api.pinned_work.await_args.args[0]
        assert target["pinned_work_type_version_id"] == question["pinned_work_type_version_id"]
        assert ("Wall &lt;paint&gt; · v2" if label else handler.tr("pinned_missing", "uk")) in text
    else:
        c.structure_api.pinned_work.assert_not_awaited()
    assert question["work_type_id"] not in text
    assert not c.data.get(cards.HEADER_PENDING)


def choice_draft(raw, kind):
    item = addition_item(raw)
    section = item["definition"]["sections"][0]
    question = section["questions"][1]
    question.update(
        question_type=kind, unit_code=None, formula_type=None, validation_schema={}, input_schema={},
        options=[{"value": "RED", "label_key": "title"}, {"value": "BLUE", "label_key": "blue"}],
    )
    item["definition"]["labels"]["en"]["blue"] = "Blue"
    item["definition"]["labels"]["uk"]["blue"] = "Синій"
    item["definition_hash"] = digest(item["definition"])
    return item


@pytest.mark.parametrize("kind", ["SINGLE_CHOICE", "MULTI_CHOICE"])
def test_con037_option_edit(kind):
    from services.construction.construction_template_draft_label_bot_api import editable_fields, option_request

    item = choice_draft(draft_data(version(uuid4()), uuid4()), kind)
    original = deepcopy(item)
    rows = item["section_references"][0]["questions"]
    identity = rows[1]["id"]
    body = option_request(item, identity, 0, "Red")["body"]
    assert editable_fields("QUESTION", body)
    assert body["fields"]["options"][0]["value"] == "RED"
    assert body["labels"]["en"]["title"] == "Starter"
    assert body["labels"]["en"][body["fields"]["options"][0]["label_key"]] == "Red"
    assert body["labels"]["uk"]["blue"] == "Синій"
    assert "blue" not in option_request(item, identity, 1, "Sky")["body"]["labels"]["uk"]
    assert "blue" not in option_request(item, identity, 1, None)["body"]["labels"]["en"]
    assert len(option_request(item, identity, 2, "Green")["body"]["fields"]["options"]) == 3
    assert item == original
    dependent = deepcopy(item["definition"]["sections"][0]["questions"][1])
    dependent.update(code="FOLLOW_UP", sort_order=30, show_if={
        "question_code": "AREA", "operator": "EQ" if kind == "SINGLE_CHOICE" else "CONTAINS", "value": "BLUE",
    })
    dependent_item = deepcopy(item)
    dependent_item["definition"]["sections"][0]["questions"].append(dependent)
    dependent_item["section_references"][0]["questions"].append({
        "id": str(uuid4()), "code": "FOLLOW_UP", "row_version": 1,
    })
    with pytest.raises(ConstructionApiClientError):
        option_request(dependent_item, identity, 1, None)
    assert option_request(dependent_item, identity, 1, "Sky")["body"]["fields"]["options"][1]["value"] == "BLUE"
    with pytest.raises(ConstructionApiClientError):
        option_request(item, rows[0]["id"], 0, "New")
    section = item["definition"]["sections"][0]
    section["questions"][1]["options"].pop()
    for labels in item["definition"]["labels"].values():
        labels.pop("blue", None)
    with pytest.raises(ConstructionApiClientError):
        option_request(item, identity, 0, None)


@pytest.mark.asyncio
async def test_con037_option_review(structure_screen, monkeypatch):
    from handlers.construction import construction_template_draft_rules as form

    c = structure_screen
    item = choice_draft(c.raw, "SINGLE_CHOICE")
    c.current["definition_hash"] = c.raw["definition_hash"] = item["definition_hash"]
    api = NS(read_draft=AsyncMock(return_value={**c.common, "item": item}))
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: api)
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 1)
    await click(c, "opt_open")
    assert c.data[cards.VIEW]["option_indices"] == [0, 1]
    await click(c, "opt_pick", 1)
    c.message.text = "Sky <blue>"
    await form.rule_message(c.message, c.state)
    await click(c, "rule_check")
    view = c.data[cards.VIEW]
    assert view["phase"] == "header_review"
    body = view["header_request"]["body"]
    assert body["fields"]["options"][1]["value"] == "BLUE"
    assert body["labels"]["en"]["blue"] == "Sky <blue>"
    assert "Sky &lt;blue&gt;" in c.sent.await_args.kwargs["text"]
    assert not c.data.get(cards.HEADER_PENDING)


@pytest.mark.parametrize("kind, field, value", [
    ("NUMBER", "unit_code", None),
    ("NUMBER", "formula_type", "RECTANGLE"),
    ("CALCULATED", "formula_type", "WALL_NET_AREA"),
    ("PHOTO", "photo_policy", "REQUIRED"),
    ("TEXT", "photo_policy", "OPTIONAL"),
])
def test_con037_question_setting_request(kind, field, value):
    from services.construction.construction_template_draft_label_bot_api import (
        editable_fields, question_setting_request,
    )

    item = addition_item(draft_data(version(uuid4()), uuid4()))
    question = item["definition"]["sections"][0]["questions"][1]
    question.update(
        question_type=kind,
        unit_code="M2" if kind in ("NUMBER", "CALCULATED") else None,
        formula_type="DIRECT" if kind == "CALCULATED" else None,
        photo_policy="OPTIONAL" if kind == "PHOTO" else "NONE",
    )
    before = deepcopy(item)
    identity = item["section_references"][0]["questions"][1]["id"]
    request = question_setting_request(item, identity, field, value)
    assert item == before
    assert request["body"]["fields"] == {field: value}
    assert editable_fields("QUESTION", request["body"])
    assert not editable_fields("SECTION", request["body"])
    question[field] = value
    assert request["definition_hash"] == digest(item["definition"])


@pytest.mark.parametrize("kind, field, value", [
    ("CALCULATED", "formula_type", None),
    ("PHOTO", "photo_policy", "NONE"),
    ("TEXT", "unit_code", "M2"),
    ("NUMBER", "unit_code", "INVALID"),
    ("NUMBER", "formula_type", "INVALID"),
])
def test_con037_question_setting_rejects_invalid_change(kind, field, value):
    from services.construction.construction_template_draft_label_bot_api import question_setting_request

    item = addition_item(draft_data(version(uuid4()), uuid4()))
    question = item["definition"]["sections"][0]["questions"][1]
    question.update(
        question_type=kind, unit_code=None,
        formula_type="DIRECT" if kind == "CALCULATED" else None,
        photo_policy="OPTIONAL" if kind == "PHOTO" else "NONE",
    )
    rows = item["section_references"][0]["questions"]
    with pytest.raises(ConstructionApiClientError):
        question_setting_request(item, rows[1]["id"], field, value)
    with pytest.raises(ConstructionApiClientError):
        question_setting_request(item, rows[0]["id"], "photo_policy", "REQUIRED")


@pytest.mark.asyncio
@pytest.mark.parametrize("setting, field, expected", [
    (0, "unit_code", "MM"),
    (1, "formula_type", "RECTANGLE"),
    (2, "photo_policy", "REQUIRED"),
])
async def test_con037_question_setting_review(structure_screen, monkeypatch, setting, field, expected):
    from handlers.construction import construction_template_draft_rules as form

    c = structure_screen
    item = addition_item(c.raw)
    api = NS(read_draft=AsyncMock(return_value={**c.common, "item": item}))
    units = AsyncMock(return_value={**c.common, "item": {"units": [
        {"code": "M2", "label": "Квадратний метр", "symbol": "м²"},
        {"code": "MM", "label": "Міліметр", "symbol": "мм"},
    ]}})
    monkeypatch.setattr(form, "TemplateDraftLabelBotApi", lambda service: api)
    monkeypatch.setattr(form, "ConstructionUnitCatalogBotApi", lambda service: NS(read=units))
    monkeypatch.setattr(form, "construction_bot_api_entry", handler.construction_bot_api_entry)
    await open_draft(c)
    await click(c, "str_sections")
    await click(c, "str_section", 0)
    await click(c, "str_question", 0)
    await click(c, "setting_open", 2)
    assert c.data[cards.VIEW]["phase"] == "structure_question"
    await click(c, "str_qp", 0)
    await click(c, "str_question", 1)
    await click(c, "setting_open", setting)
    view = c.data[cards.VIEW]
    assert view["phase"] == "setting_choices"
    choices = view["setting_choices"]
    position = next(i for i, (code, _) in enumerate(choices) if code == expected)
    await click(c, "setting_pick", len(choices))
    assert c.data[cards.VIEW]["phase"] == "setting_choices"
    await click(c, "setting_pick", position)
    view = c.data[cards.VIEW]
    assert view["phase"] == "header_review"
    assert view["header_request"]["body"]["fields"] == {field: expected}
    assert choices[position][1] in c.sent.await_args.kwargs["text"]
    assert not c.data.get(cards.HEADER_PENDING)
