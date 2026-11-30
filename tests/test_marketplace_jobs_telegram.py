"""Telegram vacancy flows with the existing marketplace selector."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from handlers import marketplace_job_application_ui as applications
from handlers import marketplace_jobs as jobs
from handlers import marketplace_rental as rental
from handlers.start import get_main_menu_keyboard
from test_marketplace_rental_telegram import action, message, picker, tap


async def open_vacancy_publication(picker, api):
    await tap(picker, jobs.ENTRY)
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in markup.inline_keyboard[:2]] == ["Шукаю роботу", "Наймаю працівників"]
    assert len(markup.inline_keyboard) == 3
    await tap(picker, action(picker, "job-hire"))
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in markup.inline_keyboard[:3]] == [
        rental.t("jobs_app_incoming", "uk"), rental.t("post_vacancy", "uk"), rental.t("jobs_my_vacancies_btn", "uk"),
    ]
    publish = markup.inline_keyboard[1][0]
    assert publish.text == rental.t("post_vacancy", "uk")
    assert publish.callback_data == action(picker, "job-publish")
    await tap(picker, publish.callback_data)
    assert picker.state.data[rental.FORM]["step"] == "job_mode"
    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_back_from_publication_returns_to_its_entry(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "job_employer"
    await tap(picker, action(picker, "job-mine"))
    await tap(picker, action(picker, "job-publish"))
    assert picker.state.data[rental.FORM]["step"] == "job_mode"
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "job_mine"
    assert api.await_args.kwargs["method"] == "my_job_vacancies"


@pytest.mark.asyncio
@pytest.mark.parametrize(("entry", "role"), [("job-app-sent", "applicant"), ("job-app-incoming", "employer")])
async def test_jobs_home_opens_application_lists_directly(picker, monkeypatch, entry, role):
    api = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(applications, "job_api", api)
    await tap(picker, jobs.ENTRY)
    await tap(picker, action(picker, "job-seek" if role == "applicant" else "job-hire"))
    origin = picker.state.data[rental.FORM]["step"]
    markup = picker.draw.await_args.kwargs["reply_markup"]
    value = action(picker, entry)
    assert any(button.callback_data == value for row in markup.inline_keyboard for button in row)
    await tap(picker, value)
    assert picker.state.data[rental.FORM]["step"] == applications.LIST
    assert api.await_args.kwargs["role"] == role
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == origin
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "home"


@pytest.mark.asyncio
async def test_job_search_can_show_results_without_typing(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, jobs.ENTRY)
    await tap(picker, action(picker, "job-seek"))
    assert picker.state.data[rental.FORM]["step"] == "job_seeker"
    api.assert_not_awaited()
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert [row[0].text for row in markup.inline_keyboard[:2]] == [
        rental.t("jobs_search_work", "uk"), rental.t("jobs_my_applications_btn", "uk"),
    ]
    await tap(picker, action(picker, "job-find"))
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert all(button.text != rental.t("jobs_my_applications_btn", "uk")
               for row in markup.inline_keyboard for button in row)
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "job_seeker"
    for command in ("job-find", "job-remote"):
        await tap(picker, action(picker, command))
    assert picker.state.data[rental.FORM]["step"] == "job_results"
    assert api.await_args.kwargs["title_query"] is None
    assert api.await_args.kwargs["work_mode"] == "remote"
    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert any(button.text == rental.t("jobs_change_search", "uk") for row in markup.inline_keyboard for button in row)


class Choice:
    id = UUID(int=101)
    name = "Сантехнік"

    def model_dump(self, *, mode):
        return {"id": str(self.id), "name": self.name}


@pytest.mark.asyncio
async def test_search_uses_the_vacancy_title(picker, monkeypatch):
    items = [
        {"title": "Сантехнік", "description": "Робота в Лісабоні", "salary_text": "1500 EUR"},
        {"title": "Майстер", "description": "Ремонт котлів"},
    ]
    vacancies = tuple(SimpleNamespace(model_dump=lambda item=item, **_: item) for item in items)
    api = AsyncMock(return_value=SimpleNamespace(data=vacancies, meta=SimpleNamespace(next_cursor=None)))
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
    assert picker.state.data[rental.FORM]["step"] == "job_results"
    assert api.await_args.kwargs["title_query"] is None
    first, second, controls = picker.bot.send_message.await_args_list[-3:]
    assert "Сантехнік" in first.args[1] and "Зарплата: 1500 EUR" in first.args[1]
    assert "Опис\nРобота в Лісабоні" in first.args[1]
    assert "Майстер" in second.args[1] and "Робота в Лісабоні" not in second.args[1]
    assert first.kwargs["parse_mode"] is None
    assert first.kwargs["reply_markup"].inline_keyboard[0][0].text == "Відкрити вакансію"
    assert "Знайдені вакансії" in controls.args[1] and "Сантехнік" not in controls.args[1]
    await tap(picker, action(picker, "job-filter-title"))
    await rental.rental_location_query(message(content="Сантехнік"), picker.state, picker.bot, object())
    assert api.await_args.kwargs["method"] == "search_job_vacancies"
    assert api.await_args.kwargs["country_id"] == UUID(int=1)
    assert api.await_args.kwargs["city_id"] == UUID(int=2)
    assert api.await_args.kwargs["title_query"] == "Сантехнік"
    assert "profession_text" not in api.await_args.kwargs
    await tap(picker, action(picker, "job-any"))
    assert api.await_args.kwargs["title_query"] is None
    first_id, second_id = picker.state.data[rental.FORM]["result_card_message_ids"]
    open_first = action(picker, "job-open-0")
    denied = await tap(picker, open_first, message_id=second_id)
    assert denied.answer.await_args.kwargs["show_alert"] is True
    await tap(picker, open_first, message_id=first_id)
    assert "Робота в Лісабоні" in picker.tracked.await_args.kwargs["text"]
    for card_id in (first_id, second_id):
        picker.bot.delete_message.assert_any_await(chat_id=42, message_id=card_id)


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
    await tap(picker, action(picker, "job-experience-none"))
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
@pytest.mark.parametrize("new_mode", ["office", "remote"])
async def test_review_can_change_work_mode_and_location_without_losing_details(picker, monkeypatch, new_mode):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=102)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    initial_mode = "remote" if new_mode == "office" else "office"
    await tap(picker, action(picker, f"job-{initial_mode}"))
    if initial_mode == "office":
        for _ in range(2):
            await tap(picker, action(picker, "pick-0"))
    for value in ("Бухгалтер", "Вимоги й обов’язки", "1500 EUR на місяць", "Пн–Пт", "0"):
        await rental.rental_location_query(message(content=value), picker.state, picker.bot, object())

    original = picker.state.data[rental.FORM]
    assert original["step"] == "job_review"
    api.assert_not_awaited()
    for command in ("job-review-edit", "job-review-location", "back"):
        await tap(picker, action(picker, command))
    restored = picker.state.data[rental.FORM]
    assert restored["step"] == "job_review"
    for field in ("job_work_mode", "country", "city", "job_publication"):
        assert restored[field] == original[field]

    for command in ("job-review-edit", "job-review-location", f"job-{new_mode}"):
        await tap(picker, action(picker, command))
    if new_mode == "office":
        for _ in range(2):
            await tap(picker, action(picker, "pick-0"))
    current = picker.state.data[rental.FORM]
    assert current["step"] == "job_review"
    assert current["job_publication"] == original["job_publication"]
    assert current["job_work_mode"] == new_mode

    markup = picker.draw.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Опублікувати вакансію"
    await tap(picker, action(picker, "job-save"))
    api.assert_awaited_once()
    request = api.await_args.kwargs
    assert request["work_mode"] == new_mode and request["title"] == "Бухгалтер"
    if new_mode == "office":
        assert request["country_id"] == UUID(int=1) and request["city_id"] == UUID(int=2)
    else:
        assert "country_id" not in request and "city_id" not in request
    assert "Бухгалтер" in picker.draw.await_args.kwargs["text"]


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
