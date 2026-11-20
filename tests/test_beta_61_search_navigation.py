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
async def test_start_welcome_is_in_the_first_menu(monkeypatch, is_new, name, language):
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

    await start.cmd_start(message, state)

    if is_new:
        resolved_name = name or start.t("start_default_first_name", language)
        expected = start.t("start_welcome_new", language).format(first_name=resolved_name)
    else:
        expected = start.t("search_main_menu", language)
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
