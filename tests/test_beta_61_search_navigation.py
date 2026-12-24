import ast
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from handlers import search, start


@pytest.mark.asyncio
@pytest.mark.parametrize("active_search", [True, False])
async def test_reset_starts_fresh_and_cleans_only_search_messages(monkeypatch, active_search):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    old_state = search.SpecialistSearchFSM.viewing_results if active_search else "OtherFlow:step"
    await state.set_state(old_state)
    old_data = {
        "other_operation": {"pending": True},
        "user_language": "ru", "search_text_query": "дезинсектор",
        "selected_profession_ids": ["1"], "selected_profession_names": ["Дезинсектор"],
        "category_id": "2", "location_state": "selected", "city_id": "3",
        "longitude": 30.5, "latitude": 50.5, "radius_km": 25,
        "premium_only": True, "rating_min": 4, "results_page": 3,
        "last_menu_message_id": 39, "last_search_result_message_ids": [40, 41],
        "result_specialist_ids": ["4"],
    }
    await state.set_data(old_data)
    callback = SimpleNamespace(
        bot=object(), answer=AsyncMock(),
        message=SimpleNamespace(message_id=41, chat=SimpleNamespace(id=2)),
    )
    show = AsyncMock(return_value=callback.message)
    delete, log, render = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "delete_telegram_messages", delete)
    monkeypatch.setattr(search, "log_search_filters_changed", log)
    monkeypatch.setattr(search, "render_results", render)

    await search.reset_search_filters(callback, state)

    callback.answer.assert_awaited_once()
    render.assert_not_awaited()
    if not active_search:
        assert await state.get_data() == old_data
        assert await state.get_state() == "OtherFlow:step"
        show.assert_not_awaited()
        delete.assert_not_awaited()
        log.assert_not_awaited()
        return

    assert await state.get_data() == {
        "other_operation": {"pending": True}, "user_language": "ru",
        "sort_by": "distance", "page": 0, "search_category_source": "start",
        "last_menu_message_id": 41,
    }
    assert await state.get_state() == search.SpecialistSearchFSM.entering_text_query.state
    assert show.await_args.args[1] == search.t("search_start_screen", "ru")
    delete.assert_awaited_once_with(bot=callback.bot, chat_id=2, message_ids=[39, 40])
    log.assert_awaited_once_with(callback, filter_name="reset", value="all")


@pytest.mark.parametrize(("filters", "uses_radius"), [
    ({"location_state": "without"}, False),
    ({"location_state": "city", "city_id": "with-no-coordinates"}, False),
    ({"work_format": "remote", "latitude": 0.0, "longitude": 0.0}, False),
    ({"location_state": "selected", "latitude": 0.0, "longitude": 0.0}, True),
])
def test_radius_is_shown_and_expandable_only_for_geographic_search(filters, uses_radius):
    summary = search.format_search_filters_summary(filters, "ru")
    keyboard = search.empty_results_keyboard(filters, "ru")
    callbacks = {button.callback_data for row in keyboard.inline_keyboard for button in row}
    assert ("25 km" in summary) is uses_radius
    assert ("search_empty_increase_radius" in callbacks) is uses_radius


@pytest.mark.asyncio
async def test_concurrent_start_menu_calls_reuse_one_message(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    bot = SimpleNamespace(edit_message_text=AsyncMock())

    async def send_menu(*args, **kwargs):
        await asyncio.sleep(0)
        return SimpleNamespace(message_id=44)

    message = SimpleNamespace(
        bot=bot, chat=SimpleNamespace(id=2), answer=AsyncMock(side_effect=send_menu),
    )
    monkeypatch.setattr(start, "get_main_menu_keyboard_for_user", AsyncMock(return_value=None))
    calls = await asyncio.gather(*(
        start.replace_main_menu_message(message=message, state=state, user_id=2, language="ru")
        for _ in range(2)
    ))

    assert calls == [44, 44]
    message.answer.assert_awaited_once()
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 44
    assert (await state.get_data())["last_menu_message_id"] == 44


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "message_id", "opens_search"), [
    ("M_FIND", 70, False),
    ("M_FIND", 71, True),
    ("search_start", 70, True),
])
async def test_only_current_main_menu_starts_search(monkeypatch, action, message_id, opens_search):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    old_data = {"last_menu_message_id": 71, "other_operation": True}
    await state.set_data(old_data)
    callback = SimpleNamespace(
        bot=object(), data=action, answer=AsyncMock(),
        from_user=SimpleNamespace(id=2, language_code="ru"),
        message=SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=2)),
    )

    @asynccontextmanager
    async def local_session():
        yield object()

    open_search = AsyncMock(return_value=SimpleNamespace(language="ru"))
    show = AsyncMock(return_value=callback.message)
    delete = AsyncMock()
    monkeypatch.setattr(search, "get_session", local_session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(open_search=open_search))
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "delete_telegram_messages", delete)

    await search.start_search(callback, state)

    callback.answer.assert_awaited_once()
    if opens_search:
        open_search.assert_awaited_once()
        show.assert_awaited_once()
        delete.assert_not_awaited()
        assert await state.get_state() == search.SpecialistSearchFSM.entering_text_query.state
        assert (await state.get_data())["last_menu_message_id"] == message_id
    else:
        open_search.assert_not_awaited()
        show.assert_not_awaited()
        delete.assert_awaited_once_with(bot=callback.bot, chat_id=2, message_ids=[message_id])
        assert await state.get_data() == old_data


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["empty", "results", "failed", "stale"])
async def test_callback_search_keeps_screen_until_result(monkeypatch, outcome):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    old_data = {
        "user_language": "ru", "location_state": "without",
        "last_menu_message_id": 20, "last_search_result_message_ids": [18, 19],
    }
    await state.set_data(old_data)
    message = SimpleNamespace(
        message_id=20, chat=SimpleNamespace(id=2), bot=object(),
        answer=AsyncMock(side_effect=[
            SimpleNamespace(message_id=21), SimpleNamespace(message_id=22),
            SimpleNamespace(message_id=23),
        ]),
    )
    message.edit_text = AsyncMock(return_value=message)

    class LocalCallback:
        from_user = SimpleNamespace(id=2)
        answer = AsyncMock()

    event = LocalCallback()
    event.message = message

    @asynccontextmanager
    async def local_session():
        yield object()

    delete = AsyncMock()
    result = SimpleNamespace(
        specialist=SimpleNamespace(id=1), professional_cabinet=None, distance_km=None,
    )
    filters = SimpleNamespace(
        location_state="without", has_geo=False, city_id=None,
        category_id=None, profession_id=None, sort_by="distance",
    )

    async def find(**kwargs):
        event.answer.assert_awaited_once()
        delete.assert_not_awaited()
        message.answer.assert_not_awaited()
        assert await state.get_data() == old_data
        if outcome == "failed":
            raise search.UserSearchSelectionError("Local test failure")
        if outcome == "stale":
            await state.set_state(search.SpecialistSearchFSM.entering_text_query)
        visible = [result] if outcome == "results" else []
        return SimpleNamespace(
            actor=SimpleNamespace(language="ru"), filters=filters, page=0,
            visible_results=visible, total_count=len(visible), has_next=False,
            saved_professional_cabinet_ids=(),
        )

    monkeypatch.setattr(search, "CallbackQuery", LocalCallback)
    monkeypatch.setattr(search, "get_requester_context", AsyncMock(return_value=(object(), object())))
    monkeypatch.setattr(search, "get_session", local_session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(search_results=find))
    monkeypatch.setattr(search, "delete_telegram_messages", delete)
    monkeypatch.setattr(search, "format_specialist_result", lambda *args: "Картка спеціаліста")

    await search.render_results(event=event, state=state, page=0)

    if outcome == "stale":
        message.answer.assert_not_awaited()
        message.edit_text.assert_not_awaited()
        delete.assert_not_awaited()
        assert await state.get_state() == search.SpecialistSearchFSM.entering_text_query.state
        assert await state.get_data() == old_data
    elif outcome == "failed":
        message.answer.assert_awaited_once_with(search.t("search_category_not_found", "ru"))
        delete.assert_not_awaited()
        assert await state.get_data() == old_data
    elif outcome == "empty":
        message.answer.assert_not_awaited()
        message.edit_text.assert_awaited_once()
        assert search.t("search_empty_summary", "ru") in message.edit_text.await_args.args[0]
        assert delete.await_args.kwargs["message_ids"] == [18, 19]
        assert (await state.get_data())["last_search_result_message_ids"] == [20]
    else:
        message.edit_text.assert_not_awaited()
        assert message.answer.await_count == 3
        assert delete.await_args.kwargs["message_ids"] == [18, 19, 20]
        assert (await state.get_data())["last_search_result_message_ids"] == [21, 22, 23]


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_new", "name", "language"), [
    (True, "Тестер", "ru"),
    (True, None, "uk"),
    (False, "Тестер", "ru"),
])
@pytest.mark.parametrize("test_build", ["", "test-a123"])
async def test_start_welcome_is_in_the_first_menu(monkeypatch, is_new, name, language, test_build):
    monkeypatch.setattr(start, "TELEGRAM_TEST_BUILD", test_build)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    menu_keyboard = object()
    message = SimpleNamespace(
        bot=object(), chat=SimpleNamespace(id=2), message_id=10,
        answer=AsyncMock(return_value=SimpleNamespace(message_id=11)),
        from_user=SimpleNamespace(
            id=2, language_code="en", first_name=name, last_name=None, username=None,
        ),
    )

    @asynccontextmanager
    async def local_session():
        yield object()

    register = AsyncMock(return_value=SimpleNamespace(
        registration=SimpleNamespace(is_new=is_new),
        context=SimpleNamespace(language=language),
    ))
    monkeypatch.setattr(start, "get_session", local_session)
    monkeypatch.setattr(start, "UserStartService", lambda _: SimpleNamespace(register_user=register))
    monkeypatch.setattr(start, "delete_telegram_messages", AsyncMock())
    monkeypatch.setattr(start, "get_main_menu_keyboard_for_user", AsyncMock(return_value=menu_keyboard))
    monkeypatch.setattr(search, "resume_post_auth_action", AsyncMock(return_value=False))
    restore = AsyncMock(return_value=False)
    monkeypatch.setattr(start, "restore_start_cabinet", restore)

    await start.cmd_start(message, state)
    assert restore.await_count == (0 if is_new else 1)

    if is_new:
        resolved_name = name or start.t("start_default_first_name", language)
        expected = start.t("start_welcome_new", language).format(first_name=resolved_name)
    else:
        expected = start.t("search_main_menu", language)
    if test_build:
        build_label = {"uk": "збірка", "ru": "сборка"}[language]
        expected = f"ТЕСТ · {build_label} {test_build}\n\n{expected}"
    message.answer.assert_awaited_once_with(expected, reply_markup=menu_keyboard)
    assert (await state.get_data())["last_menu_message_id"] == 11
    register.assert_awaited_once()


def test_selected_card_back_route_is_registered():
    source = Path(
        "handlers/search.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    function = next(
        node
        for node in tree.body
        if isinstance(
            node,
            ast.AsyncFunctionDef,
        )
        and node.name
        == "back_to_selected_specialist_card"
    )

    decorators = [
        ast.get_source_segment(
            source,
            decorator,
        )
        or ""
        for decorator
        in function.decorator_list
    ]

    assert len(decorators) == 1
    assert (
        "search_router.callback_query"
        in decorators[0]
    )
    assert (
        "search_result_back_to_card:"
        in decorators[0]
    )


def test_review_keyboard_uses_registered_back_route():
    source = Path(
        "handlers/search.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    keyboard = next(
        node
        for node in tree.body
        if isinstance(
            node,
            ast.FunctionDef,
        )
        and node.name
        == "public_reviews_keyboard"
    )
    block = (
        ast.get_source_segment(
            source,
            keyboard,
        )
        or ""
    )

    assert (
        "search_result_back_to_card:"
        in block
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["manual", "cancel", "city_text"])
async def test_search_can_exit_gps_prompt_without_losing_filters(monkeypatch, intent):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.choosing_filters)
    filters = {"category_id": "7", "selected_profession_ids": ["8"], "city_id": "9", "radius_km": 25}
    await state.update_data(**filters, user_language="ru", last_menu_message_id=40)
    show = AsyncMock(return_value=SimpleNamespace(message_id=41))
    render = AsyncMock(side_effect=[42, 42])
    lookup_city = AsyncMock()
    monkeypatch.setattr(search, "replace_callback_menu_message", show)
    monkeypatch.setattr(search, "edit_or_replace_tracked_menu_message", render)
    monkeypatch.setattr(search, "receive_location_query", lookup_city)
    callback = SimpleNamespace(answer=AsyncMock())
    await search.start_location_geo_search(callback, state)

    keyboard = show.await_args.kwargs["reply_markup"].keyboard
    assert keyboard[0][0].request_location is True
    assert [button.text for button in keyboard[1]] == [
        search.t("search_location_city", "ru"), search.t("cancel", "ru"),
    ]
    assert await state.get_state() == search.SpecialistSearchFSM.waiting_geo.state
    message = SimpleNamespace(location=None, text={
        "manual": keyboard[1][0].text,
        "cancel": keyboard[1][1].text,
        "city_text": "Сезимбра",
    }[intent])
    await search.receive_geo(message, state)

    data = await state.get_data()
    assert {key: data[key] for key in filters} == filters
    assert data["last_menu_message_id"] == 42
    assert isinstance(render.await_args_list[0].kwargs["reply_markup"], search.ReplyKeyboardRemove)
    expected = (
        search.SpecialistSearchFSM.choosing_filters
        if intent == "cancel" else search.SpecialistSearchFSM.entering_location_query
    )
    assert await state.get_state() == expected.state
    if intent == "city_text":
        lookup_city.assert_awaited_once_with(message, state)
        assert render.await_count == 1
        assert render.await_args.kwargs["delete_source_message"] is False
    else:
        lookup_city.assert_not_awaited()
        assert render.await_args.kwargs["menu_message_id"] == 42
        rows = render.await_args.kwargs["reply_markup"].inline_keyboard
        expected_button = "search_location_city" if intent == "cancel" else "search_filter_location"
        assert any(button.callback_data == expected_button for row in rows for button in row)


@pytest.mark.asyncio
async def test_search_does_not_replace_manual_city_after_delayed_gps(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.waiting_geo)
    await state.update_data(user_language="ru", last_menu_message_id=40)
    started, finish = asyncio.Event(), asyncio.Event()

    async def nearby_places(**kwargs):
        started.set()
        await finish.wait()
        return SimpleNamespace(actor=SimpleNamespace(language="ru"), result=())

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchLocationService", lambda _: SimpleNamespace(nearby_places=nearby_places))
    render = AsyncMock(side_effect=[41, 41])
    delete = AsyncMock()
    monkeypatch.setattr(search, "edit_or_replace_tracked_menu_message", render)
    monkeypatch.setattr(search, "delete_telegram_messages", delete)
    gps = SimpleNamespace(
        location=SimpleNamespace(latitude=38.7, longitude=-9.1),
        from_user=SimpleNamespace(id=2), chat=SimpleNamespace(id=2), bot=object(), message_id=12,
    )
    task = asyncio.create_task(search.receive_geo(gps, state))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await search.receive_geo(SimpleNamespace(location=None, text=search.t("search_location_city", "ru")), state)
    finally:
        finish.set()
        await task

    assert await state.get_state() == search.SpecialistSearchFSM.entering_location_query.state
    assert render.await_count == 2
    await search.receive_location_query(gps, state)
    assert render.await_count == 2
    assert delete.await_count == 2


@pytest.mark.asyncio
async def test_city_candidates_paginate_and_retry_keeps_specialist_filters(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.choosing_geo_place)
    places = [
        {"name": "Сезимбра", "region_name": region, "country_name": "Португалия",
         "place_type": "administrative"}
        for region in ["Сетубал", "2", "3", "4", "5"]
    ]
    await state.update_data(
        search_geo_candidates=places, user_language="ru", last_menu_message_id=40,
        city_id="madrid", selected_profession_ids=["plumber"], radius_km=25,
    )
    show = AsyncMock(side_effect=[SimpleNamespace(message_id=41), SimpleNamespace(message_id=42)])
    monkeypatch.setattr(search, "show_callback_message", show)
    callback = SimpleNamespace(answer=AsyncMock())

    def buttons(keyboard):
        return {button.callback_data: button.text for row in keyboard.inline_keyboard for button in row}

    first = buttons(search.search_geo_candidates_keyboard(places, "ru"))
    assert first["search_geo_place:0"] == "Сезимбра, Сетубал, Португалия"
    assert "search_geo_other" in first
    assert "search_geo_other" not in buttons(search.search_geo_candidates_keyboard(places[:1], "ru"))

    await search.search_geo_other_options(callback, state)
    second = buttons(show.await_args.args[2])
    assert "search_geo_place:4" in second
    assert "search_geo_other" not in second
    assert "search_geo_place:0" not in second

    await search.search_geo_retry(callback, state)
    assert show.await_args.args[1] == search.t("search_location_city_prompt", "ru")
    assert await state.get_state() == search.SpecialistSearchFSM.entering_location_query.state
    data = await state.get_data()
    assert data["last_menu_message_id"] == 42
    assert data["search_geo_candidates"] == []
    assert (data["city_id"], data["selected_profession_ids"], data["radius_km"]) == (
        "madrid", ["plumber"], 25,
    )


@pytest.mark.asyncio
async def test_radius_controls_keep_sort_and_explain_missing_center(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.update_data(
        user_language="ru", city_id="madrid", city_name="Мадрид",
        country_id="es", country_name="Испания", radius_km=25, sort_by="relevance",
    )
    show, render, log = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "render_results", render)
    monkeypatch.setattr(search, "log_search_filters_changed", log)
    callback = SimpleNamespace(data="search_radius:50", answer=AsyncMock())

    await search.choose_radius(callback, state)
    assert show.await_args.args[1] == search.t("search_radius_needs_location", "ru")
    render.assert_not_awaited()
    assert (await state.get_data())["radius_km"] == 25

    await state.update_data(latitude=40.4168, longitude=-3.7038)
    assert "Мадрид, Испания · 25 km" in search.format_search_filters_summary(await state.get_data(), "ru")
    await search.choose_radius(callback, state)
    data = await state.get_data()
    assert "Мадрид, Испания · 50 km" in search.format_search_filters_summary(data, "ru")
    assert data["sort_by"] == "relevance"

    await search.open_radius_filter(callback, state)
    country = next(
        button for row in show.await_args.args[2].inline_keyboard
        for button in row if button.callback_data == "search_radius:country"
    )
    assert country.text == "Испания целиком"
    callback.data = country.callback_data
    await search.choose_radius(callback, state)
    data = await state.get_data()
    assert data["country_wide"] is True
    assert data["sort_by"] == "relevance"
    assert "Испания целиком" in search.format_search_filters_summary(data, "ru")


@pytest.mark.asyncio
async def test_history_shows_original_phrase_separately_and_repeats_final_filters(monkeypatch):
    from uuid import uuid4

    event_id = uuid4()
    actor = SimpleNamespace(language="ru")
    snapshot = {
        "profession_name": "Сантехник", "category_name": None, "city_name": "Сезимбра",
        "country_name": "Португалия", "country_wide": False, "use_city_center": True,
        "radius_km": 25, "sort_by": "relevance",
    }
    items = [{"id": str(event_id), "filters": snapshot, "source": "сантехник в Мадриде"}]
    list_history = AsyncMock(return_value=SimpleNamespace(actor=actor, result=items))
    restore_history = AsyncMock(return_value=SimpleNamespace(actor=actor, result={
        "city_name": "Сезимбра", "radius_km": 25, "sort_by": "relevance",
    }))

    @asynccontextmanager
    async def session():
        yield object()

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.update_data(user_language="ru", radius_km=50, sort_by="distance")
    callback = SimpleNamespace(from_user=SimpleNamespace(id=2), answer=AsyncMock())
    show = AsyncMock(return_value=SimpleNamespace(message_id=41))
    render = AsyncMock()
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "render_results", render)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(
        list_history=list_history, restore_history=restore_history,
    ))

    await search.show_search_history(callback, state)
    assert "1. Сантехник · Сезимбра, Португалия · 25 km" in show.await_args.args[1]
    assert "Исходный запрос: сантехник в Мадриде" in show.await_args.args[1].splitlines()
    button = show.await_args.args[2].inline_keyboard[1][0]
    assert button.text == "Повторить поиск №1"
    callback.data = button.callback_data
    await search.repeat_search_history(callback, state)
    restore_history.assert_awaited_once_with(platform_user_id=2, event_id=event_id, fallback_language="ru")
    render.assert_awaited_once_with(event=callback, state=state, page=0)
    data = await state.get_data()
    assert (data["city_name"], data["radius_km"], data["sort_by"]) == ("Сезимбра", 25, "relevance")


@pytest.mark.asyncio
@pytest.mark.parametrize("matched", [True, False])
async def test_text_task_uses_single_choice_and_keeps_recognized_city(monkeypatch, matched):
    from uuid import uuid4

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.entering_text_query)
    await state.update_data(user_language="ru", last_menu_message_id=40, radius_km=25)
    city_id, country_id, category_id, profession_id = uuid4(), uuid4(), uuid4(), uuid4()
    actor = SimpleNamespace(language="ru")
    parsed = SimpleNamespace(
        original_query="обработка от тараканов в Сезимбре", profession_query="обработка от тараканов",
        city_id=city_id, country_id=country_id, city_name="Сезимбра", country_name="Португалия",
        latitude=38.44, longitude=-9.10, unresolved_city=None,
    )
    option = SimpleNamespace(id=profession_id, category_id=category_id, name="Дезинсектор")
    search_text = AsyncMock(return_value=SimpleNamespace(actor=actor, result=SimpleNamespace(
        parsed_query=parsed, professions=(option,) if matched else (), task_code="pest" if matched else None,
    )))
    select_profession = AsyncMock(return_value=SimpleNamespace(actor=actor, result=SimpleNamespace(
        profession_id=profession_id, category_id=category_id, profession_name="Дезинсектор",
    )))
    select_category = AsyncMock(return_value=SimpleNamespace(actor=actor, result=SimpleNamespace(
        category_id=category_id, category_name="Побутові послуги",
    )))

    @asynccontextmanager
    async def session():
        yield object()

    show, render = AsyncMock(return_value=41), AsyncMock()
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(
        search_text=search_text, select_profession=select_profession, select_category=select_category,
    ))
    monkeypatch.setattr(search, "edit_or_replace_tracked_menu_message", show)
    monkeypatch.setattr(search, "delete_telegram_messages", AsyncMock())
    monkeypatch.setattr(search, "render_results", render)
    monkeypatch.setattr(search, "show_profession_picker", AsyncMock())
    user = SimpleNamespace(id=2)
    message = SimpleNamespace(text=parsed.original_query, bot=object(), chat=SimpleNamespace(id=2),
                              message_id=12, from_user=user)
    await search.receive_text_search_query(message, state)
    render.assert_not_awaited()
    assert (await state.get_data())["city_id"] == str(city_id)
    if matched:
        assert "обработку от тараканов" in show.await_args.kwargs["text"]
        keyboard = show.await_args.kwargs["reply_markup"]
        assert all(b.callback_data != "search_professions_select_all" for row in keyboard.inline_keyboard for b in row)
        callback = SimpleNamespace(data=keyboard.inline_keyboard[0][0].callback_data, from_user=user, answer=AsyncMock())
        await search.choose_profession(callback, state)
        render.assert_awaited_once()
    else:
        await state.update_data(category_ids=[str(category_id)])
        callback = SimpleNamespace(data="search_category:0", from_user=user, answer=AsyncMock())
        await search.choose_category(callback, state)
    data = await state.get_data()
    assert (data["city_id"], data["location_state"], data["radius_km"]) == (str(city_id), "city", 25)


def test_service_topic_is_picked_only_from_the_current_result_messages():
    data = {
        "last_search_result_message_ids": [12],
        "result_service_title_query": "Door Finish Repair",
    }
    current = SimpleNamespace(message=SimpleNamespace(message_id=12))
    other = SimpleNamespace(message=SimpleNamespace(message_id=99))
    assert search.result_service_title(data, current) == "Door Finish Repair"
    assert search.result_service_title(data, other) is None


@pytest.mark.parametrize("unresolved_city", [None, "Unknown City"])
@pytest.mark.asyncio
async def test_service_title_search_uses_existing_location_flow(monkeypatch, unresolved_city):
    title = "Door finish repair"
    query = title if unresolved_city is None else f"{title} in {unresolved_city}"
    result = SimpleNamespace(
        service_title_query=title, professions=(), task_code=None,
        parsed_query=SimpleNamespace(
            original_query=query, city_id=None, city_name=None, country_id=None,
            country_name=None, latitude=None, longitude=None, unresolved_city=unresolved_city,
        ),
    )

    @asynccontextmanager
    async def session():
        yield object()

    search_text = AsyncMock(return_value=SimpleNamespace(actor=SimpleNamespace(language="en"), result=result))
    render, show = AsyncMock(), AsyncMock(return_value=41)
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(search_text=search_text))
    monkeypatch.setattr(search, "get_search_language", AsyncMock(return_value="en"))
    monkeypatch.setattr(search, "render_results", render)
    monkeypatch.setattr(search, "edit_or_replace_tracked_menu_message", show)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.update_data(last_menu_message_id=40, radius_km=25)
    message = SimpleNamespace(text=query, from_user=SimpleNamespace(id=2))

    await search.receive_text_search_query(message, state)

    data = await state.get_data()
    assert data["service_title_query"] == title
    assert data["radius_km"] == 25
    assert title in search.format_search_filters_summary(data, "en")
    if unresolved_city:
        assert await state.get_state() == search.SpecialistSearchFSM.entering_location_query.state
        assert unresolved_city in show.await_args.kwargs["text"]
        render.assert_not_awaited()
    else:
        render.assert_awaited_once_with(event=message, state=state, page=0)


@pytest.mark.asyncio
async def test_quick_catalog_offers_five_tasks_and_opens_a_single_match(monkeypatch):
    from uuid import uuid4

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.update_data(user_language="ru")
    show = AsyncMock(return_value=SimpleNamespace(message_id=41))
    single = AsyncMock()
    profession = SimpleNamespace(id=uuid4(), name="Дезинсектор")
    suggest = AsyncMock(return_value=SimpleNamespace(actor=SimpleNamespace(language="ru"), result=[profession]))

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(suggest_professions=suggest))
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "open_single_profession_result", single)
    callback = SimpleNamespace(from_user=SimpleNamespace(id=2), answer=AsyncMock())

    await search.open_quick_search_tasks(callback, state)
    keys = [b.callback_data for row in show.await_args.args[2].inline_keyboard for b in row]
    assert sum(key.startswith("search_quick_task:") for key in keys) == 5
    assert {"SEARCH_AI", "search_filter_category"} <= set(keys)
    callback.data = "search_quick_task:pest"
    await search.choose_quick_search_task(callback, state)
    suggest.assert_awaited_once_with(platform_user_id=2, terms=search.QUICK_SEARCH_TASKS["pest"], fallback_language="ru")
    single.assert_awaited_once_with(callback, state, str(profession.id), None, "ru")


@pytest.mark.asyncio
async def test_advanced_profession_selection_keeps_pages_and_selects_only_visible_items(monkeypatch):
    from uuid import uuid4

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    category = uuid4()
    await state.update_data(user_language="ru", category_id=str(category))
    professions = [SimpleNamespace(id=uuid4(), category_id=category, name=f"Напрям {i}") for i in range(12)]
    show, render = AsyncMock(), AsyncMock()
    monkeypatch.setattr(search, "load_search_profession_options", AsyncMock(return_value=professions))
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "render_results", render)
    callback = SimpleNamespace(from_user=SimpleNamespace(id=2), answer=AsyncMock())

    async def select_profession(*, profession_id, **kwargs):
        item = next(item for item in professions if str(item.id) == profession_id)
        result = SimpleNamespace(profession_id=item.id, profession_name=item.name, category_id=category)
        return SimpleNamespace(result=result, actor=SimpleNamespace(language="ru"))

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(select_profession=select_profession))

    def keys():
        return {button.callback_data for row in show.await_args.args[2].inline_keyboard for button in row}

    await search.open_profession_filter(callback, state)
    assert "search_profession:0" in keys()
    assert {"search_professions_select_all", "search_professions_reset"}.isdisjoint(keys())
    await search.select_all_professions(callback, state)
    assert not (await state.get_data()).get("selected_profession_ids")

    await search.open_multiple_professions(callback, state)
    assert {"search_profession_toggle:0", "search_professions_select_all", "search_professions_reset"} <= keys()
    await search.apply_selected_professions(callback, state)
    render.assert_not_awaited()

    callback.data = "search_profession_toggle:0"
    await search.toggle_profession(callback, state)
    await search.apply_selected_professions(callback, state)
    assert (await state.get_data())["selected_profession_ids"] == [str(professions[0].id)]
    render.assert_awaited_once()

    callback.data = "search_professions_page:1"
    await search.paginate_professions(callback, state)
    assert "search_profession_toggle:5" in keys()
    callback.data = "search_profession_toggle:5"
    await search.toggle_profession(callback, state)
    ids = [str(professions[i].id) for i in (0, 5)]
    assert (await state.get_data())["selected_profession_ids"] == ids
    await search.apply_selected_professions(callback, state)
    assert render.await_count == 2

    await search.select_all_professions(callback, state)
    ids = [str(professions[i].id) for i in (0, 5, 6, 7, 8, 9)]
    assert (await state.get_data())["selected_profession_ids"] == ids
    await search.reset_selected_professions(callback, state)
    assert (await state.get_data())["selected_profession_ids"] == []


@pytest.mark.parametrize("language,count,expected", [
    ("ru", 1, "Найден 1 специалист"),
    ("ru", 2, "Найдено 2 специалиста"),
    ("ru", 11, "Найдено 11 специалистов"),
    ("ru", 21, "Найден 21 специалист"),
    ("uk", 1, "Знайдено 1 спеціаліста"),
    ("en", 1, "Found 1 specialist"),
])
def test_search_results_header_uses_correct_count(language, count, expected):
    text = search.format_results_header(
        data={}, language=language, page=0, visible_count=min(5, count), total_count=count,
    )
    assert text.splitlines()[0] == expected
    if count == 1:
        assert text == expected
        assert "Другие специалисты" not in search.t("search_results_navigation", language)
        keyboard = search.results_navigation_keyboard(page=0, has_next=False, language=language)
        assert not any(b.callback_data.startswith("search_results_page:")
                       for row in keyboard.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_card_and_return_use_fresh_bookmark_state(monkeypatch):
    from uuid import uuid4

    cabinet_id = uuid4()
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.update_data(
        user_language="ru", results_page=2, result_specialist_ids=["specialist"],
        result_professional_cabinet_ids=[str(cabinet_id)], result_profession_ids=["service"],
    )
    actor = SimpleNamespace(language="ru")
    card = search.SpecialistPublicCard(
        specialist_id=uuid4(), professional_cabinet_id=cabinet_id,
        display_name="Профіль", short_description="", city_id=None, has_portfolio=True,
    )
    api = SimpleNamespace(
        open_result_card=AsyncMock(return_value=SimpleNamespace(actor=actor, result=card, is_saved=True)),
        get_selected_card=AsyncMock(return_value=SimpleNamespace(actor=actor, result=card, is_saved=False)),
    )

    @asynccontextmanager
    async def session():
        yield object()

    show = AsyncMock(return_value=SimpleNamespace(message_id=41))
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: api)
    monkeypatch.setattr(search, "collapse_search_results_to_callback_message", AsyncMock())
    monkeypatch.setattr(search, "format_public_card", lambda *_, **__: "Картка")
    monkeypatch.setattr(search, "show_callback_message", show)
    callback = SimpleNamespace(from_user=SimpleNamespace(id=2), data="search_result:0", answer=AsyncMock())

    def keys():
        return {b.callback_data: b.text for row in show.await_args.args[2].inline_keyboard for b in row}

    await search.show_specialist_card(callback, state)
    assert keys()[f"search_favorite_pending:{cabinet_id.hex}"] == search.t("search_result_saved_btn", "ru")
    assert "search_results_page:2" in keys()

    callback.data = "search_result_back_to_card:2"
    await search.back_to_selected_specialist_card(callback, state)
    assert keys()[f"search_favorite_pending:{cabinet_id.hex}"] == search.t("search_result_save_btn", "ru")
    assert "search_results_page:2" in keys()


@pytest.mark.asyncio
async def test_stale_card_action_cannot_target_another_cabinet_in_same_message(monkeypatch):
    from uuid import uuid4

    old_cabinet, current_cabinet = uuid4(), uuid4()
    reject = AsyncMock()
    monkeypatch.setattr(search, "show_stale_search_action", reject)
    callback = SimpleNamespace(
        data=f"search_contact_pending:{old_cabinet.hex}",
        message=SimpleNamespace(message_id=41),
        from_user=SimpleNamespace(language_code="uk"),
    )
    data = {"last_menu_message_id": 41, "selected_professional_cabinet_id": str(current_cabinet)}

    assert not await search.allow_specialist_card_action(callback, data, "search_contact_pending")
    reject.assert_awaited_once_with(callback, "uk", replace_keyboard=False)
    callback.data = f"search_contact_pending:{current_cabinet.hex}"
    assert await search.allow_specialist_card_action(callback, data, "search_contact_pending")


def test_public_card_puts_service_first_and_shows_only_supported_actions():
    from uuid import uuid4

    card = search.SpecialistPublicCard(
        specialist_id=uuid4(), professional_cabinet_id=uuid4(), display_name="Олена",
        short_description="", city_id=uuid4(), city_name="Сезімбра", country_name="Португалія",
        profession_name="Дезінсектор", work_format="at_client", availability_status="available",
        is_available=True, moderation_status="approved",
    )
    lines = search.format_public_card(card, "uk").splitlines()
    assert lines[1] == "💼 Дезінсектор"
    assert "Сезімбра" in lines[2]
    assert lines[3] == search.t("search_availability_ask", "uk")
    assert search.t("search_filter_available_now", "uk") not in "\n".join(lines)
    assert search.t("search_moderation_approved_label", "uk") not in "\n".join(lines)

    def buttons(keyboard):
        return {b.callback_data for row in keyboard.inline_keyboard for b in row}

    basic = search.card_keyboard("uk", results_page=2)
    assert [button.callback_data for button in basic.inline_keyboard[0]] == ["search_contact_pending"]
    assert buttons(basic) >= {"search_card_more", "search_results_page:2"}
    assert buttons(basic).isdisjoint({
        "search_portfolio_pending", "search_reviews_pending", "search_report_pending", "search_report_user_pending",
    })

    from handlers.user_favorites import favorite_card_keyboard
    saved = favorite_card_keyboard("uk", page=1, has_portfolio=True)
    assert buttons(saved) >= {"search_portfolio_pending", "CAB_FAV_REMOVE", "CAB_FAVORITES:1"}


@pytest.mark.asyncio
async def test_public_card_more_opens_one_report_with_reason_buttons(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.update_data(user_language="ru", results_page=2, selected_professional_cabinet_id="cabinet")
    show = AsyncMock(return_value=SimpleNamespace(message_id=41))
    monkeypatch.setattr(search, "show_callback_message", show)
    monkeypatch.setattr(search, "store_complaint_target_summary", AsyncMock())
    monkeypatch.setattr(search, "collapse_search_results_to_callback_message", AsyncMock())
    callback = SimpleNamespace(from_user=SimpleNamespace(id=2), answer=AsyncMock())

    await search.open_specialist_card_actions(callback, state)
    actions = [b.callback_data for row in show.await_args.args[2].inline_keyboard for b in row]
    assert [action for action in actions if action.startswith("search_report")] == ["search_report_pending"]
    assert "search_result_back_to_card:2" in actions

    await search.report_pending(callback, state)
    assert (await state.get_data())["pending_report_target_id"] == "cabinet"
    reasons = [b.callback_data for row in show.await_args.args[2].inline_keyboard for b in row]
    assert {"search_report_reason:fake", "search_report_reason:abuse"} <= set(reasons)


@pytest.mark.asyncio
async def test_portfolio_preview_query_matches_scoped_active_portfolio():
    from uuid import uuid4
    from sqlalchemy.dialects import postgresql
    from database.repositories.portfolio import PortfolioRepository

    tenant_id, specialist_id, cabinet_id = uuid4(), uuid4(), uuid4()
    execute = AsyncMock(return_value=SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: [])))
    repository = PortfolioRepository(SimpleNamespace(execute=execute))
    await repository.list_active_items(
        tenant_id=tenant_id, specialist_id=specialist_id, professional_cabinet_id=cabinet_id, limit=1,
    )
    statement = execute.await_args.args[0]
    sql = statement.compile(dialect=postgresql.dialect())
    assert {tenant_id, specialist_id, cabinet_id, "active", "private", 1} <= set(sql.params.values())
    assert "LIMIT" in str(sql)


def test_search_back_buttons_keep_parent_and_root_distinct():
    def buttons(keyboard):
        return [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert "GLOBAL_MAIN_MENU" not in buttons(search.search_start_keyboard("uk"))
    assert buttons(search.search_start_keyboard("uk")).count("search_menu") == 1
    assert "search_filter_location" in buttons(search.search_city_input_keyboard("uk"))
    assert "search_filters" in buttons(search.search_location_keyboard("uk"))
    assert "search_filter_location" in buttons(search.search_geo_empty_keyboard("uk"))
    assert "search_results_page:2" in buttons(search.search_filters_keyboard({"results_page": 2}, "uk"))
    assert "search_return_to_start" in buttons(search.search_history_keyboard("uk"))


@pytest.mark.asyncio
async def test_stale_search_button_offers_current_screen_without_running_old_action(monkeypatch):
    from aiogram.enums import ChatType

    class LocalMessage:
        message_id = 12
        chat = SimpleNamespace(type=ChatType.PRIVATE)
        edit_reply_markup = AsyncMock()

    monkeypatch.setattr(search, "Message", LocalMessage)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.viewing_results)
    await state.update_data(
        user_language="ru", results_page=2, radius_km=50, location_state="city",
        last_menu_message_id=23, last_search_result_message_ids=[23, 24],
    )
    message = LocalMessage()
    callback = SimpleNamespace(data="search_result:0", message=message,
                               from_user=SimpleNamespace(id=2, language_code="ru"), answer=AsyncMock())
    next_handler = AsyncMock()

    await search.guard_search_navigation(next_handler, callback, {"state": state})
    next_handler.assert_not_awaited()
    callback.answer.assert_awaited_once_with(search.t("marketplace_use_recovery_button", "ru"))
    keyboard = message.edit_reply_markup.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].text == "Открыть актуальный экран"
    assert keyboard.inline_keyboard[0][0].callback_data == "search_recover"

    render = AsyncMock()
    monkeypatch.setattr(search, "render_results", render)
    callback.data = "search_recover"
    await search.recover_search_screen(callback, state)
    render.assert_awaited_once_with(event=callback, state=state, page=2)
    assert (await state.get_data())["radius_km"] == 50

    callback.data = "search_result:0"
    message.message_id = 24
    await search.guard_search_navigation(next_handler, callback, {"state": state})
    next_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_search_filters_keep_results_page_and_track_new_message(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.viewing_results)
    await state.update_data(user_language="uk", results_page=2, last_search_result_message_ids=[31, 32])
    callback = SimpleNamespace(message=SimpleNamespace(message_id=32), answer=AsyncMock())
    collapse = AsyncMock()
    monkeypatch.setattr(search, "collapse_search_results_to_callback_message", collapse)
    monkeypatch.setattr(search, "show_callback_message", AsyncMock(return_value=SimpleNamespace(message_id=33)))

    await search.show_filters(callback, state)

    collapse.assert_awaited_once_with(callback=callback, state=state)
    data = await state.get_data()
    assert (data["results_page"], data["last_menu_message_id"]) == (2, 33)
    assert await state.get_state() == search.SpecialistSearchFSM.choosing_filters.state


@pytest.mark.asyncio
async def test_back_from_city_returns_to_location_and_ends_text_input(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(search.SpecialistSearchFSM.entering_location_query)
    await state.update_data(user_language="uk", city_id="saved", radius_km=50)
    actor = SimpleNamespace(language="uk")

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(
        open_location_filter=AsyncMock(return_value=actor),
    ))
    show = AsyncMock(return_value=SimpleNamespace(message_id=55))
    monkeypatch.setattr(search, "show_callback_message", show)
    callback = SimpleNamespace(from_user=SimpleNamespace(id=2), answer=AsyncMock())

    await search.open_location_filter(callback, state)

    assert await state.get_state() == search.SpecialistSearchFSM.choosing_filters.state
    assert show.await_args.args[1] == search.t("search_location_prompt", "uk")
    data = await state.get_data()
    assert (data["city_id"], data["radius_km"], data["last_menu_message_id"]) == ("saved", 50, 55)


@pytest.mark.asyncio
async def test_search_resume_restores_saved_page_after_fsm_is_lost(monkeypatch):
    from aiogram.enums import ChatType

    class LocalMessage:
        chat = SimpleNamespace(type=ChatType.PRIVATE)

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    action = SimpleNamespace(actor=SimpleNamespace(language="uk"), result={
        "city_name": "Мадрид", "radius_km": 50, "sort_by": "relevance", "resume_page": 2,
    })
    read = AsyncMock(return_value=action)
    render = AsyncMock()

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(search, "Message", LocalMessage)
    monkeypatch.setattr(search, "get_search_language", AsyncMock(return_value="uk"))
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(restore_history=read))
    monkeypatch.setattr(search, "render_results", render)
    callback = SimpleNamespace(message=LocalMessage(), from_user=SimpleNamespace(id=2), answer=AsyncMock())

    await search.recover_search_screen(callback, state)

    read.assert_awaited_once_with(platform_user_id=2, event_id=None, fallback_language="uk")
    render.assert_awaited_once_with(event=callback, state=state, page=2)
    data = await state.get_data()
    assert (data["city_name"], data["radius_km"], data["sort_by"]) == ("Мадрид", 50, "relevance")
    assert "resume_page" not in data


def test_results_header_contains_context_and_middle_page_links():
    data = {
        "city_name": "Мадрид", "country_name": "Іспанія", "profession_name": "Сантехнік",
        "latitude": 40.4168, "longitude": -3.7038, "radius_km": 50,
    }
    text = search.format_results_header(data=data, language="uk", page=1, visible_count=5, total_count=12)
    assert text.startswith("Знайдено 12 спеціалістів")
    assert "Сантехнік" in text and "Мадрид, Іспанія · 50 km" in text
    keyboard = search.results_navigation_keyboard(page=1, has_next=True, language="uk")
    callbacks = {b.callback_data for row in keyboard.inline_keyboard for b in row}
    assert {"search_results_page:0", "search_results_page:2"} <= callbacks


@pytest.mark.asyncio
async def test_old_result_keyboard_is_cleared_if_telegram_refuses_delete():
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import DeleteMessage
    from utils.telegram_cleanup import delete_telegram_messages

    bot = SimpleNamespace(
        delete_message=AsyncMock(side_effect=TelegramBadRequest(
            method=DeleteMessage(chat_id=2, message_id=12), message="message can't be deleted",
        )),
        edit_message_reply_markup=AsyncMock(),
    )
    await delete_telegram_messages(bot=bot, chat_id=2, message_ids=[12], clear_keyboard_on_failure=True)
    bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=2, message_id=12, reply_markup=None)


@pytest.mark.asyncio
async def test_starting_specialist_search_keeps_marketplace_searches(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    history = {"jobs": {"query": "електрик"}, "rental": {"budget": 700}}
    await state.update_data(**{search.MARKETPLACE_SEARCH_HISTORY: history})

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "UserSearchService", lambda _: SimpleNamespace(
        open_search=AsyncMock(return_value=SimpleNamespace(language="uk")),
    ))
    monkeypatch.setattr(search, "show_search_start", AsyncMock())
    callback = SimpleNamespace(
        data="search_start", from_user=SimpleNamespace(id=2, language_code="uk"), answer=AsyncMock(),
    )
    await search.start_search(callback, state)
    assert (await state.get_data())[search.MARKETPLACE_SEARCH_HISTORY] == history
