"""Stage 3 work catalog over the scoped Telegram HTTP session."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from api.routes.construction_price_books import cursor_for
from handlers.construction import construction_stage2_settings as shell
from handlers.construction import construction_work_catalog as handler
from services.construction.construction_api_client import ConstructionApiClientError, PlatformApiClientSession
from services.construction.construction_work_catalog_bot_api import WorkCatalogBotApi
from test_construction_bot_stage2_settings import click, language_data, screen


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "language", "version", "unavailable", "denied"])
async def test_catalog_validates_localized_names_and_falls_back_only_on_translation_unavailable(fault):
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    item_id = str(uuid4())
    row = dict(id=item_id, name="Painting", unit_code="M2", work_phase_code="PAINT_FINISH",
               source_language="en", active=True, row_version=7)
    name = dict(item_id=item_id, display_text="Фарбування", source_language="en",
                source_version=6 if fault == "version" else 7, translation_status="VERIFIED")
    meta = {"pagination": {"next_cursor": None}}
    translated = meta | {"translations": {
        "target_language": "de" if fault == "language" else "uk", "names": [name],
    }}
    async def request(method, path, *, session, params):
        assert method == "GET" and path == "construction/settings/work-items"
        assert params["limit"] == 6
        if "include_translations" not in params:
            assert fault == "unavailable"
            return NS(data=[row], meta=meta, request_id="local")
        if fault in ("unavailable", "denied"):
            raise ConstructionApiClientError(
                status_code=503 if fault == "unavailable" else 403,
                code="TRANSLATION_UNAVAILABLE" if fault == "unavailable" else "forbidden",
            )
        return NS(data=[row], meta=translated, request_id="local")

    transport = AsyncMock(side_effect=request)
    entry = NS(_presentation=AsyncMock(return_value=(session, {"language": "uk"})),
               api=NS(construction=NS(_request=transport)))
    pending = WorkCatalogBotApi(entry).list_items(
        telegram_user_id=123, tenant_id=session.tenant_id, expected_user_id=session.user_id,
    )
    if fault in ("language", "version", "denied"):
        with pytest.raises(ConstructionApiClientError):
            await pending
        assert transport.await_count == 1
    else:
        result = await pending
        assert result["items"] == [{"id": item_id, "name": "Painting" if fault else "Фарбування"}]
        assert transport.await_count == (2 if fault == "unavailable" else 1)


@pytest.mark.asyncio
async def test_opens_from_settings_and_rejects_stale_catalog_choice(screen, monkeypatch):
    c = screen
    item_id = str(uuid4())
    api = NS(
        list_items=AsyncMock(return_value={
            "language": "uk", "original": False, "next_cursor": None,
            "items": [{"id": item_id, "name": "Фарбування"}],
        }),
        get_item=AsyncMock(return_value={
            "language": "uk", "original": False, "name": "<Фарбування>", "unit": "м²", "active": True,
        }),
    )
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    assert "Роботи й прайси" in c.sent.await_args.kwargs["text"]

    action = handler.cb(c.data[handler.VIEW], "0")
    c.callback.data = action
    await handler.catalog_callback(c.callback, c.state)
    assert api.get_item.await_args.kwargs["item_id"] == UUID(item_id)
    assert "&lt;Фарбування&gt;" in c.sent.await_args.kwargs["text"]
    await handler.catalog_callback(c.callback, c.state)
    assert api.get_item.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["active", "name", "unit_code", "work_phase_code"])
async def test_work_edit_reviews_then_retries_with_same_key(screen, monkeypatch, field):
    c = screen
    item_id = str(uuid4())
    row = dict(
        id=item_id, name="Фарбування", unit_code="M2", work_phase_code="PAINT_FINISH",
        source_language="uk", active=True, row_version=7,
    )
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    transport = AsyncMock()
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk", "can_edit": True}))
    api.list_items = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None,
        "items": [{"id": item_id, "name": row["name"]}],
    })
    api.get_item = AsyncMock(return_value={
        "language": "uk", "original": False, "name": row["name"], "unit": "м²",
        "active": True, "can_edit": True, "item": row,
    })
    api.unit_options = AsyncMock(return_value={
        "language": "uk", "options": [("M2", "Квадратний метр"), ("M", "Метр")],
    })
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    c.sent.side_effect = lambda *, callback, **kwargs: NS(message_id=callback.message.message_id)

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("0")
    if field == "active":
        await act("toggle")
        expected = {"active": False}
    elif field == "unit_code":
        await act("unit")
        await act("pick1")
        expected = {"unit_code": "M"}
        assert "Квадратний метр → Метр" in c.sent.await_args.kwargs["text"]
    elif field == "work_phase_code":
        await act("phase")
        index = handler.PHASES.index("WATERPROOFING")
        for _ in range(index // handler.PAGE_SIZE):
            await act("choices_next")
        await act("pick" + str(index % handler.PAGE_SIZE))
        expected = {"work_phase_code": "WATERPROOFING"}
        assert "Фарбування й декоративні шари → Гідроізоляція" in c.sent.await_args.kwargs["text"]
    else:
        await act("rename")
        message = NS(
            from_user=c.callback.from_user, chat=c.callback.message.chat,
            text="Фарбування стін", answer=AsyncMock(return_value=NS(message_id=11)),
        )
        await handler.catalog_text_message(message, c.state)
        c.callback.message.message_id = 11
        expected = {"name": "Фарбування стін"}
    assert c.data[handler.VIEW]["phase"] == "review"
    transport.assert_not_awaited()
    transport.side_effect = [
        TimeoutError(),
        NS(data={**row, **expected, "row_version": 8, "changed": True}, meta={}, request_id="local"),
    ]
    await act("save")
    assert c.data[handler.VIEW]["phase"] == "pending"
    assert c.data[handler.VIEW]["menu_id"] == c.callback.message.message_id
    await act("retry")
    assert c.data[handler.VIEW]["phase"] == "done"
    first, second = transport.await_args_list
    assert first == second
    assert first.args == ("PATCH", f"construction/settings/work-items/{item_id}")
    assert first.kwargs["session"] == session
    assert first.kwargs["idempotency_key"]
    assert first.kwargs["json_body"] == {"expected_row_version": 7, **expected}


@pytest.mark.asyncio
async def test_work_creation_reviews_choices_then_retries_the_same_post(screen, monkeypatch):
    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    row = dict(
        id=str(uuid4()), name="Фарбування", unit_code="M2", work_phase_code="PAINT_FINISH",
        source_language="uk", active=True, row_version=1, changed=True,
    )
    transport = AsyncMock(side_effect=[TimeoutError(), NS(data=row, meta={}, request_id="local")])
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk", "can_edit": True}))
    api.list_items = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None, "items": [], "can_edit": True,
    })
    api.creation_options = AsyncMock(return_value={"language": "uk", "options": {
        "source_language": [("uk", "Українська")], "unit_code": [("M2", "Квадратний метр")],
    }})
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    c.sent.side_effect = lambda *, callback, **kwargs: NS(message_id=callback.message.message_id)

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("create")
    await act("pick0")
    message = NS(
        from_user=c.callback.from_user, chat=c.callback.message.chat,
        text=row["name"], answer=AsyncMock(return_value=NS(message_id=11)),
    )
    await handler.catalog_text_message(message, c.state)
    c.callback.message.message_id = 11
    await act("pick0")
    phase_index = handler.PHASES.index(row["work_phase_code"])
    for _ in range(phase_index // handler.PAGE_SIZE):
        await act("choices_next")
    await act("pick" + str(phase_index % handler.PAGE_SIZE))
    await act("pick0")
    assert c.data[handler.VIEW]["phase"] == "review"
    assert "Квадратний метр" in c.sent.await_args.kwargs["text"]
    assert "Фарбування й декоративні шари" in c.sent.await_args.kwargs["text"]
    transport.assert_not_awaited()
    await act("save")
    assert c.data[handler.VIEW]["phase"] == "pending"
    await act("retry")
    assert c.data[handler.VIEW]["phase"] == "done"
    first, second = transport.await_args_list
    assert first == second
    assert first.args == ("POST", "construction/settings/work-items")
    assert first.kwargs["session"] == session
    assert first.kwargs["idempotency_key"]
    assert first.kwargs["json_body"] == {
        name: value for name, value in row.items() if name not in ("id", "row_version", "changed")
    }


@pytest.mark.asyncio
async def test_price_books_use_scoped_cursor_and_exact_detail(screen, monkeypatch):
    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    first_ids = sorted(uuid4() for _ in range(handler.PAGE_SIZE + 1))
    city_id = str(uuid4())
    row = dict(
        id=str(first_ids[-1]), name="<Лісабон 2026>", currency="EUR", active=False,
        country_id=None, region_name=None, city_id=city_id,
        valid_from="2026-01-01", valid_until="2026-12-31", row_version=5,
    )
    first = [{**row, "id": str(book_id), "name": "Price book " + str(index)}
             for index, book_id in enumerate(first_ids[:-1])]
    cursor = cursor_for(session, first_ids[-2])
    path = "construction/settings/price-books"

    async def request(method, url, *, session, params=None):
        assert method == "GET"
        if url == path:
            assert params["limit"] == handler.PAGE_SIZE
            if "cursor" in params:
                assert params["cursor"] == cursor
                return NS(data=[row], meta={"pagination": {"next_cursor": None}}, request_id="local")
            return NS(data=first, meta={"pagination": {"next_cursor": cursor}}, request_id="local")
        assert url == path + "/" + row["id"]
        assert params == {"include_geography": "true"}
        return NS(data=row, meta={"geography": {
            "country_id": str(uuid4()), "country_name": "<Португалія>",
            "city_id": city_id, "city_name": "Лісабон",
        }}, request_id="local")

    transport = AsyncMock(side_effect=request)
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk"}))
    api.list_items = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None, "items": [],
    })
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    assert any(button.text == "Цінові довідники"
               for buttons in c.sent.await_args.kwargs["reply_markup"].inline_keyboard for button in buttons)

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("books")
    assert c.data[handler.VIEW]["book_next"] == cursor
    await act("books_next")
    await act("book0")
    assert c.data[handler.VIEW]["phase"] == "book"
    assert "book_name" not in str(c.sent.await_args.kwargs["reply_markup"])
    text = c.sent.await_args.kwargs["text"]
    assert "&lt;Лісабон 2026&gt;" in text
    assert "EUR" in text and "2026-12-31" in text and "Неактивний" in text
    assert "Область дії: Місто · Лісабон · &lt;Португалія&gt;" in text
    assert city_id not in text and row["id"] not in text
    await handler.catalog_callback(c.callback, c.state)
    assert transport.await_count == 3
    await act("books")
    assert transport.await_args.kwargs["params"]["cursor"] == cursor
    assert all(call.kwargs["session"] == session for call in transport.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["cursor", "detail", "geography"])
async def test_price_book_client_rejects_mismatched_response(fault):
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    ids = sorted(uuid4() for _ in range(handler.PAGE_SIZE))
    rows = [
        dict(id=str(book_id), name="Book", currency="EUR", active=True,
             country_id=str(uuid4()), city_id=None, region_name=None,
             valid_from="2026-01-01", valid_until="2026-12-31", row_version=1)
        for book_id in ids
    ]
    other = PlatformApiClientSession(uuid4(), session.tenant_id, SecretStr("test"))
    response = (
        NS(data=rows, meta={"pagination": {"next_cursor": cursor_for(other, ids[-1])}}, request_id="local")
        if fault == "cursor" else NS(
            data=rows[-1] if fault == "detail" else rows[0],
            meta={"geography": {
                "country_id": str(uuid4()), "country_name": "Other",
                "city_id": None, "city_name": None,
            }},
            request_id="local",
        )
    )
    transport = AsyncMock(return_value=response)
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk"}))
    with pytest.raises(ConstructionApiClientError) as caught:
        if fault == "cursor":
            await api.list_books()
        else:
            await api.get_book(book_id=ids[0])
    assert caught.value.status_code == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("action,text,fields", [
    ("book_name", "Лісабон 2028", {"name": "Лісабон 2028"}),
    ("book_dates", "2028-01-01 2028-12-31", {"valid_from": "2028-01-01", "valid_until": "2028-12-31"}),
    ("book_toggle", None, {"active": False}),
    ("book_currency", "dollar", {"currency": "USD"}),
])
async def test_price_book_edit_reviews_then_retries_same_patch(screen, monkeypatch, action, text, fields):
    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    row = dict(
        id=str(uuid4()), name="Лісабон 2027", currency="EUR", active=True,
        country_id=str(uuid4()), region_name=None, city_id=None,
        valid_from="2027-01-01", valid_until="2027-12-31", row_version=6,
    )
    receipt = NS(data={**row, **fields, "row_version": 7, "changed": True}, meta={}, request_id="local")
    replies = []
    if action == "book_currency":
        replies.append(NS(data={
            "tenant_id": str(session.tenant_id), "organization_default_currency": "EUR",
            "organization_updated_at": c.result["item"]["organization_updated_at"], "row_version": 41,
            "currencies": [{"code": "EUR", "name": "Euro"}, {"code": "USD", "name": "US Dollar"}],
        }, meta={}, request_id="local"))
    transport = AsyncMock(side_effect=[*replies, TimeoutError(), receipt])
    api = WorkCatalogBotApi(NS(
        _presentation=AsyncMock(return_value=(session, {
            "language": "uk", "name": "Org", "can_edit_pricing_profiles": True,
        })),
        api=NS(construction=NS(_request=transport)),
    ))
    api.list_items = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None, "items": [],
    })
    api.list_books = AsyncMock(return_value={"language": "uk", "next_cursor": None, "items": [row]})
    api.get_book = AsyncMock(return_value={"language": "uk", "item": row, "geography": None, "can_edit": True})
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    c.sent.side_effect = lambda *, callback, **kwargs: NS(message_id=callback.message.message_id)

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("books")
    await act("book0")
    await act(action)
    if action == "book_currency":
        assert c.data[handler.VIEW]["phase"] == "book_currency", c.sent.await_args.kwargs["text"]
    if text is not None:
        message = NS(
            from_user=c.callback.from_user, chat=c.callback.message.chat,
            text=text, answer=AsyncMock(return_value=NS(message_id=11)),
        )
        if action == "book_dates":
            message.text = "2028-12-31 2028-01-01"
            await handler.catalog_text_message(message, c.state)
            assert c.data[handler.VIEW]["phase"] == "book_input"
            message.text = text
        await handler.catalog_text_message(message, c.state)
        c.callback.message.message_id = 11
    if action == "book_currency":
        assert c.data[handler.VIEW]["book_currency_codes"] == ["USD"]
        await act("pick0")
        assert "EUR → USD" in c.sent.await_args.kwargs["text"]
        assert "Числові суми" in c.sent.await_args.kwargs["text"]
        assert [call.args for call in transport.await_args_list] == [
            ("GET", "construction/settings/currency"),
        ]
    else:
        transport.assert_not_awaited()
    assert c.data[handler.VIEW]["phase"] == "book_review"
    await act("save")
    assert c.data[handler.VIEW]["phase"] == "pending"
    await act("retry")
    assert c.data[handler.VIEW]["phase"] == "book_done"
    assert transport.await_count == (3 if action == "book_currency" else 2)
    first, second = transport.await_args_list[-2:]
    assert first == second
    assert first.args == ("PATCH", "construction/settings/price-books/" + row["id"])
    assert first.kwargs["session"] == session and first.kwargs["idempotency_key"]
    assert first.kwargs["json_body"] == {"expected_row_version": 6, **fields}


@pytest.mark.asyncio
async def test_book_place_options_preserve_country_and_selection_context():
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    country_id, city_id = uuid4(), uuid4()
    options = dict(
        kind="cities", country_id=str(country_id), next_page=None,
        items=[{"id": str(city_id), "name": "Лісабон"}],
    )
    result = NS(data=[], meta={"pagination": {"next_cursor": None}, "place_options": options}, request_id="local")
    transport = AsyncMock(return_value=result)
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk", "can_edit": True}))
    found = await api.book_place_options(kind="cities", country_id=country_id, query="Lisboa", page=2)
    assert found["items"] == options["items"]
    transport.assert_awaited_once_with(
        "GET", "construction/settings/price-books", session=session,
        params={"place_catalog": "cities", "country_id": str(country_id), "q": "Lisboa", "page": 2,
                "limit": handler.PAGE_SIZE},
    )
    options["country_id"] = str(uuid4())
    with pytest.raises(ConstructionApiClientError) as mismatch:
        await api.book_place_options(kind="cities", country_id=country_id)
    assert mismatch.value.status_code == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["country", "region", "city"])
@pytest.mark.parametrize("create", [True, False])
async def test_price_book_writes_only_reviewed_geography(screen, monkeypatch, scope, create):
    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    country, city = {"id": str(uuid4()), "name": "Португалія"}, {"id": str(uuid4()), "name": "Лісабон"}
    expected = {
        "name": "Тестовий прайс", "currency": "EUR", "active": True,
        "valid_from": "2027-01-01", "valid_until": "2027-12-31",
        "country_id": country["id"] if scope != "city" else None,
        "city_id": city["id"] if scope == "city" else None,
        "region_name": "Лісабонський регіон" if scope == "region" else None,
    }
    original = {
        **expected, "id": str(uuid4()), "row_version": 6, "name": "Чинний прайс", "currency": "PLN",
        "country_id": str(uuid4()) if scope == "city" else None,
        "city_id": None if scope == "city" else str(uuid4()), "region_name": "Мазовія" if scope == "city" else None,
    }
    original_scope = {
        "country_name": "Польща", "city_name": None if scope == "city" else "Варшава",
    }
    if create:
        request_body = expected
        receipt_data = {**expected, "id": str(uuid4()), "row_version": 1}
    else:
        geography = {key: expected[key] for key in ("country_id", "region_name", "city_id")}
        request_body = {**geography, "expected_row_version": 6}
        receipt_data = {**original, **geography, "row_version": 7}
    receipt = NS(data={**receipt_data, "changed": True}, meta={}, request_id="local")
    transport = AsyncMock(side_effect=[TimeoutError(), receipt])
    api = WorkCatalogBotApi(NS(
        _presentation=AsyncMock(return_value=(session, {
            "language": "uk", "name": "Org", "can_edit_pricing_profiles": True,
        })),
        api=NS(construction=NS(_request=transport)),
    ))
    api.list_items = AsyncMock(return_value={"language": "uk", "original": False, "next_cursor": None, "items": []})
    api.list_books = AsyncMock(return_value={
        "language": "uk", "next_cursor": None, "items": [] if create else [original], "can_edit": True,
    })
    api.get_book = AsyncMock(return_value={
        "language": "uk", "item": original, "geography": original_scope, "can_edit": True,
    })
    api.currency_options = AsyncMock(return_value={"language": "uk", "currencies": [{"code": "EUR", "name": "Euro"}]})

    async def places(*, kind, country_id, **kwargs):
        assert country_id == (UUID(country["id"]) if kind == "cities" else None)
        return {"language": "uk", "items": [country if kind == "countries" else city], "next_page": None}

    api.book_place_options = AsyncMock(side_effect=places)
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    c.sent.side_effect = lambda *, callback, **kwargs: NS(message_id=callback.message.message_id)

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    message_answers = []

    async def enter(text):
        message_id = c.callback.message.message_id + 1
        message = NS(
            from_user=c.callback.from_user, chat=c.callback.message.chat,
            text=text, answer=AsyncMock(return_value=NS(message_id=message_id)),
        )
        await handler.catalog_text_message(message, c.state)
        message_answers.append(message.answer.await_args.args[0])
        c.callback.message.message_id = message_id

    await act("books")
    if create:
        await act("book_create")
        await enter(expected["name"])
        await act("pick0")
    else:
        await act("book0")
        await act("book_scope_edit")
    await act(scope)
    await act("place0")
    if scope == "city":
        await enter("Lisboa")
        assert api.book_place_options.await_args.kwargs["query"] == "Lisboa"
        await act("place0")
    elif scope == "region":
        await enter(expected["region_name"])
    if create:
        await enter("2027-01-01 2027-12-31")
        await act("active")
    assert c.data[handler.VIEW]["phase"] == "book_review"
    review = message_answers[-1] if scope == "region" and not create else c.sent.await_args.kwargs["text"]
    assert "Португалія" in review
    if not create:
        assert "Польща" in review
        api.currency_options.assert_not_awaited()
    transport.assert_not_awaited()
    await act("save")
    assert c.data[handler.VIEW]["phase"] == "pending"
    await act("retry")
    assert c.data[handler.VIEW]["phase"] == "book_done"
    first, second = transport.await_args_list
    assert first == second
    path = "construction/settings/price-books"
    assert first.args == (("POST", path) if create else ("PATCH", path + "/" + original["id"]))
    assert first.kwargs["session"] == session and first.kwargs["idempotency_key"]
    assert first.kwargs["json_body"] == request_body


@pytest.mark.asyncio
@pytest.mark.parametrize("with_cost", [True, False])
async def test_work_prices_are_scoped_to_book_and_show_cost_only_when_authorized(screen, monkeypatch, with_cost):
    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    book_id, item_id, price_id = uuid4(), uuid4(), uuid4()
    book = dict(
        id=str(book_id), name="Лісабон 2027", currency="EUR", active=True,
        country_id=str(uuid4()), region_name=None, city_id=None,
        valid_from="2027-01-01", valid_until="2027-12-31", row_version=1,
    )
    amount = "1234.123456789012345678901"
    price = dict(
        id=str(price_id), price_book_id=str(book_id), organization_work_item_id=str(item_id),
        base_sell_price=amount, currency="EUR", row_version=3,
    )
    place = f"construction/settings/price-books/{book_id}/work-prices"
    cost = {"internal_cost_unit": "8.125", "pricing_model": "COST_PLUS", "markup_percent": "17.25"}

    async def request(method, path, *, session, params=None):
        assert method == "GET"
        if path == place:
            assert params == {"limit": handler.PAGE_SIZE}
            return NS(data=[price], meta={"pagination": {"next_cursor": None}}, request_id="local")
        assert path == place + "/" + str(price_id)
        if params is not None:
            assert params == {"include_cost": "true"}
            if not with_cost:
                raise ConstructionApiClientError(status_code=403, code="forbidden")
        return NS(data=price, meta={"cost": cost} if params else {}, request_id="local")

    transport = AsyncMock(side_effect=request)
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk"}))
    api.list_items = AsyncMock(return_value={"language": "uk", "original": False, "next_cursor": None, "items": []})
    api.list_books = AsyncMock(return_value={"language": "uk", "next_cursor": None, "items": [book]})
    api.get_book = AsyncMock(return_value={"language": "uk", "item": book, "geography": None})
    api.read_work_item_label = AsyncMock(return_value=(NS(unit_code="M2"), "Фарбування", False))
    api.read_item_unit = AsyncMock(return_value="м²")
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("books")
    await act("book0")
    await act("work_prices")
    assert c.data[handler.VIEW]["price_ids"] == [str(price_id)]
    await act("price0")
    assert c.data[handler.VIEW]["phase"] == "work_price"
    text = c.sent.await_args.kwargs["text"]
    assert "Фарбування" in text and "м²" in text and amount + " EUR" in text
    assert ("8.125 EUR" in text) is with_cost
    assert ("17.25 %" in text) is with_cost
    assert str(price_id) not in text and str(item_id) not in text
    assert transport.await_count == (2 if with_cost else 3)
    assert all(call.kwargs["session"] == session for call in transport.await_args_list)
    assert all(call.kwargs["item_id"] == item_id for call in api.read_work_item_label.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "sale", "cost", "clear_cost", "plus_create", "plus_edit", "switch"])
async def test_fixed_price_write_keeps_work_currency_version_and_key(screen, monkeypatch, operation):
    c = screen
    create = operation in ("create", "plus_create")
    cost_plus = operation in ("plus_create", "plus_edit")
    editing_cost = operation in ("cost", "clear_cost")
    cost_authority = editing_cost or cost_plus or operation == "switch"
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    book_id, work_id, price_id = (str(uuid4()) for _ in range(3))
    book = dict(id=book_id, name="Лісабон 2027", currency="EUR")
    row = dict(id=price_id, price_book_id=book_id, organization_work_item_id=work_id,
               base_sell_price="12.00", currency="EUR", row_version=3)
    receipt = NS(data={
        **row, "base_sell_price": "21.25" if cost_plus else "12.00" if editing_cost else "0.00",
        "row_version": 1 if create else 4, "changed": True,
    },
                 meta={}, request_id="local")
    transport = AsyncMock(side_effect=[TimeoutError(), receipt])
    api = WorkCatalogBotApi(NS(
        _presentation=AsyncMock(return_value=(session, {
            "language": "uk", "name": "Org", "can_edit_pricing_profiles": True,
            "can_edit_work_costs": cost_authority,
        })),
        api=NS(construction=NS(_request=transport)),
    ))
    api.list_items = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None, "can_edit": True, "can_edit_cost": cost_authority,
        "items": [{"id": work_id, "name": "Фарбування"}],
    })
    api.list_books = AsyncMock(return_value={"language": "uk", "next_cursor": None, "items": [book]})
    api.get_book = AsyncMock(return_value={"language": "uk", "item": {
        **book, "active": True, "region_name": None, "city_id": None,
        "valid_from": "2027-01-01", "valid_until": "2027-12-31",
    }, "geography": None, "can_edit": True})
    api.get_item = AsyncMock(return_value={
        "language": "uk", "unit": "м²", "name": "Фарбування", "can_edit": True, "can_edit_cost": cost_authority,
    })
    api.list_work_prices = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None, "can_edit": True, "can_edit_cost": cost_authority,
        "items": [] if create else [{"id": price_id, "name": "Фарбування", "price": "12.00", "currency": "EUR"}],
    })
    api.get_work_price = AsyncMock(return_value={
        "language": "uk", "item": row, "name": "Фарбування", "unit": "м²",
        "cost": {
            "pricing_model": "COST_PLUS" if operation == "switch" else "FIXED_SELL_PRICE",
            "internal_cost_unit": "8.25", "markup_percent": "10" if operation == "switch" else None,
        } if cost_authority else None, "original": False, "can_edit": True, "can_edit_cost": cost_authority,
    })
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    c.sent.side_effect = lambda *, callback, **kwargs: NS(message_id=callback.message.message_id)

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("books")
    await act("book0")
    await act("work_prices")
    if create:
        await act("add_cost_plus" if cost_plus else "add_fixed_price")
        await act("price_work0")
        assert api.get_item.await_args.kwargs["item_id"] == UUID(work_id)
    else:
        await act("price0")
        action = {
            "cost": "edit_fixed_cost", "clear_cost": "edit_fixed_cost", "plus_edit": "edit_cost_plus",
            "switch": "switch_fixed_price", "sale": "edit_fixed_price",
        }[operation]
        await act(action)
    if cost_plus:
        for index, text in enumerate(("8,50", "150,00"), start=11):
            message = NS(
                from_user=c.callback.from_user, chat=c.callback.message.chat,
                text=text, answer=AsyncMock(return_value=NS(message_id=index)),
            )
            await handler.catalog_text_message(message, c.state)
            c.callback.message.message_id = index
        assert "21.25" in message.answer.await_args.args[0]
    elif operation == "clear_cost":
        await act("clear_fixed_cost")
        assert "8.25 EUR → —" in c.sent.await_args.kwargs["text"]
    else:
        message = NS(
            from_user=c.callback.from_user, chat=c.callback.message.chat,
            text="-1", answer=AsyncMock(return_value=NS(message_id=11)),
        )
        await handler.catalog_text_message(message, c.state)
        assert c.data[handler.VIEW]["phase"] == "price_input"
        message.text = "0,00"
        await handler.catalog_text_message(message, c.state)
        c.callback.message.message_id = 11
        assert "0.00 EUR" in message.answer.await_args.args[0]
    assert c.data[handler.VIEW]["phase"] == "price_review"
    transport.assert_not_awaited()
    await act("save")
    assert c.data[handler.VIEW]["phase"] == "pending"
    await act("retry")
    assert c.data[handler.VIEW]["phase"] == "price_done"
    first, second = transport.await_args_list
    assert first == second
    path = f"construction/settings/price-books/{book_id}/work-prices"
    assert first.args == (("POST", path) if create else ("PATCH", path + "/" + price_id))
    assert first.kwargs["session"] == session and first.kwargs["idempotency_key"]
    identity = {"organization_work_item_id": work_id} if create else {"expected_row_version": 3}
    if cost_plus:
        amount = {"pricing_model": "COST_PLUS", "internal_cost_unit": "8.50", "markup_percent": "150.00"}
    elif editing_cost:
        amount = {"internal_cost_unit": None if operation == "clear_cost" else "0.00"}
    else:
        amount = {"base_sell_price": "0.00"}
        if operation == "switch":
            amount["pricing_model"] = "FIXED_SELL_PRICE"
    assert first.kwargs["json_body"] == {**amount, "expected_currency": "EUR", **identity}


@pytest.mark.asyncio
async def test_master_catalog_opens_the_exact_version_from_its_current_page(screen, monkeypatch):
    c = screen
    work, version = uuid4(), uuid4()
    item = {
        "work_type_id": str(work), "version_id": str(version), "name": "Painting",
        "settings": {"enabled": False, "label_override": "<Фарбування>"},
    }
    api = NS(
        list_items=AsyncMock(return_value={
            "language": "uk", "original": False, "next_cursor": None, "items": [],
        }),
        list_master_types=AsyncMock(side_effect=[
            {"language": "uk", "items": [item], "next_cursor": "catalog-next"},
            {"language": "uk", "items": [item], "next_cursor": None},
            {"language": "uk", "items": [item], "next_cursor": None},
        ]),
        get_master_type=AsyncMock(return_value={
            "language": "uk", "version": {"name": "Painting", "version": 3, "survey_phase_code": "PAINT_FINISH"},
            "localized_name": "Фарбування стін",
            "localized_parameters": {"P0": "Площа"},
            "parameters": [{"parameter_code": f"P{i}", "label": f"Parameter {i}"} for i in range(7)],
        }),
    )
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "worktypes")

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("master_open")
    markup = c.sent.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in markup.inline_keyboard[-4:]] == [
        "Наступна сторінка →", "← До видів робіт", "← До налаштувань", "🏗 До організації",
    ]
    assert markup.inline_keyboard[-2][0].callback_data == "C2:open"
    assert markup.inline_keyboard[-1][0].callback_data == "CS_HOME"
    await act("master_next")
    assert api.list_master_types.await_args.kwargs["cursor"] == "catalog-next"
    markup = c.sent.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[-4][0].text == "↤ На першу сторінку"
    await act("master_pick0")
    assert api.get_master_type.await_args.kwargs["work_type_id"] == work
    assert api.get_master_type.await_args.kwargs["version_id"] == version
    text = c.sent.await_args.kwargs["text"]
    assert "&lt;Фарбування&gt;" in text and "Версія 3" in text and "Parameter 6" not in text
    assert "Фарбування стін" in text and "Площа" in text and "Parameter 0" not in text
    await act("master_params_next")
    assert "Parameter 6" in c.sent.await_args.kwargs["text"]
    assert api.get_master_type.await_args.kwargs["version_id"] == version
    markup = c.sent.await_args.kwargs["reply_markup"]
    assert all(":master_settings:" not in (button.callback_data or "")
               for row in markup.inline_keyboard for button in row)
    await act("master_return")
    await act("master_back")
    assert c.data[handler.VIEW]["phase"] == "types_home"


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_parameter", [False, True])
async def test_master_version_checks_parameter_provenance(foreign_parameter):
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    work, version = uuid4(), uuid4()
    detail = {
        "work_type_id": str(work), "version_id": str(version), "code": "PAINT",
        "active": True, "version": 3, "published_at": "2026-01-01T00:00:00Z",
        "category_code": "FINISHING", "survey_phase_code": "PAINT_FINISH", "name": "Painting",
        "source_language": "en", "applicable_area_types": [], "applicable_element_types": [],
        "appearance_rule": None, "structural_risk": "NONE", "requires_engineer_rule": None,
        "requires_design_rule": None, "photo_policy": "NONE",
    }
    parameter = {
        "id": str(uuid4()), "work_type_version_id": str(uuid4() if foreign_parameter else version),
        "parameter_code": "LAYERS", "label": "Layers", "value_type": "NUMBER", "unit_code": None,
        "source": "MEASURED", "required_rule": True, "show_if": None, "validation_schema": {}, "sort_order": 0,
    }
    request = AsyncMock(return_value=NS(
        data={"version": detail, "parameters": [parameter]}, meta={}, request_id="master-detail",
    ))
    entry = NS(_presentation=AsyncMock(return_value=(session, {"language": "uk"})),
               api=NS(construction=NS(_request=request)))
    pending = WorkCatalogBotApi(entry).get_master_type(
        work_type_id=work, version_id=version, telegram_user_id=123,
        tenant_id=session.tenant_id, expected_user_id=session.user_id,
    )
    if foreign_parameter:
        with pytest.raises(ConstructionApiClientError) as error:
            await pending
        assert error.value.status_code == 502
    else:
        result = await pending
        assert result["parameters"][0]["label"] == "Layers"
    request.assert_awaited_once_with(
        "GET", f"construction/settings/master-work-types/{work}/versions/{version}", session=session,
        params={"include_translations": "true"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["DRAFT", "PUBLISHED"])
async def test_org_work_type_screen_opens_the_displayed_version(screen, monkeypatch, status):
    c = screen
    work, version = uuid4(), uuid4()
    api = NS(
        list_items=AsyncMock(),
        list_org_types=AsyncMock(return_value={
            "language": "uk", "next_cursor": None, "items": [{
                "work_type": {"id": str(work)},
                "latest_version": {"version_id": str(version), "name": "Own work", "status": status},
            }],
        }),
        get_org_type=AsyncMock(return_value={
            "language": "uk", "work_type": {"active": True}, "parameters": [{"label": "<Площа>"}],
            "version": {"name": "Own work", "version": 2, "status": status, "survey_phase_code": "PAINT_FINISH"},
        }),
    )
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "worktypes")
    api.list_items.assert_not_awaited()

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("orgtype_open")
    await act("orgtype_pick0")
    args = api.get_org_type.await_args.kwargs
    assert (args["work_type_id"], args["version_id"], args["status"]) == (work, version, status)
    text = c.sent.await_args.kwargs["text"]
    assert "&lt;Площа&gt;" in text and "Версія 2" in text
    assert ("Чернетка" if status == "DRAFT" else "Опубліковано") in text
    markup = c.sent.await_args.kwargs["reply_markup"]
    actions = {button.callback_data for row in markup.inline_keyboard for button in row}
    assert all(":orgadd_" not in (action or "") and ":orgparam_" not in (action or "")
               for action in actions)
    assert any(":orgedit_open:" in (action or "") for action in actions) == (status == "DRAFT")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,section", [("DRAFT", "drafts"), ("PUBLISHED", "versions")])
async def test_org_work_type_client_uses_the_exact_status_route(status, section):
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    work, version = uuid4(), uuid4()
    version_data = {
        "id": str(version), "status": status, "version": 1, "row_version": 1,
        "category_code": "FINISHING", "survey_phase_code": "PAINT_FINISH", "name": "Own work",
        "source_language": "en", "applicable_area_types": [], "applicable_element_types": [],
        "appearance_rule": None, "structural_risk": "NONE", "requires_engineer_rule": None,
        "requires_design_rule": None, "photo_policy": "NONE",
    }
    if status == "PUBLISHED":
        version_data["published_at"] = "2026-01-01T00:00:00Z"
    request = AsyncMock(return_value=NS(
        data={
            "work_type": {
                "id": str(work), "code": "OWN", "active": True,
                "source_master_work_type_id": None, "row_version": 1,
            },
            "version": version_data, "parameters": [],
        },
        meta={}, request_id="org-type",
    ))
    entry = NS(_presentation=AsyncMock(return_value=(session, {"language": "uk"})),
               api=NS(construction=NS(_request=request)))
    result = await WorkCatalogBotApi(entry).get_org_type(
        work_type_id=work, version_id=version, status=status, telegram_user_id=123,
        tenant_id=session.tenant_id, expected_user_id=session.user_id,
    )
    assert result["version"]["id"] == str(version) and result["version"]["status"] == status
    request.assert_awaited_once_with(
        "GET", f"construction/settings/organization-work-types/{work}/{section}/{version}", session=session,
    )


@pytest.mark.asyncio
async def test_org_type_copy_reviews_then_retries_the_same_exact_draft(screen, monkeypatch):
    c = screen
    work, version, created, draft = (uuid4() for _ in range(4))
    item = {
        "work_type_id": str(work), "version_id": str(version), "name": "Painting",
        "settings": {"enabled": True, "label_override": None},
    }
    seed = {
        "source_master_work_type_id": str(work),
        "version": {"name": "Painting", "source_language": "en", "survey_phase_code": "PAINT_FINISH"},
        "parameters": [{"parameter_code": "LAYERS", "label": "Layers"}],
    }
    api = NS(
        list_master_types=AsyncMock(return_value={"language": "uk", "items": [item], "next_cursor": None}),
        get_master_type=AsyncMock(return_value={
            "language": "uk", "version": {"name": "Painting", "version": 3, "survey_phase_code": "PAINT_FINISH"},
            "parameters": [],
        }),
        org_type_seed=AsyncMock(return_value={"language": "uk", "source_version": 3, "seed": seed}),
        create_org_type=AsyncMock(side_effect=[
            ConstructionApiClientError(status_code=503, code="service_unavailable"),
            {"language": "uk", "work_type_id": str(created), "version_id": str(draft), "status": "DRAFT"},
        ]),
    )
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "worktypes")

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("master_open")
    await act("master_pick0")
    await act("orgcopy_start")
    assert api.org_type_seed.await_args.kwargs["version_id"] == version
    message = NS(
        from_user=c.callback.from_user, chat=c.callback.message.chat, text="OWN_PAINT",
        answer=AsyncMock(return_value=NS(message_id=10)),
    )
    await handler.catalog_text_message(message, c.state)
    message.text = "<Own painting>"
    await handler.catalog_text_message(message, c.state)
    await act("orgcopy_off")
    api.create_org_type.assert_not_awaited()
    await act("orgcopy_save")
    assert c.data[handler.VIEW]["phase"] == "orgcopy_review"
    await act("orgcopy_save")
    first, second = api.create_org_type.await_args_list
    assert first == second
    assert first.kwargs["payload"] == {
        **seed, "code": "OWN_PAINT", "active": False,
        "version": {**seed["version"], "name": "<Own painting>"},
    }
    assert c.data[handler.VIEW]["orgcopy_created"]["latest_version"]["version_id"] == str(draft)
    assert "&lt;Own painting&gt;" in c.sent.await_args.kwargs["text"]
    await handler.catalog_callback(c.callback, c.state)
    assert api.create_org_type.await_count == 2


@pytest.mark.asyncio
async def test_org_type_seed_projects_only_the_definition_fields():
    api = WorkCatalogBotApi(NS())
    work, version = uuid4(), uuid4()
    api.get_master_type = AsyncMock(return_value={
        "language": "uk",
        "version": {
            "work_type_id": str(work), "version_id": str(version), "code": "PAINT", "active": True,
            "version": 4, "published_at": "2026-01-01T00:00:00Z", "name": "Painting",
            "category_code": "FINISHING", "survey_phase_code": "PAINT_FINISH", "source_language": "en",
            "applicable_area_types": [], "applicable_element_types": [], "appearance_rule": None,
            "structural_risk": "NONE", "requires_engineer_rule": None, "requires_design_rule": None,
            "photo_policy": "NONE",
        },
        "parameters": [{
            "id": str(uuid4()), "work_type_version_id": str(version), "parameter_code": "LAYERS",
            "label": "Layers", "value_type": "NUMBER", "unit_code": None, "source": "MEASURED",
            "required_rule": True, "show_if": None, "validation_schema": {}, "sort_order": 0,
        }],
    })
    result = await api.org_type_seed(work_type_id=work, version_id=version)
    seed = result["seed"]
    assert seed["source_master_work_type_id"] == str(work) and result["source_version"] == 4
    assert "version_id" not in seed["version"] and "published_at" not in seed["version"]
    assert "id" not in seed["parameters"][0] and seed["parameters"][0]["required_rule"] is True


@pytest.mark.asyncio
async def test_org_type_create_uses_keyed_post_with_full_validated_definition():
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    created, version, source, key = (uuid4() for _ in range(4))
    payload = {
        "code": "OWN", "active": False, "source_master_work_type_id": str(source), "parameters": [],
        "version": {
            "name": "Own work", "category_code": "FINISHING", "survey_phase_code": "PAINT_FINISH",
            "source_language": "en", "applicable_area_types": [], "applicable_element_types": [],
            "appearance_rule": None, "structural_risk": "NONE", "requires_engineer_rule": None,
            "requires_design_rule": None, "photo_policy": "NONE",
        },
    }
    request = AsyncMock(return_value=NS(
        data={
            "work_type_id": str(created), "version_id": str(version), "version": 1,
            "version_row_version": 1, "work_type_row_version": 1, "status": "DRAFT",
        }, meta={}, request_id="org-create",
    ))
    entry = NS(_presentation=AsyncMock(return_value=(session, {"language": "uk"})),
               api=NS(construction=NS(_request=request)))
    result = await WorkCatalogBotApi(entry).create_org_type(
        payload=payload, key=key, telegram_user_id=123,
        tenant_id=session.tenant_id, expected_user_id=session.user_id,
    )
    assert result["version_id"] == str(version)
    request.assert_awaited_once_with(
        "POST", "construction/settings/organization-work-types", session=session,
        idempotency_key=str(key), json_body=payload,
    )


@pytest.mark.asyncio
async def test_org_definition_review_reuses_key_and_does_not_rebase(screen, monkeypatch):
    c = screen
    work, version = uuid4(), uuid4()
    item = {
        "work_type": {"id": str(work)},
        "latest_version": {"version_id": str(version), "name": "Own work", "status": "DRAFT"},
    }
    before = {
        "id": str(version), "name": "Own work", "category_code": "FINISHING", "version": 2,
        "status": "DRAFT", "row_version": 7, "survey_phase_code": "PAINT_FINISH",
    }
    api = NS(
        list_org_types=AsyncMock(return_value={"language": "uk", "next_cursor": None, "items": [item]}),
        get_org_type=AsyncMock(return_value={
            "language": "uk", "work_type": {"active": True}, "parameters": [], "version": before,
        }),
        edit_org_definition=AsyncMock(side_effect=[
            ConstructionApiClientError(status_code=503, code="service_unavailable"),
            {"language": "uk", "version": {**before, "name": "Own updated", "row_version": 8}},
        ]),
    )
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "worktypes")

    async def act(action):
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("orgtype_open")
    await act("orgtype_pick0")
    await act("orgedit_open")
    await act("orgedit_name")
    message = NS(
        from_user=c.callback.from_user, chat=c.callback.message.chat, text="Own updated",
        answer=AsyncMock(return_value=NS(message_id=10)),
    )
    await handler.catalog_text_message(message, c.state)
    api.edit_org_definition.assert_not_awaited()
    await act("orgedit_save")
    await act("orgedit_save")
    first, second = api.edit_org_definition.await_args_list
    assert first == second
    assert first.kwargs["current"]["row_version"] == 7 and first.kwargs["fields"] == {"name": "Own updated"}
    assert c.data[handler.VIEW]["orgtype_version"]["row_version"] == 8

    await act("orgedit_name")
    message.text = "Concurrent change"
    await handler.catalog_text_message(message, c.state)
    api.edit_org_definition.side_effect = ConstructionApiClientError(status_code=409, code="ROW_VERSION_CONFLICT")
    await act("orgedit_save")
    assert c.data[handler.VIEW]["phase"] == "orgedit_blocked"
    await act("orgedit_save")
    assert api.edit_org_definition.await_count == 3


@pytest.mark.asyncio
async def test_org_definition_uses_sparse_patch_on_the_exact_reviewed_draft():
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    work, version, key = (uuid4() for _ in range(3))
    before = {
        "id": str(version), "status": "DRAFT", "version": 2, "row_version": 7, "name": "Own work",
        "category_code": "FINISHING", "survey_phase_code": "PAINT_FINISH", "source_language": "en",
        "applicable_area_types": [], "applicable_element_types": [], "appearance_rule": None,
        "structural_risk": "NONE", "requires_engineer_rule": None, "requires_design_rule": None,
        "photo_policy": "NONE",
    }
    request = AsyncMock(return_value=NS(data={
        "work_type_id": str(work), "version": {**before, "name": "Own updated", "row_version": 8},
        "changed": True,
    }, meta={}, request_id="org-edit"))
    entry = NS(_presentation=AsyncMock(return_value=(session, {"language": "uk"})),
               api=NS(construction=NS(_request=request)))
    result = await WorkCatalogBotApi(entry).edit_org_definition(
        work_type_id=work, current=before, fields={"name": "Own updated"}, key=key,
        telegram_user_id=123, tenant_id=session.tenant_id, expected_user_id=session.user_id,
    )
    assert result["version"]["row_version"] == 8
    request.assert_awaited_once_with(
        "PATCH", f"construction/settings/organization-work-types/{work}/drafts/{version}",
        session=session, idempotency_key=str(key), json_body={"expected_row_version": 7, "name": "Own updated"},
    )


@pytest.mark.asyncio
async def test_commercial_mapping_creation_is_version_bound_and_retries_same_post(screen, monkeypatch):
    from services.construction.construction_work_type_commercial_mapping_bot_api import (
        CommercialMappingBotApi, PATH,
    )

    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    work_type_id, version_id, target_id, mapping_id = (str(uuid4()) for _ in range(4))
    body = {
        "work_type_source": "MASTER", "work_type_version_id": version_id,
        "organization_work_item_id": target_id, "active": True, "valid_from": None, "valid_until": None,
    }
    transport = AsyncMock(side_effect=[
        NS(data=[], meta={"pagination": {"next_after_id": None}}, request_id="local"),
        ConstructionApiClientError(status_code=504, code="timeout"),
        NS(data={**body, "id": mapping_id, "row_version": 1}, meta={}, request_id="local"),
    ])
    api = CommercialMappingBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk", "can_edit": True}))
    api.list_items = AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None,
        "items": [{"id": target_id, "name": "Фарбування"}],
    })
    api.select_target = AsyncMock(return_value={"language": "uk", "name": "Фарбування"})
    api.get_master_type = AsyncMock(return_value={
        "language": "uk", "can_edit": True,
        "version": {"name": "Wall painting", "version": 2, "survey_phase_code": "PAINT_FINISH"},
        "parameters": [],
    })
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "CommercialMappingBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    view = c.data[handler.VIEW]
    await handler.master_card(c.callback, c.state, handler.snapshot(c.data), view, api, {
        "work_type_id": work_type_id, "version_id": version_id,
        "settings": {"enabled": True, "label_override": None},
    })

    async def act(action):
        c.callback.message.message_id = c.data["last_menu_message_id"]
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("map_open")
    assert transport.await_args.kwargs["params"]["work_type_version_id"] == version_id
    await act("map_create")
    await act("map_target0")
    await act("map_active")
    assert c.data[handler.VIEW]["phase"] == "mapping_review"
    assert transport.await_count == 1
    await act("map_save")
    await act("map_retry")
    read, first, replay = transport.await_args_list
    assert read.args == ("GET", PATH) and first.args == ("POST", PATH)
    assert first == replay and first.kwargs["json_body"] == body
    assert first.kwargs["idempotency_key"]
    assert c.data[handler.MAPPING_PENDING] == {}
    assert c.data[handler.VIEW]["phase"] == "mapping_saved"

# CON_039H_TELEGRAM_BASE_MAPPINGS_V1


@pytest.mark.asyncio
async def test_commercial_mapping_date_edit_normalizes_utc_and_retries_same_patch(screen, monkeypatch):
    from services.construction.construction_work_type_commercial_mapping_bot_api import (
        CommercialMappingBotApi, PATH, prepare_mapping_patch,
    )

    c = screen
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    version_id, target_id, mapping_id = (str(uuid4()) for _ in range(3))
    original = {
        "id": mapping_id, "row_version": 4, "work_type_source": "MASTER",
        "work_type_version_id": version_id, "organization_work_item_id": target_id,
        "active": True, "valid_from": "2026-12-01T08:00:00Z", "valid_until": None,
    }
    for invalid in ("2026-12-15T09:00:00", "2026-11-30T09:00:00+01:00"):
        with pytest.raises(ValueError):
            prepare_mapping_patch(original, {"valid_until": invalid})

    target_patch, desired, changed = prepare_mapping_patch(original, {
        "organization_work_item_id": str(uuid4()), "active": False, "valid_from": None,
    })
    assert target_patch["expected_row_version"] == 4 and changed
    assert desired["organization_work_item_id"] == target_patch["organization_work_item_id"]
    assert desired["active"] is False and desired["valid_from"] is None
    assert prepare_mapping_patch(original, {"active": True})[2] is False

    expected_patch = {"expected_row_version": 4, "valid_until": "2026-12-15T08:00:00Z"}
    transport = AsyncMock(side_effect=[
        NS(data=original, meta={}, request_id="local"),
        ConstructionApiClientError(status_code=504, code="timeout"),
        NS(data=original | {
            "row_version": 5, "valid_until": expected_patch["valid_until"], "changed": True,
        }, meta={}, request_id="local"),
    ])
    api = CommercialMappingBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk", "can_edit": True}))
    api.target_name = AsyncMock(return_value="Фарбування")
    catalog_api = NS(list_items=AsyncMock(return_value={
        "language": "uk", "original": False, "next_cursor": None, "items": [], "can_edit": True,
    }))
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: catalog_api)
    monkeypatch.setattr(handler, "CommercialMappingBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "workcatalog")
    c.data[handler.VIEW].update(
        phase="mapping_list", mapping_ids=[mapping_id],
        mapping_source={"source": "MASTER", "version_id": version_id, "version": 2, "label": "Painting"},
    )

    async def act(action):
        c.callback.message.message_id = c.data["last_menu_message_id"]
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    await act("map_read0")
    await act("map_valid_until")
    message = NS(
        from_user=c.callback.from_user, chat=c.callback.message.chat,
        text="2026-12-15T09:00:00+01:00", answer=AsyncMock(return_value=NS(message_id=11)),
    )
    await handler.catalog_text_message(message, c.state)
    assert c.data[handler.VIEW]["phase"] == "mapping_review"
    assert c.data[handler.VIEW]["mapping_body"] == expected_patch
    assert transport.await_count == 1

    await act("map_save")
    await act("map_retry")
    read, first, replay = transport.await_args_list
    assert read.args == ("GET", f"{PATH}/{mapping_id}")
    assert first == replay and first.args == ("PATCH", f"{PATH}/{mapping_id}")
    assert first.kwargs["json_body"] == expected_patch and first.kwargs["idempotency_key"]
    assert c.data[handler.MAPPING_PENDING] == {}
    assert c.data[handler.VIEW]["phase"] == "mapping_saved"

# CON_039H_TELEGRAM_BASE_MAPPING_EDITS_V1


@pytest.mark.asyncio
async def test_master_preferences_review_and_organization_patch(screen, monkeypatch):
    c = screen
    work, version = uuid4(), uuid4()
    default = dict(enabled=True, display_order=None, preferred=None, label_override=None, row_version=None)
    item = dict(work_type_id=str(work), version_id=str(version), name="Painting", settings=default)
    session = PlatformApiClientSession(
        UUID(c.result["actor_user_id"]), UUID(c.result["item"]["tenant_id"]), SecretStr("test"),
    )
    updated = default | {"display_order": -3, "row_version": 1}
    transport = AsyncMock(side_effect=[
        NS(data={"work_type_id": str(work), "settings": updated, "changed": True}, meta={}),
        ConstructionApiClientError(status_code=409, code="ROW_VERSION_CONFLICT"),
    ])
    api = WorkCatalogBotApi(NS(api=NS(construction=NS(_request=transport))))
    api.context = AsyncMock(return_value=(session, {"language": "uk", "can_edit": True}))
    api.list_master_types = AsyncMock(return_value={"language": "uk", "items": [item], "next_cursor": None})
    api.get_master_type = AsyncMock(return_value={
        "language": "uk", "can_edit": True, "parameters": [],
        "version": {"name": "Painting", "version": 3, "survey_phase_code": "PAINT_FINISH"},
    })
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: api)
    monkeypatch.setattr(handler, "construction_bot_api_entry", shell.construction_bot_api_entry)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", c.sent)
    await shell.settings_callback(c.callback, c.state)
    await click(c, "worktypes")

    async def act(action):
        c.callback.message.message_id = c.data["last_menu_message_id"]
        c.callback.data = handler.cb(c.data[handler.VIEW], action)
        await handler.catalog_callback(c.callback, c.state)

    for action in ("master_open", "master_pick0", "master_settings", "master_setting_order"):
        await act(action)
    message = NS(from_user=c.callback.from_user, chat=c.callback.message.chat, text="-3",
                 answer=AsyncMock(return_value=NS(message_id=11)))
    await handler.catalog_text_message(message, c.state)
    assert c.data[handler.VIEW]["phase"] == "master_setting_review"
    transport.assert_not_awaited()
    await act("master_setting_save")
    assert transport.await_args.args == ("PATCH", f"construction/settings/master-work-types/{work}/settings")
    assert transport.await_args.kwargs["json_body"] == {"expected_row_version": None, "display_order": -3}
    assert c.data[handler.VIEW]["master_selected"]["settings"] == updated

    await act("master_setting_preferred")
    await act("master_setting_yes")
    assert transport.await_count == 1
    await act("master_setting_save")
    assert transport.await_args.kwargs["json_body"] == {"expected_row_version": 1, "preferred": True}
    assert c.data[handler.VIEW]["phase"] == "master_settings_error"
    assert "Відкрийте тип роботи зі списку знову" in c.sent.await_args.kwargs["text"]

# CON_039F_TELEGRAM_MASTER_PREFERENCES_V1
