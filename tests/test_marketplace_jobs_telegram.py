"""Telegram vacancy flows with the existing marketplace selector."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from handlers import marketplace_jobs as jobs
from handlers import marketplace_rental as rental
from handlers.start import get_main_menu_keyboard
from test_marketplace_rental_telegram import action, message, picker, tap


async def open_vacancy_publication(picker, api):
    await tap(picker, jobs.ENTRY)
    home = picker.draw.await_args.kwargs["reply_markup"]
    assert all(
        button.callback_data != action(picker, "job-publish")
        for row in home.inline_keyboard for button in row
    )
    publication_result = api.return_value
    api.return_value = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    try:
        await tap(picker, action(picker, "job-mine"))
    finally:
        api.return_value = publication_result
    assert api.await_args.kwargs["method"] == "my_job_vacancies"
    api.reset_mock()

    navigation = picker.bot.send_message.await_args.kwargs["reply_markup"]
    publish, = (
        button for row in navigation.inline_keyboard for button in row
        if button.callback_data == action(picker, "job-publish")
    )
    await tap(picker, publish.callback_data)
    assert picker.state.data[rental.FORM]["step"] == "job_mode"


@pytest.mark.asyncio
async def test_back_from_publication_returns_to_my_vacancies(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "job_mine"
    assert api.await_args.kwargs["method"] == "my_job_vacancies"


class Choice:
    id = UUID(int=101)
    name = "Сантехнік"

    def model_dump(self, *, mode):
        return {"id": str(self.id), "name": self.name}


@pytest.mark.asyncio
async def test_search_uses_the_vacancy_title(picker, monkeypatch):
    vacancy = SimpleNamespace(
        id=UUID(int=102), title="Сантехнік", description="Робота в Лісабоні",
        model_dump=lambda **_: {"title": "Сантехнік", "description": "Робота в Лісабоні"},
    )
    api = AsyncMock(return_value=SimpleNamespace(data=(vacancy,), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(jobs, "job_api", api)

    assert any(
        button.callback_data == jobs.ENTRY
        for row in get_main_menu_keyboard("uk").inline_keyboard for button in row
    )
    await tap(picker, jobs.ENTRY)
    await tap(picker, action(picker, "job-find"))
    await tap(picker, action(picker, "job-office"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    await rental.rental_location_query(message(content="Сантехнік"), picker.state, picker.bot, object())
    assert api.await_args.kwargs["method"] == "search_job_vacancies"
    assert api.await_args.kwargs["country_id"] == UUID(int=1)
    assert api.await_args.kwargs["city_id"] == UUID(int=2)
    assert api.await_args.kwargs["title_query"] == "Сантехнік"
    assert "profession_text" not in api.await_args.kwargs
    await tap(picker, action(picker, "job-open-0"))
    assert "Робота в Лісабоні" in picker.draw.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_long_description_and_visible_vacancy_prompts(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=103)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    await tap(picker, action(picker, "job-remote"))

    async def enter(value, message_id):
        source = message(content=value).model_copy(update={"message_id": message_id})
        await rental.rental_location_query(source, picker.state, picker.bot, object())

    await enter("Майстер", 100)
    await enter("А" * 4001, 101)
    assert picker.state.data[rental.FORM]["step"] == "job_description"
    assert "4000" in picker.bot.send_message.await_args.args[1]
    assert all(call.kwargs["message_id"] != 101 for call in picker.bot.delete_message.await_args_list)

    description = "А" * 3995 + "фініш"
    assert len(description) == 4000
    await enter(description, 102)
    assert picker.state.data[rental.FORM]["step"] == "job_salary"
    assert "зарплату" in picker.bot.send_message.await_args.args[1].lower()

    await tap(picker, action(picker, "job-salary-skip"))
    await enter("Пн–Пт", 103)
    sent_before_review = picker.bot.send_message.await_count
    await enter("0", 104)
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    messages = [call.args[1] for call in picker.bot.send_message.await_args_list[sent_before_review:]]
    assert len(messages) == 2 and all(len(part) <= 4000 for part in messages)
    assert description in "".join(messages)
    await tap(picker, action(picker, "job-save"))
    assert api.await_args.kwargs["description"] == description


@pytest.mark.asyncio
async def test_publication_requires_review_and_stale_callback_cannot_resubmit(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=102)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    await tap(picker, action(picker, "job-office"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    for value in ("Майстер із ремонту кавомашин", "Вимоги й обов’язки"):
        await rental.rental_location_query(message(content=value), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "job_salary"
    await tap(picker, action(picker, "job-salary-skip"))
    await rental.rental_location_query(message(content="Пн–Пт, 09:00–18:00"), picker.state, picker.bot, object())
    assert jobs.accept_text(picker.state.data[rental.FORM], "-1") is None
    await rental.rental_location_query(message(content="0"), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    api.assert_not_awaited()
    save = action(picker, "job-save")
    await tap(picker, save)
    await tap(picker, save)
    assert picker.state.data[rental.FORM]["step"] == "job_done"
    assert api.await_count == 1
    assert api.await_args.kwargs["method"] == "publish_job_vacancy"
    params = api.await_args.kwargs
    assert params["title"] == "Майстер із ремонту кавомашин"
    assert params["description"] == "Вимоги й обов’язки"
    assert params["salary_text"] is None
    assert params["work_schedule"] == "Пн–Пт, 09:00–18:00" and params["experience_years"] == 0
    assert "profession_text" not in params and "profession_id" not in params


@pytest.mark.asyncio
async def test_owned_vacancy_has_separate_card_and_explicit_withdrawal(picker, monkeypatch):
    item = {
        "id": str(UUID(int=102)), "row_version": 3,
        "title": "Сантехнік", "description": "Робота в Лісабоні",
        "country_id": str(UUID(int=1)), "country_name": "Португалія",
        "city_id": str(UUID(int=2)), "city_name": "Лісабон",
        "profession_id": str(Choice.id), "profession_name": Choice.name,
    }
    page = SimpleNamespace(
        data=(SimpleNamespace(model_dump=lambda **_: item),), meta=SimpleNamespace(next_cursor=None),
    )
    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    api = AsyncMock(side_effect=[page, SimpleNamespace(id=UUID(int=102)), empty])
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, jobs.ENTRY)
    await tap(picker, action(picker, "job-mine"))
    form = picker.state.data[rental.FORM]
    card_id, = form["owned_card_message_ids"]
    assert card_id != form["menu"]
    open_card = action(picker, "owned-open-0")
    denied = await tap(picker, open_card)
    assert denied.answer.await_args.kwargs["show_alert"] is True
    await tap(picker, open_card, message_id=card_id)
    await tap(picker, action(picker, "job-withdraw"))
    assert api.await_count == 1
    confirm = action(picker, "job-withdraw-confirm")
    await tap(picker, confirm)
    await tap(picker, confirm)
    assert api.await_count == 3
    request = api.await_args_list[1].kwargs
    assert request["method"] == "change_my_job_vacancy"
    assert request["vacancy_id"] == UUID(int=102)
    assert request["expected_row_version"] == 3
    assert request["fields"] is None
    assert picker.state.data[rental.FORM]["owned_items"] == []


@pytest.mark.asyncio
async def test_owner_can_clear_salary_and_keep_schedule_and_experience(picker, monkeypatch):
    item = {
        "id": str(UUID(int=102)), "row_version": 3, "work_mode": "remote",
        "title": "Вакансія", "description": "Вимоги й обов’язки",
        "country_id": None, "city_id": None, "profession_id": None, "profession_text": None,
        "salary_text": "1500 EUR/місяць", "work_schedule": "Пн–Пт", "experience_years": 2,
    }
    page = SimpleNamespace(
        data=(SimpleNamespace(model_dump=lambda **_: item),), meta=SimpleNamespace(next_cursor=None),
    )
    api = AsyncMock(side_effect=[page, SimpleNamespace(id=UUID(int=102)), page])
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, jobs.ENTRY)
    await tap(picker, action(picker, "job-mine"))
    card_id, = picker.state.data[rental.FORM]["owned_card_message_ids"]
    await tap(picker, action(picker, "owned-open-0"), message_id=card_id)

    for command in ("job-edit", "job-edit-salary", "job-salary-skip", "job-edit-review", "job-edit-confirm"):
        await tap(picker, action(picker, command))
    request = api.await_args_list[1].kwargs
    assert request["method"] == "change_my_job_vacancy"
    assert request["expected_row_version"] == 3
    assert request["fields"]["salary_text"] is None
    assert request["fields"]["work_schedule"] == "Пн–Пт" and request["fields"]["experience_years"] == 2


@pytest.mark.asyncio
async def test_review_edits_one_field_then_returns_to_confirmation(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=102)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    await tap(picker, action(picker, "job-remote"))
    for value in ("Майстер", "Вимоги й обов’язки", "1500 EUR/місяць", "Пн–Пт", "0"):
        await rental.rental_location_query(message(content=value), picker.state, picker.bot, object())

    assert picker.state.data[rental.FORM]["step"] == "job_review"
    stale_submit = action(picker, "job-save")
    await tap(picker, action(picker, "job-review-edit"))
    await tap(picker, action(picker, "job-review-job_title"))
    assert "Майстер" in picker.draw.await_args.kwargs["text"]
    await rental.rental_location_query(message(content="Майстер з ремонту"), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "job_review"

    await tap(picker, action(picker, "job-review-edit"))
    await tap(picker, action(picker, "job-review-job_schedule"))
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    assert picker.state.data[rental.FORM]["job_publication"]["work_schedule"] == "Пн–Пт"

    await tap(picker, action(picker, "job-review-edit"))
    await tap(picker, action(picker, "job-review-job_salary"))
    await tap(picker, action(picker, "job-salary-skip"))
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    assert picker.state.data[rental.FORM]["return_to_review"] is False

    await tap(picker, stale_submit)
    api.assert_not_awaited()
    await tap(picker, action(picker, "job-save"))
    api.assert_awaited_once()
    sent = api.await_args.kwargs
    assert sent["title"] == "Майстер з ремонту"
    assert sent["salary_text"] is None and sent["experience_years"] == 0
    assert sent["description"] == "Вимоги й обов’язки" and sent["work_schedule"] == "Пн–Пт"
