"""Telegram application and chat screens reuse the shared marketplace menu."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from handlers import marketplace_job_application_ui as ui
from handlers import marketplace_jobs as jobs
from handlers import marketplace_rental as rental
from test_marketplace_rental_telegram import action, message, picker, tap


VACANCY_ID = UUID(int=101)
APPLICATION_ID = UUID(int=105)


def application(*, role="applicant", status="pending", row_version=1):
    return SimpleNamespace(
        id=APPLICATION_ID, vacancy_id=VACANCY_ID, vacancy_title="Сантехнік",
        status=status, row_version=row_version, viewer_role=role,
        created_at=datetime(2026, 11, 27, 13, 14, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_vacancy_application_requires_confirmation_and_opens_private_chat(picker, monkeypatch):
    vacancy = SimpleNamespace(
        title="Сантехнік", description="Робота в Лісабоні",
        model_dump=lambda **_: {
            "id": str(VACANCY_ID), "title": "Сантехнік", "description": "Робота в Лісабоні",
        },
    )
    item = application()
    sent = SimpleNamespace(body="Добрий день", sender_role="applicant")
    page = SimpleNamespace(data=(), meta=SimpleNamespace(next_before_id=None))
    with_message = SimpleNamespace(data=(sent,), meta=page.meta)
    calls = {
        "search_job_vacancies": SimpleNamespace(data=(vacancy,), meta=SimpleNamespace(next_cursor=None)),
        "submit_job_application": item,
        "job_application": item,
        "send_job_application_message": sent,
    }

    async def fake_api(*, method, **kwargs):
        if method == "job_application_messages":
            return fake_api.message_page
        return calls[method]

    fake_api.message_page = page
    api = AsyncMock(side_effect=fake_api)
    monkeypatch.setattr(jobs, "job_api", api)
    monkeypatch.setattr(ui, "job_api", api)

    await tap(picker, jobs.ENTRY)
    for command in ("job-find", "job-office", "pick-0", "pick-0"):
        await tap(picker, action(picker, command))
    card_id, = picker.state.data[rental.FORM]["result_card_message_ids"]
    await tap(picker, action(picker, "job-open-0"), message_id=card_id)
    await tap(picker, action(picker, "job-apply"))
    assert picker.state.data[rental.FORM]["step"] == ui.APPLY_TEXT
    assert api.await_count == 1
    intro = "Маю два роки досвіду."
    typed = message(content=intro).model_copy(update={"message_id": 32})
    await rental.rental_location_query(typed, picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == ui.APPLY_REVIEW
    assert intro in picker.bot.send_message.await_args.args[1]
    picker.bot.delete_message.assert_any_await(chat_id=42, message_id=32)
    assert api.await_count == 1

    confirm = action(picker, "job-apply-confirm")
    first_message = SimpleNamespace(body=intro, sender_role="applicant")
    fake_api.message_page = SimpleNamespace(data=(first_message,), meta=page.meta)
    await tap(picker, confirm)
    await tap(picker, confirm)
    assert picker.state.data[rental.FORM]["step"] == ui.CHAT
    assert picker.state.data[rental.FORM]["app_chat_ready"] is True
    assert intro in picker.bot.send_message.await_args_list[-2].args[1]
    assert ui.t("jobs_app_sent_notice", "uk") in picker.bot.send_message.await_args.args[1]
    markup = picker.bot.send_message.await_args.kwargs["reply_markup"]
    assert all(not button.callback_data.endswith(":job-app-accept") for row in markup.inline_keyboard for button in row)
    fake_api.message_page = with_message
    incoming = message(content="Добрий день").model_copy(update={"message_id": 33})
    await rental.rental_location_query(incoming, picker.state, picker.bot, object())
    writes = [call.kwargs for call in api.await_args_list if call.kwargs["method"].startswith(("submit_", "send_"))]
    assert [call["method"] for call in writes] == ["submit_job_application", "send_job_application_message"]
    assert writes[0]["vacancy_id"] == VACANCY_ID and writes[0]["introduction"] == intro
    assert writes[1]["application_id"] == APPLICATION_ID
    assert writes[1]["message_id"] == uuid5(NAMESPACE_URL, f"sghr:jobs:{APPLICATION_ID}:42:33")
    assert any("Добрий день" in call.args[1] for call in picker.bot.send_message.await_args_list)


@pytest.mark.asyncio
async def test_employer_can_accept_application_without_leaving_chat(picker, monkeypatch):
    pending = application(role="employer")
    accepted = application(role="employer", status="accepted", row_version=2)
    messages = SimpleNamespace(
        data=(SimpleNamespace(body="Маю два роки досвіду.", sender_role="applicant"),),
        meta=SimpleNamespace(next_before_id=None),
    )

    async def fake_api(*, method, **kwargs):
        if method == "job_applications":
            return SimpleNamespace(data=(pending,), meta=SimpleNamespace(next_cursor=None))
        if method == "job_application":
            return fake_api.item
        if method == "job_application_messages":
            return messages
        assert method == "decide_job_application"
        fake_api.item = accepted
        return accepted

    fake_api.item = pending
    api = AsyncMock(side_effect=fake_api)
    monkeypatch.setattr(ui, "job_api", api)
    await tap(picker, jobs.ENTRY)
    for command in ("job-app-incoming", "job-app-open-0"):
        await tap(picker, action(picker, command))
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Написати кандидату"
    await tap(picker, action(picker, "job-app-chat"))
    markup = picker.bot.send_message.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in markup.inline_keyboard[:2]] == ["Прийняти відгук", "Відхилити відгук"]
    assert "Маю два роки досвіду." in picker.bot.send_message.await_args_list[-2].args[1]

    accept = action(picker, "job-app-accept")
    await tap(picker, accept)
    await tap(picker, accept)
    assert picker.state.data[rental.FORM]["step"] == ui.CHAT
    assert "Прийнято" in picker.bot.send_message.await_args.args[1]
    markup = picker.bot.send_message.await_args.kwargs["reply_markup"]
    assert all(not button.callback_data.endswith(":job-app-accept") for row in markup.inline_keyboard for button in row)
    assert [call.kwargs["decision"] for call in api.await_args_list
            if call.kwargs["method"] == "decide_job_application"] == ["accepted"]


@pytest.mark.asyncio
async def test_incoming_application_decision_uses_displayed_version(picker, monkeypatch):
    pending = application(role="employer")
    accepted = application(role="employer", status="accepted", row_version=2)
    api = AsyncMock(side_effect=[
        SimpleNamespace(data=(pending,), meta=SimpleNamespace(next_cursor=None)), pending, accepted, accepted,
    ])
    monkeypatch.setattr(ui, "job_api", api)
    await tap(picker, jobs.ENTRY)
    for command in ("job-applications", "job-app-incoming"):
        await tap(picker, action(picker, command))
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Сантехнік · Очікує рішення · 27.11.2026 13:14 UTC"
    await tap(picker, action(picker, "job-app-open-0"))
    card = picker.draw.await_args.kwargs["text"]
    assert "Очікує рішення · 27.11.2026 13:14 UTC" in card
    assert str(APPLICATION_ID)[:8] not in card
    screen = picker.state.data[rental.FORM]
    assert screen["app_can_decide"] and screen["app_version"] == 1
    old = action(picker, "job-app-accept")
    await tap(picker, old)
    await tap(picker, old)
    assert api.await_count == 4
    decision = api.await_args_list[2].kwargs
    assert decision["method"] == "decide_job_application"
    assert decision["decision"] == "accepted" and decision["expected_row_version"] == 1
    assert picker.state.data[rental.FORM]["app_can_decide"] is False
