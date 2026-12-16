"""Exercise vacancy HTTP entry points and the real trusted Telegram transport."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from uuid import UUID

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
    from services.api_platform_principal import ApiPlatformPrincipal

    service, session, vacancies = jobs
    cities = service.repository.cities
    countries = service.repository.countries
    session.execute(countries.update().where(countries.c.id == identifier(1)).values(name_ru="Portugal"))
    session.execute(cities.update().where(cities.c.id == identifier(3)).values(
        name_uk="Лісабон", metadata={"localized_names": {"ru": "Лиссабон"}},
    ))
    session.commit()
    remote = await service.publish(principal=ApiPlatformPrincipal(identifier(13)), fields={
        "title": "Remote vacancy", "description": "Remote work", "work_mode": "remote",
        "remote_scope": "country", "remote_country_id": identifier(1),
    })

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
            created = await client.publish_job_vacancy(**fields(
                company_name="  Casa Norte  ", work_schedule="Night shift",
                work_schedule_code="full_time",
                salary_text="1500 EUR/month",
            ))
            found = await client.search_job_vacancies(
                work_mode="all", country_id=identifier(1), city_id=identifier(3), language="ru",
            )
            on_site = await client.search_job_vacancies(
                work_mode="on_site", role_query="Сантехнік", schedule_query="NIGHT",
                work_schedule_code="full_time",
                min_salary="1500", salary_currency="EUR", salary_period="month",
            )
            assert [item.id for item in on_site.data] == [created.id]
            owned = await client.my_job_vacancies(language="uk")
            assert [item.id for item in owned.data] == [created.id]
            assert owned.data[0].company_name == "Casa Norte"
            assert owned.data[0].work_schedule_code == "full_time"
            assert (owned.data[0].country_name, owned.data[0].city_name) == ("Португалія", "Лісабон")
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
    results = {item.id: item for item in found.data}
    assert set(results) == {created.id, remote.id}
    office_item = results[created.id]
    remote_item = results[remote.id]
    assert office_item.company_name == "Casa Norte"
    assert (office_item.country_name, office_item.city_name) == ("Португалия", "Лиссабон")
    assert remote_item.country_name is None and remote_item.city_name is None
    assert remote_item.remote_country_name == "Португалия"
    assert session.execute(select(
        vacancies.c.owner_user_id, vacancies.c.company_name,
    ).where(vacancies.c.id == created.id)).one() == (author, "Casa Norte")
    assert users.get_by_platform_account.await_count == 8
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
        for invalid in (
            {"experience_years": -1}, {"experience_years": "2"}, {"salary_text": "   "},
            {"company_name": "   "}, {"company_name": "First\nSecond"}, {"company_name": "X" * 161},
        ):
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


@pytest.mark.asyncio
async def test_browse_both_vacancy_modes_without_location(vacancy_api):
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner = token(vacancy_api, 12)
        reader = token(vacancy_api, 13)
        remote = {"work_mode": "remote", "title": "Remote trade", "description": "Remote vacancy"}
        office = await client.post(PATH, headers=owner, json=PAYLOAD)
        remote_response = await client.post(PATH, headers=owner, json=remote)
        assert office.status_code == remote_response.status_code == 201
        expected_ids = {office.json()["data"]["id"], remote_response.json()["data"]["id"]}

        response = await client.get(PATH, headers=reader, params={"work_mode": "all", "limit": 1})
        assert response.status_code == 200, response.text
        first = response.json()
        assert len(first["data"]) == 1 and first["meta"]["next_cursor"]
        response = await client.get(PATH, headers=reader, params={
            "work_mode": "all", "limit": 1, "cursor": first["meta"]["next_cursor"],
        })
        assert response.status_code == 200, response.text
        listings = first["data"] + response.json()["data"]
        assert {item["id"] for item in listings} == expected_ids
        assert {item["work_mode"] for item in listings} == {"office", "remote"}

        response = await client.get(PATH, headers=reader, params={"work_mode": "on_site"})
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["data"]] == [office.json()["data"]["id"]]
        assert (await client.post(PATH, headers=owner, json=PAYLOAD | {"work_mode": "on_site"})).status_code == 422

        response = await client.get(PATH, headers=reader, params={
            "work_mode": "all", "country_id": FILTERS["country_id"],
        })
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["data"]] == [office.json()["data"]["id"]]
        assert (await client.get(PATH, headers=reader, params={"work_mode": "all", "city_id": FILTERS["city_id"]})).status_code == 422
        assert (await client.get(PATH, headers=reader)).status_code == 422
        assert (await client.post(PATH, headers=owner, json=PAYLOAD | {"work_mode": "all"})).status_code == 422

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1

# MARKETPLACE_VACANCY_SEARCH_MODES_V1


@pytest.mark.asyncio
async def test_role_query_matches_title_custom_and_translated_profession(vacancy_api):
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        payloads = [
            PAYLOAD | {"title": "Electrical maintenance", "profession_id": str(identifier(52))},
            PAYLOAD | {"title": "Building repairs", "profession_id": None, "profession_text": "Електрик"},
            PAYLOAD | {"title": "Електрик для складу", "profession_id": None},
            PAYLOAD | {"title": "Driver", "profession_id": None, "description": "Електрик працює в іншому відділі"},
        ]
        ids = []
        for payload in payloads:
            created = await client.post(PATH, headers=owner, json=payload)
            assert created.status_code == 201, created.text
            ids.append(created.json()["data"]["id"])

        params = {"work_mode": "on_site", "country_id": FILTERS["country_id"], "city_id": FILTERS["city_id"]}
        response = await client.get(PATH, headers=reader, params=params | {"role_query": "Електрик"})
        assert response.status_code == 200, response.text
        assert {item["id"] for item in response.json()["data"]} == set(ids[:3])

        response = await client.get(PATH, headers=reader, params=params | {"title_query": "Електрик"})
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["data"]] == [ids[2]]

        response = await client.get(PATH, headers=reader, params=params | {"role_query": "%"})
        assert response.status_code == 200, response.text
        assert response.json()["data"] == []

# MARKETPLACE_VACANCY_ROLE_QUERY_V1


@pytest.mark.asyncio
async def test_hybrid_and_remote_country_eligibility(vacancy_api, jobs):
    from services.api_platform_principal import ApiPlatformPrincipal

    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        remote = {"work_mode": "remote", "title": "Remote sample", "description": "Remote vacancy"}
        portugal, spain = str(identifier(1)), str(identifier(6))
        ids = {}
        for name, payload in {
            "hybrid": PAYLOAD | {"work_mode": "hybrid"},
            "office": PAYLOAD,
            "unknown": remote,
            "any": remote | {"remote_scope": "any_country"},
            "portugal": remote | {"remote_scope": "country", "remote_country_id": portugal},
            "spain": remote | {"remote_scope": "country", "remote_country_id": spain},
        }.items():
            created = await client.post(PATH, headers=owner, json=payload)
            assert created.status_code == 201, created.text
            ids[name] = created.json()["data"]["id"]

        for mode, names in (("hybrid", {"hybrid"}), ("on_site", {"office"}), ("all", set(ids))):
            response = await client.get(PATH, headers=reader, params={"work_mode": mode})
            assert response.status_code == 200, response.text
            assert {item["id"] for item in response.json()["data"]} == {ids[name] for name in names}

        lisbon = str(identifier(3))
        for place, names in (
            ({"country_id": portugal}, {"office", "hybrid", "any", "portugal"}),
            ({"country_id": portugal, "city_id": lisbon}, {"office", "hybrid", "any", "portugal"}),
            ({"country_id": spain}, {"any", "spain"}),
            ({"country_id": spain, "city_id": lisbon}, set()),
            ({"country_id": portugal, "city_id": str(identifier(4))}, set()),
            ({"country_id": str(identifier(2))}, set()),
            ({"country_id": str(identifier(7))}, set()),
        ):
            response = await client.get(PATH, headers=reader, params=place | {"work_mode": "all"})
            assert response.status_code == 200, response.text
            assert {item["id"] for item in response.json()["data"]} == {ids[name] for name in names}

        filters = {"work_mode": "all", "country_id": portugal, "city_id": lisbon, "role_query": "Remote", "limit": 1}
        response = await client.get(PATH, headers=reader, params=filters)
        assert response.status_code == 200, response.text
        first = response.json()
        assert len(first["data"]) == 1
        assert first["meta"]["next_cursor"]
        response = await client.get(PATH, headers=reader, params=filters | {"cursor": first["meta"]["next_cursor"]})
        assert response.status_code == 200, response.text
        second = response.json()
        assert len(second["data"]) == 1 and second["meta"]["next_cursor"] is None
        assert {item["id"] for item in first["data"] + second["data"]} == {ids["any"], ids["portugal"]}

        for country, names in ((spain, {"any", "spain"}), (portugal, {"any", "portugal"})):
            response = await client.get(PATH, headers=reader, params={
                "work_mode": "remote", "candidate_country_id": country,
            })
            assert response.status_code == 200, response.text
            rows = {item["id"]: item for item in response.json()["data"]}
            assert set(rows) == {ids[name] for name in names}
            if country == portugal:
                assert rows[ids["portugal"]]["remote_country_name"] == "Portugal"
                assert rows[ids["portugal"]]["city_id"] is None

        response = await client.get(PATH, headers=reader, params={"work_mode": "remote"})
        assert response.status_code == 200, response.text
        rows = {item["id"]: item for item in response.json()["data"]}
        assert rows[ids["unknown"]]["remote_scope"] is None

        for payload in (
            remote | {"remote_scope": "country"},
            remote | {"remote_scope": "country", "remote_country_id": str(identifier(2))},
            PAYLOAD | {"work_mode": "hybrid", "remote_scope": "any_country"},
        ):
            invalid = await client.post(PATH, headers=owner, json=payload)
            assert invalid.status_code == 422, invalid.text

    service, _, _ = jobs
    principal = ApiPlatformPrincipal(identifier(12))
    result = await service.change_owned(
        principal=principal, vacancy_id=UUID(ids["portugal"]), expected_row_version=1,
        fields=remote | {"title": "Edited by older client"},
    )
    assert result.row_version == 2
    owned = await service.list_owned(principal=principal, language="uk")
    item = next(item for item in owned.items if item.id == UUID(ids["portugal"]))
    assert item.remote_scope == "country" and item.remote_country_id == identifier(1)

# MARKETPLACE_JOB_ARRANGEMENT_BACKEND_V1


@pytest.mark.asyncio
async def test_salary_requires_currency_and_period_but_legacy_edit_can_keep_old_value(vacancy_api, jobs):
    from sqlalchemy import update
    from test_marketplace_rental_search import principal

    service, session, vacancies = jobs
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        for salary in ("300", "300 USD", "300 per month", "300 ZZZ/month", "300 $/month"):
            denied = await client.post(PATH, headers=owner, json=PAYLOAD | {"salary_text": salary})
            assert denied.status_code == 422, denied.text
            assert "pay period" in denied.json()["error"]["message"]

        explicit = "1500–2000 EUR/month"
        created = await client.post(PATH, headers=owner, json=PAYLOAD | {"salary_text": explicit})
        assert created.status_code == 201, created.text
        result = await client.get(PATH, headers=reader, params=FILTERS)
        item, = result.json()["data"]
        assert item["salary_text"] == explicit

        vacancy_id = UUID(created.json()["data"]["id"])
        session.execute(update(vacancies).where(vacancies.c.id == vacancy_id).values(salary_text=" 300 "))
        session.commit()
        result = await client.get(PATH, headers=reader, params=FILTERS)
        item, = result.json()["data"]
        assert item["salary_text"] is None

    owner_view, = (await service.list_owned(principal=principal(12), language="uk")).items
    assert owner_view.salary_text == " 300 "
    saved = await service.change_owned(
        principal=principal(12), vacancy_id=vacancy_id, expected_row_version=1,
        fields=fields(title="Updated title", salary_text="300"),
    )
    assert saved.row_version == 2
    owner_view, = (await service.list_owned(principal=principal(12), language="uk")).items
    assert owner_view.salary_text == " 300 " and owner_view.title == "Updated title"

# MARKETPLACE_JOB_SALARY_AND_DATE_V1

# MARKETPLACE_JOB_COMPANY_V1

@pytest.mark.asyncio
async def test_schedule_filter_combines_with_work_mode_before_pagination(vacancy_api):
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        matching_ids = set()
        vacancies = (
            ("Night plumber", "Night shift 22:00–06:00", "office"),
            ("Night fitter", "NIGHT SHIFT", "office"),
            ("No schedule", None, "office"),
            ("Day vacancy", "Day shift", "office"),
            ("Hybrid night shift", "Night shift", "hybrid"),
        )
        for title, schedule, mode in vacancies:
            created = await client.post(PATH, headers=owner, json=PAYLOAD | {
                "title": title, "work_schedule": schedule, "work_mode": mode,
            })
            assert created.status_code == 201, created.text
            if title in ("Night plumber", "Night fitter"):
                matching_ids.add(created.json()["data"]["id"])

        filters = FILTERS | {"work_mode": "on_site", "schedule_query": "  night shift  ", "limit": 1}
        first = await client.get(PATH, headers=reader, params=filters)
        assert first.status_code == 200, first.text
        first_page = first.json()
        first_item, = first_page["data"]
        assert first_page["meta"]["next_cursor"] is not None

        second = await client.get(PATH, headers=reader, params=filters | {
            "cursor": first_page["meta"]["next_cursor"],
        })
        assert second.status_code == 200, second.text
        second_page = second.json()
        second_item, = second_page["data"]
        assert second_page["meta"]["next_cursor"] is None
        assert {first_item["id"], second_item["id"]} == matching_ids

        literal = await client.get(PATH, headers=reader, params=filters | {"schedule_query": "%"})
        assert literal.status_code == 200, literal.text
        assert literal.json()["data"] == []
        invalid = await client.get(PATH, headers=reader, params=filters | {"schedule_query": "   "})
        assert invalid.status_code == 422, invalid.text
        rejected = await client.post(PATH, headers=owner, json=PAYLOAD | {"schedule_query": "Night"})
        assert rejected.status_code == 422, rejected.text

# MARKETPLACE_JOB_SCHEDULE_SEARCH_V1

@pytest.mark.asyncio
async def test_salary_search_uses_lower_bound_currency_period_and_current_salary(vacancy_api, jobs):
    from sqlalchemy import update
    from test_marketplace_rental_search import principal

    service, session, vacancies = jobs
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        ids = {}
        for key, salary in (
            ("range", "1 500,50–2 000 EUR/mês"),
            ("equal", "EUR 1500 per month"),
            ("below", "1300–2000 EUR/month"),
            ("currency", "2000 USD/month"),
            ("period", "2000 EUR/week"),
            ("empty", None),
            ("stale", "1800 EUR/month"),
        ):
            created = await client.post(PATH, headers=owner, json=PAYLOAD | {"salary_text": salary})
            assert created.status_code == 201, created.text
            ids[key] = created.json()["data"]["id"]

        session.execute(update(vacancies).where(vacancies.c.id == UUID(ids["stale"])).values(
            salary_text="900 EUR/month",
        ))
        session.commit()
        filters = FILTERS | {"min_salary": "1500", "salary_currency": "EUR", "salary_period": "month"}
        first = await client.get(PATH, headers=reader, params=filters | {"limit": 1})
        assert first.status_code == 200, first.text
        cursor = first.json()["meta"]["next_cursor"]
        assert cursor is not None
        second = await client.get(PATH, headers=reader, params=filters | {"limit": 1, "cursor": cursor})
        assert second.status_code == 200, second.text
        assert second.json()["meta"]["next_cursor"] is None
        assert {item["id"] for item in first.json()["data"] + second.json()["data"]} == {ids["range"], ids["equal"]}

        for query in (
            FILTERS | {"min_salary": "1500"},
            filters | {"salary_currency": "ZZZ"},
            filters | {"min_salary": "NaN"},
        ):
            invalid = await client.get(PATH, headers=reader, params=query)
            assert invalid.status_code == 422, invalid.text

        edited = await service.change_owned(
            principal=principal(), vacancy_id=UUID(ids["below"]), expected_row_version=1,
            fields=fields(salary_text="€1700 per month"),
        )
        cleared = await service.change_owned(
            principal=principal(), vacancy_id=UUID(ids["equal"]), expected_row_version=1,
            fields=fields(salary_text=None),
        )
        assert edited.row_version == cleared.row_version == 2
        result = await client.get(PATH, headers=reader, params=filters)
        assert result.status_code == 200, result.text
        assert {item["id"] for item in result.json()["data"]} == {ids["range"], ids["below"]}

# MARKETPLACE_JOB_SALARY_FILTER_API_V1

@pytest.mark.asyncio
async def test_schedule_choice_filters_exact_code_and_preserves_legacy_schedule(vacancy_api, jobs):
    from test_marketplace_rental_search import principal

    service, _, _ = jobs
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner, reader = token(vacancy_api, 12), token(vacancy_api, 13)
        ids = {}
        for key, options in (
            ("full", {"work_schedule_code": "full_time", "work_schedule": "Monday–Friday"}),
            ("part", {"work_schedule_code": "part_time"}),
            ("legacy", {"work_schedule": "Full time"}),
        ):
            created = await client.post(PATH, headers=owner, json=PAYLOAD | options)
            assert created.status_code == 201, created.text
            ids[key] = created.json()["data"]["id"]

        response = await client.get(PATH, headers=reader, params=FILTERS | {"work_schedule_code": "full_time"})
        assert response.status_code == 200, response.text
        item, = response.json()["data"]
        assert item["id"] == ids["full"] and item["work_schedule"] == "Monday–Friday"
        assert item["work_schedule_code"] == "full_time"

        legacy = await client.get(PATH, headers=reader, params=FILTERS | {"schedule_query": "full time"})
        assert legacy.status_code == 200, legacy.text
        item, = legacy.json()["data"]
        assert item["id"] == ids["legacy"]
        assert item["work_schedule"] == "Full time" and item["work_schedule_code"] is None

        invalid = await client.get(PATH, headers=reader, params=FILTERS | {"work_schedule_code": "flexible"})
        assert invalid.status_code == 422, invalid.text
        invalid = await client.post(PATH, headers=owner, json=PAYLOAD | {"work_schedule_code": "flexible"})
        assert invalid.status_code == 422, invalid.text

        vacancy_id = UUID(ids["full"])
        unchanged = await service.change_owned(
            principal=principal(), vacancy_id=vacancy_id, expected_row_version=1,
            fields=fields(title="Updated title", work_schedule="Monday–Friday"),
        )
        assert unchanged.row_version == 2
        still_full = await client.get(PATH, headers=reader, params=FILTERS | {"work_schedule_code": "full_time"})
        assert still_full.status_code == 200, still_full.text
        assert [row["id"] for row in still_full.json()["data"]] == [ids["full"]]

        reassigned = await service.change_owned(
            principal=principal(), vacancy_id=vacancy_id, expected_row_version=2,
            fields=fields(work_schedule=None, work_schedule_code="part_time"),
        )
        assert reassigned.row_version == 3
        part_time = await client.get(PATH, headers=reader, params=FILTERS | {"work_schedule_code": "part_time"})
        assert part_time.status_code == 200, part_time.text
        assert {row["id"] for row in part_time.json()["data"]} == {ids["full"], ids["part"]}

        text_edit = await service.change_owned(
            principal=principal(), vacancy_id=vacancy_id, expected_row_version=3,
            fields=fields(work_schedule="Night shift"),
        )
        assert text_edit.row_version == 4
        result = await client.get(PATH, headers=reader, params=FILTERS)
        assert result.status_code == 200, result.text
        item = next(row for row in result.json()["data"] if row["id"] == ids["full"])
        assert item["work_schedule"] == "Night shift" and item["work_schedule_code"] is None

# MARKETPLACE_JOB_SCHEDULE_CHOICE_API_V1
