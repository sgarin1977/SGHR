"""Exercise vacancy HTTP entry points and the real trusted Telegram transport."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Update
from sqlalchemy import select

from api.platform_bot_context import make_platform_bot_api_context
from api.routes.marketplace_job_vacancies import get_vacancy_service
from api.routes.platform_bot_entry import get_platform_bot_rates, get_platform_bot_users
from services import platform_bot_auth_proof
from services.construction.construction_api_client import ConstructionApiClientError
from services.platform_bot_api_client import PlatformBotApiClient
from test_marketplace_job_vacancies import jobs, fields
from test_marketplace_rental_http import api
from test_marketplace_rental_search import identifier, rental_database


PATH = "/api/v1/marketplace/job-vacancies"
BOT_PATH = "/api/v1/platform/bot/marketplace/job-vacancies"
FILTERS = {name: str(value) for name, value in fields().items() if name.endswith("_id")}
PAYLOAD = FILTERS | {"title": "Plumber", "description": "Site work"}


@pytest.fixture
def vacancy_api(api, jobs):
    service, _, _ = jobs
    api.app.dependency_overrides[get_vacancy_service] = lambda: service
    return api


def token(api, actor):
    value = api.codec.issue_access_token(
        user_id=identifier(actor), tenant_id=None,
        now=datetime.now(timezone.utc) - timedelta(seconds=5),
    )
    return {"Authorization": f"Bearer {value}"}


@pytest.mark.asyncio
async def test_http_publication_and_search_between_accounts(vacancy_api):
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner = token(vacancy_api, 12)
        reader = token(vacancy_api, 13)
        first = await client.post(PATH, headers=owner, json=PAYLOAD)
        second = await client.post(PATH, headers=owner, json=PAYLOAD | {"title": "Second vacancy"})
        assert first.status_code == second.status_code == 201, (first.text, second.text)
        assert first.json()["data"]["row_version"] == 1
        page = await client.get(PATH, headers=reader, params=FILTERS | {"limit": 1})
        assert page.status_code == 200, page.text
        assert page.headers["Cache-Control"] == "private, no-store"
        data = page.json()
        next_page = await client.get(PATH, headers=reader, params=FILTERS | {
            "limit": 1, "cursor": data["meta"]["next_cursor"],
        })
        assert next_page.status_code == 200, next_page.text
        items = [*data["data"], *next_page.json()["data"]]
        assert {item["id"] for item in items} == {first.json()["data"]["id"], second.json()["data"]["id"]}
        assert all("owner_user_id" not in item for item in items)


@pytest.mark.asyncio
async def test_platform_token_cannot_replace_telegram_context(vacancy_api, jobs):
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        assert (await client.get(PATH, params=FILTERS)).status_code == 401
        assert (await client.post(PATH, json=PAYLOAD)).status_code == 401
        headers = token(vacancy_api, 12) | {"X-Telegram-User-Id": "42"}
        assert (await client.get(BOT_PATH + "/search", headers=headers, params=FILTERS)).status_code == 401
        assert (await client.post(BOT_PATH + "/publish", headers=headers, json=PAYLOAD)).status_code == 401
        invalid = await client.post(PATH, headers=headers, json=PAYLOAD | {"owner_user_id": str(identifier(13))})
        assert invalid.status_code == 422, invalid.text
        invalid = await client.get(PATH, headers=headers, params=FILTERS | {"tenant_id": str(identifier(13))})
        assert invalid.status_code == 422, invalid.text
    _, session, vacancies = jobs
    assert session.execute(select(vacancies.c.id)).first() is None


@pytest.mark.asyncio
async def test_telegram_transport_uses_canonical_user(vacancy_api, jobs, monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.replace(tzinfo=None) if tz is None else current.astimezone(tz)

    current = FixedClock(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(platform_bot_auth_proof, "datetime", FixedClock)
    author = identifier(12)
    users = SimpleNamespace(
        get_by_platform_account=AsyncMock(return_value=SimpleNamespace(user_id=author, status="active")),
        get_by_id=AsyncMock(return_value=SimpleNamespace(id=author, status="active", tenant_id=None)),
    )
    vacancy_api.app.dependency_overrides[get_platform_bot_users] = lambda: users
    vacancy_api.app.dependency_overrides[get_platform_bot_rates] = lambda: vacancy_api.rate

    async with Bot(token="123456:local-marketplace-vacancy-test") as bot:
        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": int(current.timestamp()), "text": "Vacancies",
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
            },
        }, context={"bot": bot})
        context = make_platform_bot_api_context(bot=bot, update=update)
        async with PlatformBotApiClient(application=vacancy_api.app, context=context) as client:
            created = await client.publish_job_vacancy(**fields())
            found = await client.search_job_vacancies(
                country_id=identifier(1), city_id=identifier(3), profession_id=identifier(50),
            )
            owned = await client.my_job_vacancies(language="uk")
            assert [item.id for item in owned.data] == [created.id]
            saved = await client.change_my_job_vacancy(
                vacancy_id=created.id, expected_row_version=1,
                fields=fields(title="Updated title"),
            )
            assert saved.row_version == 2
            with pytest.raises(ConstructionApiClientError) as stale:
                await client.change_my_job_vacancy(vacancy_id=created.id, expected_row_version=1)
            assert stale.value.status_code == 409
            withdrawn = await client.change_my_job_vacancy(vacancy_id=created.id, expected_row_version=2)
            assert withdrawn.row_version == 3
            assert (await client.my_job_vacancies(language="uk")).data == ()
    assert [item.id for item in found.data] == [created.id]
    _, session, vacancies = jobs
    assert session.execute(select(vacancies.c.owner_user_id)).scalar_one() == author
    assert users.get_by_platform_account.await_count == 7
    users.get_by_platform_account.assert_awaited_with("telegram", "42")


@pytest.mark.asyncio
async def test_custom_profession_is_displayed_and_searchable(vacancy_api, jobs):
    service, _, _ = jobs
    from test_marketplace_rental_search import principal

    payload = {key: value for key, value in PAYLOAD.items() if key != "profession_id"}
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        custom = payload | {"profession_text": " Майстер із ремонту кавомашин "}
        response = await client.post(PATH, json=custom | {"profession_id": PAYLOAD["profession_id"]}, headers=owner)
        assert response.status_code == 422, response.text
        response = await client.post(PATH, json=custom, headers=owner)
        assert response.status_code == 201, response.text
        found = await client.get(PATH, params={
            "country_id": FILTERS["country_id"], "city_id": FILTERS["city_id"],
            "profession_text": "кавомашин",
        }, headers=reader)
        assert found.status_code == 200, found.text
        item, = found.json()["data"]
        assert item["id"] == response.json()["data"]["id"] and item["profession_id"] is None
        assert item["profession_name"] == "Майстер із ремонту кавомашин"

    own, = (await service.list_owned(principal=principal(12), language="uk")).items
    assert own.profession_text == own.profession_name
    updated = await service.change_owned(
        principal=principal(12), vacancy_id=own.id, expected_row_version=1,
        fields=fields(profession_id=None, profession_text="Майстер із ремонту техніки"),
    )
    assert updated.row_version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["office", "remote"])
async def test_job_details_and_title_search_without_profession(vacancy_api, jobs, mode):
    from test_marketplace_rental_search import principal

    service, _, _ = jobs
    filters = {"work_mode": mode}
    if mode == "office":
        filters.update(country_id=FILTERS["country_id"], city_id=FILTERS["city_id"])
    publication = filters | {
        "title": "Coffee machine technician", "description": "Requirements and responsibilities",
        "salary_text": None, "work_schedule": " Monday–Friday ", "experience_years": 0,
    }
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        for invalid in ({"experience_years": -1}, {"experience_years": "2"}, {"salary_text": "   "}):
            response = await client.post(PATH, headers=owner, json=publication | invalid)
            assert response.status_code == 422, response.text
        created = await client.post(PATH, headers=owner, json=publication)
        assert created.status_code == 201, created.text

        found = await client.get(PATH, headers=reader, params=filters | {"title_query": "coffee machine"})
        assert found.status_code == 200, found.text
        item, = found.json()["data"]
        assert item["id"] == created.json()["data"]["id"] and item["profession_id"] is None
        assert item["profession_name"] is None and item["salary_text"] is None
        assert item["work_schedule"] == "Monday–Friday" and item["experience_years"] == 0
        missing = await client.get(PATH, headers=reader, params=filters | {"title_query": "responsibilities"})
        assert missing.status_code == 200 and missing.json()["data"] == []

    own, = (await service.list_owned(principal=principal(12), language="uk")).items
    updated = await service.change_owned(
        principal=principal(12), vacancy_id=own.id, expected_row_version=1,
        fields={
            "country_id": own.country_id, "city_id": own.city_id, "work_mode": mode,
            "title": own.title, "description": own.description, "salary_text": " 1500 EUR/month ",
            "work_schedule": own.work_schedule, "experience_years": 2,
        },
    )
    assert updated.row_version == 2
    own, = (await service.list_owned(principal=principal(12), language="uk")).items
    assert own.salary_text == "1500 EUR/month" and own.experience_years == 2
