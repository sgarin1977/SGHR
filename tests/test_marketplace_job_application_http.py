"""Job application HTTP entry points with local SQLite and Telegram proofs."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Update

from api.app import create_app
from api.platform_bot_context import make_platform_bot_api_context
from api.routes.marketplace_job_applications import get_job_application_service
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from services import platform_bot_auth_proof
from services.construction.construction_api_client import ConstructionApiClientError
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_job_applications import job_chat
from test_marketplace_job_vacancies import fields, jobs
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
async def telegram(app, actor):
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
async def test_raw_http_request_cannot_open_private_application_routes(app):
    transport = httpx.ASGITransport(app=app[0], raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        headers = {"X-Telegram-User-Id": "13"}
        read = await client.get(PATH, headers=headers)
        assert read.status_code == 401, read.text
        write = await client.post(PATH, headers=headers, json={"vacancy_id": str(identifier(2))})
        assert write.status_code == 401, write.text
