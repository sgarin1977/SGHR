"""Telegram project price book selection from every supported project card."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from handlers.construction import construction_client_catalog as clients
from handlers.construction import construction_project_areas as areas
from handlers.construction import construction_project_catalog as projects
from handlers.construction import construction_project_edit as editor
from handlers.construction import construction_project_price_book as handler
from test_construction_bot_project_edit import project_item, screen


async def act(c, action):
    c.callback.data = "PPB:" + action
    c.callback.message.message_id = c.data["last_menu_message_id"]
    async def run(event, data):
        await handler.price_book_callback(event, data["state"])
    async def client_middleware(event, data):
        await clients.client_catalog_navigation_middleware(run, event, data)
    await projects.catalog_navigation_middleware(client_middleware, c.callback, {"state": c.state})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["recommended", "manual", "read_only"])
async def test_project_price_book_selection_requires_review(screen, monkeypatch, mode):
    c = screen
    book_id = uuid4()
    book = {"id": str(book_id), "currency": "EUR", "name": "<Lisbon>"}
    recommended = dict(book, geographic_match="CITY", valid_from="2026-01-01", valid_until="2026-12-31")
    api = NS(
        read=AsyncMock(return_value={
            "project_name": "Lisbon project", "language": "uk", "currency": "EUR",
            "row_version": 7, "selected_book_id": None, "can_select": mode != "read_only",
            "recommendations": {"items": [recommended] if mode != "manual" else []},
        }),
        select=AsyncMock(),
    )
    catalog = NS(list_books=AsyncMock(return_value={"items": [book], "next_cursor": None}))
    async def send_result(**kwargs):
        return await c.message.answer(**kwargs)
    send = AsyncMock(side_effect=send_result)
    monkeypatch.setattr(areas, "edit_or_replace_menu_message", send)
    monkeypatch.setattr(handler, "ProjectPriceBookBotApi", lambda service: api)
    monkeypatch.setattr(handler, "WorkCatalogBotApi", lambda service: catalog)
    monkeypatch.setattr(handler, "construction_bot_api_entry", editor.construction_bot_api_entry)
    token = c.callback.data.split(":")[-1]
    await act(c, f"open:{token}")
    view = c.data[handler.VIEW]
    assert view["project_id"] == c.item["id"] and view["phase"] == "list"
    assert view["menu_id"] == c.data[c.source_key]["menu_id"]

    if mode == "manual":
        await act(c, "manual:" + view["nonce"])
        view = c.data[handler.VIEW]
        assert view["phase"] == "manual"
        assert catalog.list_books.await_args.kwargs["active_only"] is True
    await act(c, "pick0:" + view["nonce"])
    api.select.assert_not_awaited()
    view = c.data[handler.VIEW]
    if mode == "read_only":
        assert view["phase"] == "list"
        assert "pick0" not in str(send.await_args.kwargs["reply_markup"])
        return

    assert view["phase"] == "review"
    assert "&lt;Lisbon&gt;" in send.await_args.kwargs["text"]
    old = "save:" + view["nonce"]
    await act(c, old)
    assert c.data[handler.VIEW]["phase"] == "done"
    api.select.assert_awaited_once_with(
        price_book_id=book_id, expected_row_version=7,
        project_id=UUID(c.item["id"]), tenant_id=UUID(c.item["tenant_id"]),
        expected_user_id=c.actor, telegram_user_id=123,
        expected_client_id=UUID(c.item["client_id"]) if c.origin == "client" else None,
    )
    await act(c, old)
    assert api.select.await_count == 1
