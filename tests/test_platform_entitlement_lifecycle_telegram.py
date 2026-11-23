"""Telegram confirmation and retry for changes to existing Platform access."""
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from handlers import platform_manual_access_form as form
from services.construction.construction_api_client import ConstructionApiClientError


class FormState:
    def __init__(self, selected):
        self.data = {form.SELECTOR: selected, "last_menu_message_id": 20}
        self.phase = None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **changes):
        self.data.update(changes)

    async def get_state(self):
        return self.phase

    async def set_state(self, phase):
        self.phase = phase.state if phase else None


def selection(status="ACTIVE"):
    target, user, tenant, module, right = (str(uuid4()) for _ in range(5))
    return {
        "phase": "entitlement_card", "selected_tenant_id": target, "selected_name": "SGHR",
        "user_id": user, "session_tenant_id": tenant, "telegram_user_id": 123,
        "nonce": uuid4().hex, "menu_id": 20, "language": "en",
        "entitlement": {
            "id": right, "tenant_id": target, "module_id": module, "module_code": "CONSTRUCTION",
            "plan_id": None, "status": status, "source_type": "PARTNER",
            "valid_from": "2026-12-01T10:00:00Z", "valid_until": "2027-01-01T10:00:00Z",
            "quota_override": 25, "post_expiry_policy": "REQUIRE_SUBSCRIPTION",
            "row_version": 2**53 + 1, "created_at": "2026-11-20T10:00:00Z",
            "updated_at": "2026-11-20T10:00:00Z",
        },
    }


@pytest.mark.asyncio
async def test_timeout_reopens_same_request_and_stale_confirmation_does_not_write(monkeypatch):
    selected = selection()
    state = FormState(selected)
    actor = NS(id=123, is_bot=False, language_code="en")
    chat = NS(type="private", id=actor.id)
    message = NS(message_id=20, chat=chat)
    bot = NS(id=uuid4())
    edit = AsyncMock(return_value=message)
    monkeypatch.setattr(form, "edit_or_replace_menu_message", edit)

    object_marker = object()

    @asynccontextmanager
    async def entry(**kwargs):
        yield object_marker

    before = selected["entitlement"]
    result = {
        "data": {**before, "row_version": before["row_version"] + 1, "status": "SUSPENDED"},
        "meta": {"changed": True, "audit_event_id": str(uuid4())},
    }
    api = AsyncMock(side_effect=[ConstructionApiClientError(status_code=504, code="timeout"), result])
    monkeypatch.setattr(form, "construction_bot_api_entry", entry)
    monkeypatch.setattr(form, "apply_entitlement_action", api)

    async def press(data):
        event = NS(data=data, answer=AsyncMock(), from_user=actor, message=message)
        await form.dispatch(event, state, bot=bot, event_update=None)

    await press(form.lifecycle_buttons(selected, state.data)[0][0].callback_data)
    typed = NS(from_user=actor, chat=chat, text="Approved", answer=AsyncMock(return_value=message))
    await form.receive(typed, state, bot=bot)
    draft = state.data[form.DRAFT]
    assert draft["phase"] == "review"
    assert draft["payload"]["expected_row_version"] == before["row_version"]
    api.assert_not_awaited()

    confirm = form.button("Confirm", draft, "confirm").callback_data
    await press(confirm)
    await press(confirm)
    assert api.await_count == 1
    assert state.data[form.DRAFT]["phase"] == "retry"

    current = {**selected, "nonce": uuid4().hex, "entitlement": result["data"]}
    await state.update_data(**{form.SELECTOR: current, form.DRAFT: None})
    buttons = form.lifecycle_buttons(current, state.data)
    assert len(buttons) == 1 and buttons[0][0].callback_data.endswith(":life_pending")
    await press(buttons[0][0].callback_data)
    retry = state.data[form.DRAFT]
    assert retry["entitlement"] == before
    await press(form.button("Retry", retry, "retry").callback_data)
    assert api.await_count == 2
    assert api.await_args_list[0] == api.await_args_list[1]
    assert state.data[form.PENDING] == {}
    assert state.data[form.DRAFT]["phase"] == "issued"
    assert "Change saved." in edit.await_args.kwargs["text"]


@pytest.mark.parametrize("input_date", ["2027-02-01 10:00", "2026-12-25 10:00", None])
def test_change_period_reviews_exact_end_and_requires_reason(input_date):
    selected = selection("SUSPENDED")
    assert form.lifecycle_actions("SUSPENDED") == ("resume", "revoke", "period")
    assert form.lifecycle_actions("CANCELLED") == ()
    view = form.start_lifecycle(selected, "period", {})
    with pytest.raises(ValueError):
        form.parse_text(view, "2026-12-01 10:00")
    proposed = form.choose(view, "no_end") if input_date is None else form.parse_text(view, input_date)
    with pytest.raises(ValueError):
        form.parse_text(proposed, " ")
    reviewed = form.parse_text(proposed, "Approved")
    assert reviewed["phase"] == "review"
    assert reviewed["payload"]["reason"] == "Approved"
    end = reviewed["payload"]["valid_until"]
    if input_date is None:
        assert end is None
    else:
        assert datetime.fromisoformat(end) == datetime.fromisoformat(input_date + "+00:00")
    text, _ = form.render({**reviewed, "nonce": uuid4().hex})
    assert "2027-01-01 10:00 UTC" in text and "New end date" in text



@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accepted", "navigated", "send_failed"])
async def test_date_input_puts_next_step_at_chat_end(outcome):
    selected = {**selection(), "phase": "selected"}
    state = FormState(selected)
    actor = NS(id=123, is_bot=False, language_code="en")
    chat = NS(id=123, type="private")
    bot = NS(id=uuid4(), delete_message=AsyncMock())
    draft = {
        "phase": "valid_from", "fields": {}, "name": "SGHR", "language": "en",
        "target_tenant_id": selected["selected_tenant_id"],
        "user_id": selected["user_id"], "session_tenant_id": selected["session_tenant_id"],
        "telegram_user_id": actor.id, "selector_nonce": selected["nonce"], "menu_id": 20,
    }
    state.data[form.DRAFT] = draft
    state.phase = form.ManualAccessForm.entering_text.state

    async def send(*args, **kwargs):
        if outcome == "navigated":
            state.data.update(last_menu_message_id=22, **{form.DRAFT: None})
        elif outcome == "send_failed":
            raise RuntimeError("Telegram send failed")
        return NS(message_id=24)

    answer = AsyncMock(side_effect=send)
    message = NS(
        message_id=23, bot=bot, chat=chat, from_user=actor,
        text="2026-12-01 10:00", answer=answer,
    )
    if outcome == "send_failed":
        with pytest.raises(RuntimeError, match="Telegram send failed"):
            await form.receive(message, state, bot=bot)
        assert state.data[form.DRAFT] == draft
        assert state.data["last_menu_message_id"] == 20
        bot.delete_message.assert_not_awaited()
        return

    await form.receive(message, state, bot=bot)
    answer.assert_awaited_once()
    if outcome == "navigated":
        assert state.data["last_menu_message_id"] == 22
        assert state.data[form.DRAFT] is None
        bot.delete_message.assert_awaited_once_with(chat_id=123, message_id=24)
    else:
        assert state.data["last_menu_message_id"] == state.data[form.DRAFT]["menu_id"] == 24
        assert state.data[form.DRAFT]["phase"] == "valid_until"
        bot.delete_message.assert_awaited_once_with(chat_id=123, message_id=20)
