"""Work arrangement through the existing HTTP and Telegram entry points."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from handlers import marketplace_jobs as jobs_ui
from handlers import marketplace_rental as picker_ui
from test_marketplace_job_vacancy_http import FILTERS, PATH, PAYLOAD, api, token, vacancy_api
from test_marketplace_job_vacancies import jobs
from test_marketplace_jobs_telegram import Choice, open_vacancy_publication
from test_marketplace_rental_search import principal, rental_database
from test_marketplace_rental_telegram import action, message, picker, tap


@pytest.mark.asyncio
async def test_remote_vacancy_can_be_found_without_location_and_edited(vacancy_api, jobs):
    service, _, _ = jobs
    remote = {key: value for key, value in PAYLOAD.items() if key not in ("country_id", "city_id")}
    remote["work_mode"] = "remote"
    transport = httpx.ASGITransport(app=vacancy_api.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        owner = token(vacancy_api, 12)
        reader = token(vacancy_api, 13)
        invalid = await client.post(PATH, headers=owner, json=remote | {"country_id": FILTERS["country_id"]})
        assert invalid.status_code == 422, invalid.text
        invalid = await client.post(PATH, headers=owner, json=remote | {"work_mode": "office"})
        assert invalid.status_code == 422, invalid.text
        created = await client.post(PATH, headers=owner, json=remote)
        assert created.status_code == 201, created.text
        office = await client.get(PATH, headers=reader, params=FILTERS)
        assert office.status_code == 200 and office.json()["data"] == []
        found = await client.get(PATH, headers=reader, params={"work_mode": "remote"})
        assert found.status_code == 200, found.text
        item, = found.json()["data"]
        assert item["id"] == created.json()["data"]["id"]
        assert item["work_mode"] == "remote" and item["city_id"] is None and item["country_id"] is None

    own, = (await service.list_owned(principal=principal(12), language="uk")).items
    assert own.country_name is None and own.city_name is None
    saved = await service.change_owned(
        principal=principal(12), vacancy_id=own.id, expected_row_version=1,
        fields={"work_mode": "remote", "profession_id": own.profession_id,
                "title": "Updated remote vacancy", "description": own.description},
    )
    assert saved.row_version == 2
    edited, = (await service.list_owned(principal=principal(12), language="uk")).items
    assert edited.work_mode == "remote" and edited.title == "Updated remote vacancy"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["any_country", "country"])
async def test_remote_publication_asks_eligibility_without_asking_for_city(picker, monkeypatch, scope):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=102)))
    monkeypatch.setattr(jobs_ui, "job_api", api)
    await open_vacancy_publication(picker, api)
    assert picker.state.data[picker_ui.FORM]["step"] == "job_mode"
    await tap(picker, action(picker, "job-remote"))
    assert picker.state.data[picker_ui.FORM]["step"] == "job_remote_scope"
    if scope == "country":
        await tap(picker, action(picker, "job-remote-country"))
        await tap(picker, action(picker, "pick-0"))
        assert picker.load.await_count == 1
        assert picker.load.await_args.kwargs["country_id"] is None
    else:
        await tap(picker, action(picker, "job-remote-any"))
        picker.load.assert_not_awaited()
    assert picker.state.data[picker_ui.FORM]["step"] == "job_title"
    for value in ("Дистанційна консультація", "Вимоги й обов’язки", "1500 EUR/місяць", "Гнучкий графік", "2"):
        await picker_ui.rental_location_query(message(content=value), picker.state, picker.bot, object())
    assert picker.state.data[picker_ui.FORM]["step"] == "job_review"
    assert "Дистанційно" in picker.bot.send_message.await_args.args[1]
    await tap(picker, action(picker, "job-save"))
    published = api.await_args.kwargs
    assert published["method"] == "publish_job_vacancy" and published["work_mode"] == "remote"
    assert published["title"] == "Дистанційна консультація"
    assert published["salary_text"] == "1500 EUR/місяць" and published["experience_years"] == 2
    assert "profession_text" not in published
    assert "country_id" not in published and "city_id" not in published
    assert published["remote_scope"] == scope
    assert published.get("remote_country_id") == (UUID(int=1) if scope == "country" else None)

# MARKETPLACE_JOB_REMOTE_GEOGRAPHY_TELEGRAM_V1
