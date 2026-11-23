"""The subscription screen follows the current Platform access state."""
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from handlers.construction import construction_subscription as handler


def overview(state):
    usage = NS(
        state=state, reason="FREE_QUOTA_EXHAUSTED" if state == "BLOCKED" else "ALLOWED",
        valid_until=None, quota_mode="LIMITED", used=3, limit=10, remaining=7,
    )
    return NS(
        module=NS(module_enabled=True), effective_usage=usage,
        initial_free_usage=NS(used=10, limit=10, remaining=0),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,latest", [
    ("ACTIVE", "ACTIVE"), ("ACTIVE", "BLOCKED"), ("FREE", "FREE"),
])
async def test_manage_is_for_active_access_and_reloads_current_subscription(monkeypatch, initial, latest):
    telegram_user_id = 123
    callback_user = NS(id=telegram_user_id, is_bot=False, language_code="en")
    message = NS(message_id=10, chat=NS(type="private", id=telegram_user_id))
    bot = NS(id=uuid4())
    data = {
        handler.CONTEXT: {"tenant_id": str(uuid4()), "telegram_user_id": telegram_user_id},
        "last_menu_message_id": message.message_id,
    }

    async def get_data():
        return dict(data)

    async def update_data(**kwargs):
        data.update(kwargs)

    state = NS(get_data=get_data, update_data=update_data, get_state=AsyncMock(return_value=None))

    @asynccontextmanager
    async def entry(**kwargs):
        yield None

    read = AsyncMock(side_effect=[
        (overview(initial), "Standard" if initial == "ACTIVE" else None, "en"),
        (overview(latest), "Standard" if latest == "ACTIVE" else None, "en"),
    ])
    catalog = AsyncMock(return_value=([], None, "en"))
    edit = AsyncMock(return_value=message)
    monkeypatch.setattr(handler, "construction_bot_api_entry", entry)
    monkeypatch.setattr(handler, "read_access", read)
    monkeypatch.setattr(handler, "read_plans", catalog)
    monkeypatch.setattr(handler, "edit_or_replace_menu_message", edit)

    async def press(callback_data):
        await handler.open_access(
            NS(data=callback_data, message=message, from_user=callback_user, answer=AsyncMock()),
            state, bot=bot,
        )

    def first_button():
        return edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0]

    await press("SUB:open")
    first = first_button()
    if initial == "ACTIVE":
        assert first.text == "Manage subscription"
        await press(first.callback_data)
        assert read.await_count == 2
        assert read.await_args_list[0] == read.await_args_list[1]
        assert first_button().text == "View plans"
        text = edit.await_args.kwargs["text"]
        if latest == "ACTIVE":
            assert "Full access" in text and "Standard" in text
            assert "contact the platform administrator" in text
        else:
            assert "The free limit is exhausted." in text
            assert "contact the platform administrator" not in text
        await press(first.callback_data)
        assert read.await_count == 2
    else:
        assert first.text == "View plans"
        assert read.await_count == 1

    await press(first_button().callback_data)
    catalog.assert_awaited_once()
    assert "There are no active plans yet." in edit.await_args.kwargs["text"]
