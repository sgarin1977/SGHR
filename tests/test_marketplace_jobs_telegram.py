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
@pytest.mark.parametrize("edit_schedule", [False, True])
async def test_publication_can_skip_optional_fields_and_review(picker, monkeypatch, edit_schedule):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=102)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    for command in ("job-remote", "job-remote-any"):
        await tap(picker, action(picker, command))
    for value in ("Електрик", "Вимоги й обов’язки"):
        await rental.rental_location_query(message(content=value), picker.state, picker.bot, object())

    markup = picker.bot.send_message.await_args.kwargs["reply_markup"]
    skip = action(picker, "job-details-skip")
    assert any(button.callback_data == skip for row in markup.inline_keyboard for button in row)
    await tap(picker, skip)
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    api.assert_not_awaited()
    await tap(picker, action(picker, "back"))
    assert picker.state.data[rental.FORM]["step"] == "job_salary"
    await tap(picker, action(picker, "job-details-skip"))

    if edit_schedule:
        await tap(picker, action(picker, "job-review-edit"))
        await tap(picker, action(picker, "job-review-job_schedule"))
        await tap(picker, action(picker, "job-schedule-choice-part_time"))
        assert picker.state.data[rental.FORM]["step"] == "job_review"

    api.assert_not_awaited()
    await tap(picker, action(picker, "job-save"))
    api.assert_awaited_once()
    sent = api.await_args.kwargs
    assert picker.state.data[rental.FORM]["step"] == "job_done"
    assert sent["method"] == "publish_job_vacancy"
    assert sent["title"] == "Електрик" and sent["description"] == "Вимоги й обов’язки"
    assert sent.get("salary_text") is None and sent.get("experience_years") is None
    assert sent.get("work_schedule") is None
    assert sent.get("work_schedule_code") == ("part_time" if edit_schedule else None)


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
        {
            "title": "Сантехнік", "description": "Робота в Лісабоні",
            "work_mode": "office", "country_name": "Португалія", "city_name": "Лісабон",
            "company_name": "Casa Norte",
            "salary_text": "1500 EUR/місяць", "experience_years": 0, "created_at": "2026-12-14T12:00:00Z",
        },
        {"title": "Майстер", "description": "Ремонт котлів", "salary_text": "300 USD"},
    ]
    vacancies = tuple(SimpleNamespace(model_dump=lambda item=item, **_: item) for item in items)
    api = AsyncMock(return_value=SimpleNamespace(data=vacancies, meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(jobs, "job_api", api)

    assert any(
        button.callback_data == "M_FIND_JOBS"
        for row in get_main_menu_keyboard("uk").inline_keyboard for button in row
    )
    await tap(picker, "M_FIND_JOBS")
    assert picker.state.data[rental.FORM]["step"] == "job_results"
    assert api.await_args.kwargs["work_mode"] == "all"
    assert "country_id" not in api.await_args.kwargs and "city_id" not in api.await_args.kwargs
    picker.load.assert_not_awaited()
    await tap(picker, action(picker, "search-place"))
    await tap(picker, action(picker, "pick-0"))
    await tap(picker, action(picker, "pick-0"))
    assert picker.state.data[rental.FORM]["step"] == "job_results"
    assert api.await_args.kwargs["role_query"] is None
    assert api.await_args.kwargs["language"] == "uk"
    header, first, second, controls = picker.bot.send_message.await_args_list[-4:]
    assert "Portugal · Lisbon" in header.args[1] and "На цій сторінці: 2" in header.args[1]
    assert "Сантехнік" in first.args[1] and "Зарплата: 1500 EUR" in first.args[1]
    assert "Португалія · Лісабон" in first.args[1]
    assert "Опис\nРобота в Лісабоні" in first.args[1]
    assert "1500 EUR/місяць" in first.args[1] and "Без досвіду" in first.args[1]
    assert "Casa Norte" in first.args[1] and "Casa Norte" not in second.args[1]
    assert "Опубліковано · 14.12.2026" in first.args[1]
    assert "Зарплата: Не вказано" in second.args[1] and "300 USD" not in second.args[1]
    assert "Майстер" in second.args[1] and "Робота в Лісабоні" not in second.args[1]
    assert first.kwargs["parse_mode"] is None
    assert first.kwargs["reply_markup"].inline_keyboard[0][0].text == "Відкрити вакансію"
    filters = [button.callback_data for row in header.kwargs["reply_markup"].inline_keyboard for button in row]
    assert filters == [action(picker, name) for name in ("job-filter-title", "search-place", "job-filters")]
    assert controls.args[1] == "Навігація"
    assert [
        button.callback_data for row in controls.kwargs["reply_markup"].inline_keyboard for button in row
    ] == ["GLOBAL_MAIN_MENU"]
    nav_id = picker.state.data["last_menu_message_id"]
    denied = await tap(picker, filters[0], message_id=nav_id)
    assert denied.answer.await_args.kwargs["show_alert"] is True
    header_id = picker.state.data[rental.FORM]["result_header_message_id"]
    await tap(picker, filters[0], message_id=header_id)
    assert picker.state.data[rental.FORM]["step"] == "job_search_title"
    await rental.rental_location_query(message(content="Сантехнік"), picker.state, picker.bot, object())
    assert api.await_args.kwargs["method"] == "search_job_vacancies"
    assert api.await_args.kwargs["country_id"] == UUID(int=1)
    assert api.await_args.kwargs["city_id"] == UUID(int=2)
    assert api.await_args.kwargs["role_query"] == "Сантехнік"
    assert "profession_text" not in api.await_args.kwargs
    await tap(picker, action(picker, "job-any"))
    assert api.await_args.kwargs["role_query"] is None
    first_id, second_id = picker.state.data[rental.FORM]["result_card_message_ids"]
    header_id = picker.state.data[rental.FORM]["result_header_message_id"]
    open_first = action(picker, "job-open-0")
    denied = await tap(picker, open_first, message_id=second_id)
    assert denied.answer.await_args.kwargs["show_alert"] is True
    await tap(picker, open_first, message_id=first_id)
    detail = picker.tracked.await_args.kwargs["text"]
    assert "Робота в Лісабоні" in detail and "Португалія · Лісабон" in detail
    for card_id in (header_id, first_id, second_id):
        picker.bot.delete_message.assert_any_await(chat_id=42, message_id=card_id)


@pytest.mark.asyncio
async def test_long_description_and_visible_vacancy_prompts(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=103)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    await tap(picker, action(picker, "job-remote"))
    await tap(picker, action(picker, "job-remote-any"))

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
    await enter("300 USD", 105)
    assert picker.state.data[rental.FORM]["step"] == "job_salary"
    assert "валютою та періодом" in picker.bot.send_message.await_args.args[1]
    api.assert_not_awaited()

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
    await tap(picker, action(picker, "job-schedule-choice-full_time"))
    assert jobs.accept_text(picker.state.data[rental.FORM], "-1") is None
    await tap(picker, action(picker, "job-experience-none"))
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    await tap(picker, action(picker, "job-review-job_company_name"))
    assert jobs.accept_text(picker.state.data[rental.FORM], "First\nSecond") is None
    await rental.rental_location_query(message(content="  Casa Norte  "), picker.state, picker.bot, object())
    assert picker.state.data[rental.FORM]["step"] == "job_review"
    assert "Casa Norte" in picker.bot.send_message.await_args.args[1]
    api.assert_not_awaited()
    save = action(picker, "job-save")
    await tap(picker, save)
    await tap(picker, save)
    assert picker.state.data[rental.FORM]["step"] == "job_done"
    assert api.await_count == 1
    assert api.await_args.kwargs["method"] == "publish_job_vacancy"
    params = api.await_args.kwargs
    assert params["title"] == "Майстер із ремонту кавомашин"
    assert params["company_name"] == "Casa Norte"
    assert params["description"] == "Вимоги й обов’язки"
    assert params["salary_text"] is None
    assert params["work_schedule_code"] == "full_time" and params["work_schedule"] is None
    assert params["experience_years"] == 0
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
@pytest.mark.parametrize("new_mode", ["office", "remote", "hybrid"])
async def test_review_can_change_work_mode_and_location_without_losing_details(picker, monkeypatch, new_mode):
    api = AsyncMock(return_value=SimpleNamespace(id=UUID(int=102)))
    monkeypatch.setattr(jobs, "job_api", api)
    await open_vacancy_publication(picker, api)
    initial_mode = "office" if new_mode == "remote" else "remote"
    await tap(picker, action(picker, f"job-{initial_mode}"))
    if initial_mode == "remote":
        await tap(picker, action(picker, "job-remote-any"))
    else:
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
    if new_mode == "remote":
        await tap(picker, action(picker, "job-remote-any"))
    else:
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
    if new_mode != "remote":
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
    await tap(picker, action(picker, "job-remote-any"))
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

# MARKETPLACE_VACANCY_ROLE_QUERY_V1


@pytest.mark.asyncio
async def test_hybrid_filter_keeps_city_and_shows_the_mode_on_cards(picker, monkeypatch):
    item = {
        "title": "Електрик", "description": "Частину тижня на об’єкті",
        "work_mode": "hybrid", "country_name": "Португалія", "city_name": "Лісабон",
    }
    api = AsyncMock(return_value=SimpleNamespace(
        data=(SimpleNamespace(model_dump=lambda **_: item),), meta=SimpleNamespace(next_cursor=None),
    ))
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, "M_FIND_JOBS")
    for command in ("search-place", "pick-0", "pick-0", "job-filters", "job-filter-mode"):
        await tap(picker, action(picker, command))
    assert "частину днів на місці" in picker.draw.await_args.kwargs["text"]
    await tap(picker, action(picker, "job-search-mode-hybrid"))

    query = api.await_args.kwargs
    assert query["work_mode"] == "hybrid"
    assert query["country_id"] == UUID(int=1) and query["city_id"] == UUID(int=2)
    place = "Гібрид · Португалія · Лісабон"
    assert place in picker.bot.send_message.await_args_list[-2].args[1]
    card_id, = picker.state.data[rental.FORM]["result_card_message_ids"]
    await tap(picker, action(picker, "job-open-0"), message_id=card_id)
    assert place in picker.tracked.await_args.kwargs["text"]
    await tap(picker, action(picker, "back"))
    assert api.await_args.kwargs["work_mode"] == "hybrid"
    assert api.await_args.kwargs["city_id"] == UUID(int=2)

# MARKETPLACE_JOB_HYBRID_TELEGRAM_V1


@pytest.mark.asyncio
async def test_remote_candidate_filter_uses_only_candidate_country(picker, monkeypatch):
    empty = SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None))
    api = AsyncMock(return_value=empty)
    monkeypatch.setattr(jobs, "job_api", api)

    await tap(picker, "M_FIND_JOBS")
    for command in ("search-place", "pick-0", "pick-0", "job-filters", "job-filter-mode", "job-search-mode-remote"):
        await tap(picker, action(picker, command))
    assert "candidate_country_id" not in api.await_args.kwargs

    candidate = {"id": str(UUID(int=3)), "name": "Іспанія"}
    picker.load.side_effect = None
    picker.load.return_value = SimpleNamespace(
        data=(SimpleNamespace(model_dump=lambda **_: candidate),), meta=empty.meta,
    )
    for command in ("job-candidate-country", "pick-0"):
        await tap(picker, action(picker, command))
    query = api.await_args.kwargs
    assert query["candidate_country_id"] == UUID(int=3)
    assert "country_id" not in query and "city_id" not in query
    assert picker.load.await_args.kwargs["country_id"] is None
    assert picker.state.data[rental.FORM]["city"]["id"] == str(UUID(int=2))
    assert "Країна кандидата · Іспанія" in picker.draw.await_args.kwargs["text"]

    await tap(picker, "M_FIND_JOBS")
    assert api.await_args.kwargs["candidate_country_id"] == UUID(int=3)
    for command in ("job-candidate-country", "job-candidate-clear", "job-filters", "job-filter-mode", "job-search-mode-on_site"):
        await tap(picker, action(picker, command))
    assert api.await_args.kwargs["city_id"] == UUID(int=2)
    assert "candidate_country_id" not in api.await_args.kwargs

    for command in ("job-filters", "job-filter-mode", "job-search-mode-all"):
        await tap(picker, action(picker, command))
    query = api.await_args.kwargs
    assert query["work_mode"] == "all"
    assert (query["country_id"], query["city_id"]) == (UUID(int=1), UUID(int=2))
    assert "candidate_country_id" not in query


@pytest.mark.asyncio
async def test_owner_can_set_remote_country_before_confirming_edit(picker, monkeypatch):
    item = {
        "id": str(UUID(int=102)), "row_version": 3, "work_mode": "remote",
        "title": "Вакансія", "description": "Вимоги й обов’язки",
        "country_id": None, "city_id": None, "remote_scope": None,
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

    for command in ("job-edit", "job-edit-place", "job-remote-country", "pick-0", "job-edit-review"):
        await tap(picker, action(picker, command))
    api.assert_awaited_once()
    await tap(picker, action(picker, "job-edit-confirm"))
    request = api.await_args_list[1].kwargs
    assert request["method"] == "change_my_job_vacancy"
    assert request["fields"]["remote_scope"] == "country"
    assert request["fields"]["remote_country_id"] == str(UUID(int=1))
    assert request["fields"]["city_id"] is None
    assert request["expected_row_version"] == 3


@pytest.mark.parametrize(("scope", "country", "label"), [
    ("country", "Португалія", "Лише з країни Португалія"),
    ("any_country", None, "З будь-якої країни"),
    (None, None, "Географію доступності не вказано"),
])
def test_remote_card_distinguishes_eligibility(scope, country, label):
    item = {"work_mode": "remote", "remote_scope": scope, "remote_country_name": country}
    assert jobs.job_card_place(item, {"direct_search": True, "language": "uk"}) == f"Дистанційно · {label}"

# MARKETPLACE_JOB_REMOTE_GEOGRAPHY_TELEGRAM_V1


@pytest.mark.parametrize("salary", [
    "1500 EUR на місяць", "1 500,50 EUR / місяць", "EUR 1500 per month",
    "1500–2000 EUR/month", "80 EUR за годину", "€80 / day",
])
def test_explicit_vacancy_pay_period_is_supported(salary):
    assert jobs.salary_has_terms(salary)

# MARKETPLACE_JOB_SALARY_AND_DATE_V1

# MARKETPLACE_JOB_COMPANY_V1

@pytest.mark.asyncio
async def test_schedule_filter_preserves_vacancy_search_context(picker, monkeypatch):
    vacancy = {
        "id": str(UUID(int=102)), "title": "Електрик", "description": "Робота на об’єкті",
        "work_mode": "hybrid", "country_name": "Португалія", "city_name": "Лісабон",
        "work_schedule": "Нічна зміна",
    }

    async def search(**query):
        assert query["method"] == "search_job_vacancies"
        return SimpleNamespace(
            data=(SimpleNamespace(model_dump=lambda **_: vacancy),),
            meta=SimpleNamespace(next_cursor=None if query["cursor"] else "MQ"),
        )

    api = AsyncMock(side_effect=search)
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, "M_FIND_JOBS")
    await rental.rental_location_query(message(content="Електрик"), picker.state, picker.bot, object())
    for command in ("search-place", "pick-0", "pick-0", "job-filters", "job-filter-mode", "job-search-mode-hybrid"):
        await tap(picker, action(picker, command))
    await tap(picker, action(picker, "next"))
    assert api.await_args.kwargs["cursor"] == "MQ"
    menu_id = picker.state.data["last_menu_message_id"]
    await tap(picker, action(picker, "job-filters"))
    assert picker.state.data[rental.FORM]["step"] == "job_search_filters"
    updated_menu = picker.tracked.await_args.kwargs
    assert updated_menu["menu_message_id"] == menu_id
    menu = updated_menu["reply_markup"]
    assert [row[0].callback_data.split(":")[-1] for row in menu.inline_keyboard[:2]] == [
        "job-filter-mode", "job-filter-schedule",
    ]
    await tap(picker, action(picker, "job-filter-schedule"))
    await tap(picker, action(picker, "back"))
    await tap(picker, action(picker, "back"))
    assert api.await_args.kwargs["cursor"] == "MQ"

    for command in ("job-filters", "job-filter-schedule"):
        await tap(picker, action(picker, command))
    await tap(picker, action(picker, "job-schedule-choice-full_time"))
    query = api.await_args.kwargs
    assert query["work_schedule_code"] == "full_time"
    assert query["role_query"] == "Електрик" and query["work_mode"] == "hybrid"
    assert query["country_id"] == UUID(int=1) and query["city_id"] == UUID(int=2)
    assert query["cursor"] is None
    assert "Графік роботи: Повний день" in picker.bot.send_message.await_args_list[-3].args[1]

    await tap(picker, action(picker, "next"))
    card_id, = picker.state.data[rental.FORM]["result_card_message_ids"]
    await tap(picker, action(picker, "job-open-0"), message_id=card_id)
    await tap(picker, action(picker, "back"))
    assert api.await_args.kwargs["work_schedule_code"] == "full_time"
    assert api.await_args.kwargs["cursor"] == "MQ"
    await tap(picker, "M_FIND_JOBS")
    assert api.await_args.kwargs["work_schedule_code"] == "full_time"
    assert api.await_args.kwargs["cursor"] == "MQ"

    for command in ("job-filters", "job-filter-schedule", "job-clear-schedule"):
        await tap(picker, action(picker, command))
    query = api.await_args.kwargs
    assert "work_schedule_code" not in query and "schedule_query" not in query and query["cursor"] is None
    assert query["role_query"] == "Електрик" and query["work_mode"] == "hybrid"
    assert query["country_id"] == UUID(int=1) and query["city_id"] == UUID(int=2)

# MARKETPLACE_JOB_SCHEDULE_TELEGRAM_V1

@pytest.mark.asyncio
async def test_salary_filter_is_independent_of_schedule_and_location(picker, monkeypatch):
    api = AsyncMock(return_value=SimpleNamespace(data=(), meta=SimpleNamespace(next_cursor=None)))
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, "M_FIND_JOBS")
    await rental.rental_location_query(message(content="Електрик"), picker.state, picker.bot, object())
    for command in ("search-place", "pick-0", "pick-0", "job-filters", "job-filter-mode", "job-search-mode-hybrid"):
        await tap(picker, action(picker, command))
    for command in ("job-filters", "job-filter-schedule"):
        await tap(picker, action(picker, command))
    await tap(picker, action(picker, "job-schedule-choice-full_time"))
    for command in ("job-filters", "job-filter-salary"):
        await tap(picker, action(picker, command))

    calls_before = api.await_count
    await rental.rental_location_query(message(content="1500"), picker.state, picker.bot, object())
    assert api.await_count == calls_before
    assert picker.state.data[rental.FORM]["step"] == "job_search_salary"
    await rental.rental_location_query(message(content="1 500,50 EUR / місяць"), picker.state, picker.bot, object())
    await tap(picker, "M_FIND_JOBS")
    query = api.await_args.kwargs
    assert query["min_salary"] == "1500.50"
    assert query["salary_currency"] == "EUR" and query["salary_period"] == "month"
    assert query["work_mode"] == "hybrid" and query["role_query"] == "Електрик"
    assert query["country_id"] == UUID(int=1) and query["city_id"] == UUID(int=2)
    assert query["work_schedule_code"] == "full_time" and query["cursor"] is None
    assert "Від 1500.50 EUR / місяць" in picker.draw.await_args.kwargs["text"]

    for command in ("job-filters", "job-filter-salary", "job-clear-salary"):
        await tap(picker, action(picker, command))
    query = api.await_args.kwargs
    assert not {"min_salary", "salary_currency", "salary_period"}.intersection(query)
    assert query["work_mode"] == "hybrid" and query["role_query"] == "Електрик"
    assert query["country_id"] == UUID(int=1) and query["city_id"] == UUID(int=2)
    assert query["work_schedule_code"] == "full_time" and query["cursor"] is None

# MARKETPLACE_JOB_SALARY_FILTER_TELEGRAM_V1

@pytest.mark.asyncio
async def test_owner_selects_schedule_and_reviews_before_saving(picker, monkeypatch):
    vacancy_id = UUID(int=102)
    item = {
        "id": str(vacancy_id), "row_version": 3, "work_mode": "remote",
        "title": "Вакансія", "description": "Вимоги й обов’язки",
        "work_schedule": "Пн–Пт", "work_schedule_code": None,
    }
    page = SimpleNamespace(
        data=(SimpleNamespace(model_dump=lambda **_: item),), meta=SimpleNamespace(next_cursor=None),
    )
    api = AsyncMock(side_effect=[page, SimpleNamespace(id=vacancy_id), page])
    monkeypatch.setattr(jobs, "job_api", api)
    await tap(picker, jobs.ENTRY)
    await tap(picker, action(picker, "job-mine"))
    card_id, = picker.state.data[rental.FORM]["owned_card_message_ids"]
    await tap(picker, action(picker, "owned-open-0"), message_id=card_id)

    for command in ("job-edit", "job-edit-schedule", "job-schedule-choice-part_time", "job-edit-review"):
        await tap(picker, action(picker, command))
    assert picker.state.data[rental.FORM]["step"] == "job_owned_review"
    assert "Графік роботи: Неповний день" in picker.draw.await_args.kwargs["text"]
    assert api.await_count == 1
    await tap(picker, action(picker, "job-edit-confirm"))
    request = api.await_args_list[1].kwargs
    assert request["method"] == "change_my_job_vacancy"
    assert request["expected_row_version"] == 3
    assert request["fields"]["work_schedule_code"] == "part_time"
    assert request["fields"]["work_schedule"] is None

# MARKETPLACE_JOB_SCHEDULE_CHOICE_TELEGRAM_V1

# MARKETPLACE_SEARCH_RESULTS_HEADER_V1
