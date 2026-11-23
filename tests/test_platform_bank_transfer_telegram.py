"""Telegram bank-transfer plan selection, explicit confirmation and retry."""
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from handlers import platform_bank_transfer_form as bank
from handlers import platform_manual_access_form as form
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_subscription_bot_api import CatalogPlan
from test_platform_entitlement_lifecycle_telegram import FormState


def plan(name):
    return CatalogPlan(
        id=uuid4(), module_code="CONSTRUCTION", name=name,
        price="99.900", currency="EUR", billing_period="month",
        quota_mode="LIMITED", quota_limit=25,
    )


@pytest.mark.asyncio
async def test_bank_transfer_paginates_and_retries_the_confirmed_payment(monkeypatch):
    actor = NS(id=123, is_bot=False, language_code="en")
    chat = NS(type="private", id=actor.id)
    message = NS(message_id=20, chat=chat)
    bot = NS(id=uuid4())
    tenant, user, target = (str(uuid4()) for _ in range(3))
    selected = {
        "phase": "selected", "selected_tenant_id": target, "nonce": uuid4().hex, "menu_id": 20,
        "telegram_user_id": actor.id, "user_id": user, "session_tenant_id": tenant, "language": "en",
    }
    state = FormState(selected)
    edit = AsyncMock(return_value=message)
    monkeypatch.setattr(form, "edit_or_replace_menu_message", edit)

    entry_marker = object()

    @asynccontextmanager
    async def entry(**kwargs):
        yield entry_marker

    first, selected_plan = plan("First"), plan("Monthly")
    plans = AsyncMock(side_effect=[([first], "next-plan"), ([selected_plan], None)])
    confirm = AsyncMock(side_effect=[
        ConstructionApiClientError(status_code=504, code="timeout"),
        {"data": {"payment": {"id": str(uuid4())}, "entitlement": {"id": str(uuid4())}}},
    ])
    monkeypatch.setattr(form, "construction_bot_api_entry", entry)
    monkeypatch.setattr(bank, "construction_bot_api_entry", entry)
    monkeypatch.setattr(bank, "read_bank_transfer_plans", plans)
    monkeypatch.setattr(form, "read_organizations", AsyncMock(return_value=(
        [{"id": target, "name": "SGHR"}], None,
    )))
    monkeypatch.setattr(form, "confirm_bank_transfer", confirm)

    async def press(data):
        await form.dispatch(
            NS(data=data, answer=AsyncMock(), from_user=actor, message=message),
            state, bot=bot, event_update=None,
        )

    async def choose(action):
        draft = state.data[form.DRAFT]
        await press(form.button(action, draft, action).callback_data)

    await press(form.bank_transfer_button("en", selected).callback_data)
    initial = state.data[form.DRAFT]
    await choose("bank_next")
    assert plans.await_args.kwargs["cursor"] == "next-plan"
    await press(form.button("Stale", initial, "0").callback_data)
    assert state.data[form.DRAFT]["phase"] == "bank_plans"
    await choose("0")

    for text in ("99,90", "eur", "2026-11-18 10:00", "2026-12-01 10:00",
                 "2027-01-01 10:00", "Transfer 517"):
        typed = NS(from_user=actor, chat=chat, text=text, answer=AsyncMock(return_value=message))
        await form.receive(typed, state, bot=bot)
    assert state.data[form.DRAFT]["phase"] == "bank_policy"
    await choose("0")

    reviewed = state.data[form.DRAFT]
    assert reviewed["phase"] == "review"
    assert reviewed["payload"]["plan_id"] == str(selected_plan.id)
    assert reviewed["payload"]["amount"] == "99.90"
    assert reviewed["payload"]["payment_reference"] == "Transfer 517"
    assert "Monthly" in edit.await_args.kwargs["text"]
    confirm.assert_not_awaited()

    confirmation = form.button("Confirm", reviewed, "confirm").callback_data
    await press(confirmation)
    await press(confirmation)
    assert confirm.await_count == 1
    assert state.data[form.DRAFT]["phase"] == "retry"
    await choose("retry")
    assert confirm.await_args_list[0] == confirm.await_args_list[1]
    assert confirm.await_args.kwargs["plan_id"] == selected_plan.id
    assert state.data[form.PENDING] == {}
    assert state.data[form.DRAFT]["phase"] == "issued"
    assert "Payment recorded and access activated." in edit.await_args.kwargs["text"]
