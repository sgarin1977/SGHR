"""Job application HTTP entry points with local SQLite and Telegram proofs."""
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Update

from api import marketplace_chat_notifications as notices
from api.app import create_app
from api.platform_bot_context import make_platform_bot_api_context
from api.routes.marketplace_job_applications import get_job_application_service
from api.routes.marketplace_rental_bookings import get_rental_booking_service
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from services import platform_bot_auth_proof
from services.construction.construction_api_client import ConstructionApiClientError
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_job_applications import job_chat
from test_marketplace_job_vacancies import fields, jobs
from test_marketplace_rental_booking_chat import booking_chat
from test_marketplace_rental_search import identifier, principal, rental_database


PATH = "/api/v1/platform/bot/marketplace/job-applications"


@pytest.fixture
def app(job_chat, monkeypatch):
    service, _, _, _, _ = job_chat
    application = create_app()
    application.dependency_overrides[get_job_application_service] = lambda: service
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(
            side_effect=lambda platform, user_id: SimpleNamespace(user_id=identifier(int(user_id)), status="active"),
        ),
        get_by_id=AsyncMock(side_effect=lambda user_id: SimpleNamespace(id=user_id, status="active")),
    )
    rates = SimpleNamespace(ensure_platform_user_allowed=AsyncMock())
    application.dependency_overrides[get_platform_bot_users] = lambda: users
    application.dependency_overrides[get_platform_bot_rates] = lambda: rates

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.replace(tzinfo=None) if tz is None else current.astimezone(tz)

    current = FixedClock(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(platform_bot_auth_proof, "datetime", FixedClock)
    return application, current


@asynccontextmanager
async def telegram(app, actor, *, send_message=None):
    application, current = app
    async with Bot(token="123456:local-job-application-test") as bot:
        update = Update.model_validate({
            "update_id": actor,
            "message": {
                "message_id": 1, "date": int(current.timestamp()), "text": "Apply",
                "chat": {"id": actor, "type": "private"},
                "from": {"id": actor, "is_bot": False, "first_name": "Test"},
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=update)
        context = replace(context, send_telegram_message=send_message)
        async with PlatformBotApiClient(application=application, context=context) as client:
            yield client


@pytest.mark.asyncio
async def test_application_and_chat_use_two_canonical_accounts(app, job_chat):
    _, vacancy_service, _, _, _ = job_chat
    vacancy = await vacancy_service.publish(principal=principal(12), fields=fields())
    async with telegram(app, 13) as candidate:
        applied = await candidate.submit_job_application(vacancy_id=vacancy.id)
        assert applied.status == "pending"
        assert await candidate.submit_job_application(vacancy_id=vacancy.id) == applied
        assert (await candidate.job_applications(role="applicant")).data == (applied,)
        question = await candidate.send_job_application_message(
            application_id=applied.id, message_id=identifier(71), body="Details?",
        )
        assert question.sender_role == "applicant"
        with pytest.raises(ConstructionApiClientError) as forbidden:
            await candidate.decide_job_application(application_id=applied.id, expected_row_version=1, decision="accepted")
        assert forbidden.value.status_code == 404

    async with telegram(app, 12) as employer:
        assert [item.id for item in (await employer.job_applications(role="employer")).data] == [applied.id]
        accepted = await employer.decide_job_application(
            application_id=applied.id, expected_row_version=1, decision="accepted",
        )
        assert accepted.row_version == 2
        with pytest.raises(ConstructionApiClientError) as stale:
            await employer.decide_job_application(application_id=applied.id, expected_row_version=1, decision="declined")
        assert stale.value.status_code == 409
        reply = await employer.send_job_application_message(
            application_id=applied.id, message_id=identifier(72), body="Of course",
        )
        assert reply.sender_role == "employer"

    async with telegram(app, 13) as candidate:
        assert (await candidate.job_application(application_id=applied.id)).status == "accepted"
        page = await candidate.job_application_messages(application_id=applied.id, limit=1)
        assert page.data == (reply,) and page.meta.next_before_id == reply.id
        older = await candidate.job_application_messages(application_id=applied.id, before_id=reply.id)
        assert older.data == (question,)

    async with telegram(app, 14) as stranger:
        with pytest.raises(ConstructionApiClientError) as private:
            await stranger.job_application_messages(application_id=applied.id)
        assert private.value.status_code == 404


@pytest.mark.asyncio
async def test_introduction_is_one_private_message_and_changed_retry_conflicts(app, job_chat):
    _, vacancies, _, _, _ = job_chat
    vacancy = await vacancies.publish(principal=principal(12), fields=fields())
    async with telegram(app, 13) as candidate:
        with pytest.raises(ConstructionApiClientError) as blank:
            await candidate.submit_job_application(vacancy_id=vacancy.id, introduction="   ")
        assert blank.value.status_code == 422
        text = "Працюю за цією спеціальністю два роки."
        app_item = await candidate.submit_job_application(vacancy_id=vacancy.id, introduction=text)
        replay = await candidate.submit_job_application(vacancy_id=vacancy.id, introduction=text)
        assert replay == app_item
        with pytest.raises(ConstructionApiClientError) as changed:
            await candidate.submit_job_application(vacancy_id=vacancy.id, introduction="Інший текст")
        assert changed.value.status_code == 409
    async with telegram(app, 12) as employer:
        page = await employer.job_application_messages(application_id=app_item.id)
        first, = page.data
        assert first.body == text and first.sender_role == "applicant"


@pytest.mark.asyncio
async def test_chat_notices_are_private_and_sent_once_after_commit(app, job_chat, booking_chat, monkeypatch):
    _, vacancies, _, _, _ = job_chat
    rental_service, _, _ = booking_chat
    app[0].dependency_overrides[get_rental_booking_service] = lambda: rental_service
    monkeypatch.setattr(notices, "get_telegram_destination", AsyncMock(
        side_effect=lambda session, user_id: (user_id.int, "uk"),
    ))
    vacancy = await vacancies.publish(principal=principal(12), fields=fields())
    send = AsyncMock()
    async with telegram(app, 13, send_message=send) as applicant:
        for _ in range(2):
            applied = await applicant.submit_job_application(vacancy_id=vacancy.id, introduction="Private intro")
    async with telegram(app, 12, send_message=send) as guest:
        for _ in range(2):
            await guest.send_rental_booking_message(
                booking_id=identifier(1), message_id=identifier(54), body="Private question",
            )
    assert [call.args[0] for call in send.await_args_list] == [12, 13]
    assert applied.vacancy_title in send.await_args_list[0].args[1]
    assert "Будинок · Lisboa" in send.await_args_list[1].args[1]
    assert "Будинок із терасою" in send.await_args_list[1].args[1]
    assert str(identifier(1)) not in send.await_args_list[1].args[1]
    for call, expected in zip(send.await_args_list, (("j", applied.id), ("r", identifier(1)))):
        assert "Private" not in call.args[1]
        button = call.kwargs["reply_markup"].inline_keyboard[0][0]
        assert notices.parse_chat_notice(button.callback_data) == expected

    send.side_effect = RuntimeError("Delivery unavailable")
    async with telegram(app, 13, send_message=send) as owner:
        reply = await owner.send_rental_booking_message(
            booking_id=identifier(1), message_id=identifier(55), body="Reply",
        )
        assert reply.id == identifier(55)
    async with telegram(app, 12) as guest:
        assert reply in (await guest.rental_booking_messages(booking_id=identifier(1))).data
    assert send.await_count == 3


@pytest.mark.asyncio
async def test_booking_confirmation_notifies_guest_once(app, booking_chat, monkeypatch):
    rental_service, _, _ = booking_chat
    app[0].dependency_overrides[get_rental_booking_service] = lambda: rental_service
    destination = AsyncMock(return_value=(12, "uk"))
    monkeypatch.setattr(notices, "get_telegram_destination", destination)
    send = AsyncMock()
    booking_id = identifier(1)
    async with telegram(app, 13, send_message=send) as owner:
        for _ in range(2):
            booking = await owner.decide_rental_booking(
                booking_id=booking_id, expected_row_version=1, decision="confirmed",
            )
            assert booking.status == "confirmed"
    destination.assert_awaited_once_with(rental_service.session, identifier(12))
    send.assert_awaited_once()
    chat_id, text = send.await_args.args
    assert chat_id == 12
    assert "Власник підтвердив бронювання." in text and "Будинок із терасою" in text
    assert "10.01.2027 — 13.01.2027" in text and str(booking_id) not in text
    button = send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert notices.parse_chat_notice(button.callback_data) == ("r", booking_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["accepted", "declined"])
async def test_job_application_acceptance_notifies_candidate_once(app, job_chat, monkeypatch, decision):
    application_service, vacancy_service, _, _, _ = job_chat
    destination = AsyncMock(return_value=(13, "uk"))
    monkeypatch.setattr(notices, "get_telegram_destination", destination)
    vacancy = await vacancy_service.publish(principal=principal(12), fields=fields())
    async with telegram(app, 13) as candidate:
        applied = await candidate.submit_job_application(vacancy_id=vacancy.id)

    send = AsyncMock()
    async with telegram(app, 12, send_message=send) as employer:
        for _ in range(2):
            updated = await employer.decide_job_application(
                application_id=applied.id, expected_row_version=1, decision=decision,
            )
            assert updated.status == decision

    if decision == "declined":
        destination.assert_not_awaited()
        send.assert_not_awaited()
        return

    destination.assert_awaited_once_with(application_service.session, identifier(13))
    send.assert_awaited_once()
    chat_id, text = send.await_args.args
    assert chat_id == 13
    assert text.splitlines() == ["Роботодавець прийняв ваш відгук.", applied.vacancy_title]
    button = send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert notices.parse_chat_notice(button.callback_data) == ("j", applied.id)


@pytest.mark.asyncio
async def test_raw_http_request_cannot_open_private_application_routes(app):
    transport = httpx.ASGITransport(app=app[0], raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        headers = {"X-Telegram-User-Id": "13"}
        read = await client.get(PATH, headers=headers)
        assert read.status_code == 401, read.text
        write = await client.post(PATH, headers=headers, json={"vacancy_id": str(identifier(2))})
        assert write.status_code == 401, write.text
