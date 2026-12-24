from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.client_cabinet import (
    ClientCabinetNotFoundError,
    ClientCabinetService,
)
from services.user_settings import (
    UserSettingsNotFoundError,
)


class FakeSettings:
    def __init__(
        self,
        context=None,
        error=None,
    ):
        self.context = context
        self.error = error
        self.calls = []

    async def get_context(
        self,
        **kwargs,
    ):
        self.calls.append(kwargs)

        if self.error:
            raise self.error

        return self.context


class FakeUsers:
    def __init__(
        self,
        *,
        cabinet="cabinet",
        profile="profile",
    ):
        self.cabinet = cabinet
        self.profile = profile
        self.calls = []

    async def open_client_cabinet(
        self,
        **kwargs,
    ):
        self.calls.append(
            ("cabinet", kwargs)
        )
        return self.cabinet

    async def get_client_profile(
        self,
        **kwargs,
    ):
        self.calls.append(
            ("profile", kwargs)
        )
        return self.profile


def context():
    return SimpleNamespace(
        user_id=uuid4(),
        tenant_id=uuid4(),
        interface_language="uk",
    )


@pytest.mark.asyncio
async def test_open_cabinet_uses_settings_language():
    settings = FakeSettings(context())
    users = FakeUsers()
    service = ClientCabinetService(
        object(),
        settings=settings,
        users=users,
    )

    result = await service.open_cabinet(
        platform_user_id=123
    )

    assert result.language == "uk"
    assert result.result == "cabinet"
    assert users.calls == [
        (
            "cabinet",
            {
                "telegram_id": 123,
                "language": "uk",
            },
        )
    ]


@pytest.mark.asyncio
async def test_get_profile_uses_settings_language():
    settings = FakeSettings(context())
    users = FakeUsers()
    service = ClientCabinetService(
        object(),
        settings=settings,
        users=users,
    )

    result = await service.get_profile(
        platform_user_id=456
    )

    assert result.language == "uk"
    assert result.result == "profile"
    assert users.calls == [
        (
            "profile",
            {
                "telegram_id": 456,
                "language": "uk",
            },
        )
    ]


@pytest.mark.asyncio
async def test_missing_settings_context_fails_closed():
    users = FakeUsers()
    service = ClientCabinetService(
        object(),
        settings=FakeSettings(
            error=UserSettingsNotFoundError()
        ),
        users=users,
    )

    with pytest.raises(
        ClientCabinetNotFoundError
    ):
        await service.open_cabinet(
            platform_user_id=789
        )

    assert users.calls == []


@pytest.mark.asyncio
async def test_missing_domain_result_fails_closed():
    service = ClientCabinetService(
        object(),
        settings=FakeSettings(context()),
        users=FakeUsers(
            cabinet=None,
            profile=None,
        ),
    )

    with pytest.raises(
        ClientCabinetNotFoundError
    ):
        await service.open_cabinet(
            platform_user_id=101
        )

    with pytest.raises(
        ClientCabinetNotFoundError
    ):
        await service.get_profile(
            platform_user_id=101
        )

def test_client_cabinet_handlers_use_application_service():
    import ast

    source = open(
        "handlers/billing.py",
        encoding="utf-8",
    ).read()
    tree = ast.parse(source)

    expected = {
        "show_client_user_profile": (
            "get_profile"
        ),
        "show_client_cabinet": (
            "open_cabinet"
        ),
    }

    for function_name, service_method in (
        expected.items()
    ):
        node = next(
            item
            for item in tree.body
            if isinstance(
                item,
                ast.AsyncFunctionDef,
            )
            and item.name == function_name
        )

        called_names = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(
                call.func,
                ast.Name,
            )
        }
        called_methods = {
            call.func.attr
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(
                call.func,
                ast.Attribute,
            )
        }

        assert "ClientCabinetService" in (
            called_names
        )
        assert service_method in called_methods
        assert "UserService" not in (
            called_names
        )
        assert (
            "get_billing_interface_language"
            not in called_names
        )

    cabinet_node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name == "show_client_cabinet"
    )
    cabinet_block = ast.get_source_segment(
        source,
        cabinet_node,
    )

    assert "if not callback_answered" in (
        cabinet_block
    )
    assert "await clear_cabinet_navigation(state)" in cabinet_block
    assert (
        "edit_or_replace_menu_message("
        in cabinet_block
    )


def test_client_home_and_saved_navigation():
    from handlers.billing import client_cabinet_keyboard
    from handlers.user_favorites import favorites_list_keyboard

    home = client_cabinet_keyboard("uk")
    assert [row[0].callback_data for row in home.inline_keyboard] == [
        "M_FIND", "CLIENT_DIALOGS", "CAB_ORDERS:client:0", "CAB_FAVORITES_HOME",
        "CAB_USER_PROFILE", "GLOBAL_MAIN_MENU",
    ]
    assert favorites_list_keyboard("uk", page=1, has_next=True, from_client=True).inline_keyboard[-2][0].callback_data == "M_CABINET"
    assert favorites_list_keyboard("uk", page=0, has_next=False).inline_keyboard[-2][0].callback_data == "search_start"


@pytest.mark.asyncio
async def test_client_order_filter_runs_before_pagination():
    from unittest.mock import AsyncMock, Mock
    from sqlalchemy.dialects import postgresql
    from database.repositories.contact import ContactChatRepository

    session = SimpleNamespace(execute=AsyncMock(return_value=Mock(all=Mock(return_value=[]))))
    repository = ContactChatRepository(session)
    actor = context()
    for only_client in (True, False):
        await repository.list_service_orders_for_user(
            tenant_id=actor.tenant_id, user_id=actor.user_id, limit=6, offset=5, client_only=only_client,
        )
        statement = session.execute.await_args.args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        scope = sql.split("WHERE ", 1)[1].split("ORDER BY", 1)[0]
        assert "service_orders.tenant_id =" in scope
        assert "service_orders.client_user_id =" in scope
        assert ("service_orders.specialist_user_id =" in scope) is not only_client
        assert "LIMIT" in sql and "OFFSET" in sql


@pytest.mark.asyncio
async def test_specialist_order_list_uses_active_cabinet(monkeypatch):
    from unittest.mock import AsyncMock
    from handlers import cabinet_orders as orders

    actor = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4(), language="uk")
    profile = SimpleNamespace(professional_cabinet_id=uuid4(), profession_name="Штукатур")
    get_profile = AsyncMock(return_value=SimpleNamespace(actor=actor, result=profile))
    list_orders = AsyncMock(return_value=SimpleNamespace(result=[]))
    monkeypatch.setattr(orders, "SpecialistProfileService", lambda session: SimpleNamespace(get_active_profile=get_profile))
    monkeypatch.setattr(orders, "SpecialistOrdersService", lambda session: SimpleNamespace(list_orders_for_user=list_orders))

    assert await orders.load_orders(object(), 101, "specialist", 2) == ("uk", "Штукатур", [])
    get_profile.assert_awaited_once_with(platform_user_id=101)
    list_orders.assert_awaited_once_with(
        tenant_id=actor.tenant_id, user_id=actor.user_id, language="uk",
        professional_cabinet_id=profile.professional_cabinet_id, limit=6, offset=10,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("roles", [set(), {"client"}, {"specialist"}, {"client", "specialist"}])
async def test_linked_order_query_requires_an_exact_participant_and_active_specialist_cabinet(roles):
    from unittest.mock import AsyncMock
    from sqlalchemy.dialects import postgresql
    from database.repositories.contact import ContactChatRepository

    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(first=lambda: None)))
    tenant_id, user_id, order_id = uuid4(), uuid4(), uuid4()
    repo = ContactChatRepository(session)
    assert await repo.get_linked_service_order(
        tenant_id=tenant_id, user_id=user_id, order_id=order_id, language="uk", roles=roles,
    ) is None
    if not roles:
        session.execute.assert_not_awaited()
        return

    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    where = str(compiled).split("WHERE service_orders.id", 1)[1]
    assert {tenant_id, user_id, order_id} <= set(compiled.params.values())
    assert "service_orders.tenant_id =" in where and "users.status =" in where
    assert ("service_orders.client_user_id =" in where) == ("client" in roles)
    assert ("service_orders.specialist_user_id =" in where) == ("specialist" in roles)
    assert ("professional_cabinets.is_active IS true" in where) == ("specialist" in roles)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_order_start_opens_one_card_without_switching_cabinet(monkeypatch, allowed):
    from decimal import Decimal
    from unittest.mock import AsyncMock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import cabinet_orders as ui
    from services.user_orders import TelegramOrderCard

    order_id = uuid4()
    order = SimpleNamespace(
        status="confirmed", description="Монтаж", extra_metadata={}, agreed_amount=Decimal("25.50"),
        currency="EUR", start_at=None, end_at=None, scheduled_at=None,
    )
    card = TelegramOrderCard("uk", "specialist", order, "Клієнт", "Електрик")
    load = AsyncMock(return_value=card if allowed else None)
    show = AsyncMock(return_value=55)
    monkeypatch.setattr(ui, "read_order_card", load)
    monkeypatch.setattr(ui, "edit_or_replace_tracked_menu_message", show)
    monkeypatch.setattr(ui, "delete_telegram_messages", AsyncMock())
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
    await state.update_data(last_menu_message_id=17)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=42, language_code="uk"), chat=SimpleNamespace(id=42, type="private"),
        message_id=18, bot=object(), answer=AsyncMock(),
    )
    command = SimpleNamespace(args=f"order_{order_id.hex}")
    assert await ui.OrderStartArgument()(message, command)
    assert not await ui.OrderStartArgument()(message, SimpleNamespace(args="bind_example"))
    await ui.open_order_link(message, state, command)
    load.assert_awaited_once_with(42, order_id)
    if allowed:
        output = show.await_args.kwargs
        assert "Електрик" in output["text"] and "25.50 EUR" in output["text"]
        assert output["reply_markup"].inline_keyboard[0][0].callback_data == "CONTACT_NOTIFICATION_BACK"
        assert (await state.get_data())["last_menu_message_id"] == 55
    else:
        show.assert_not_awaited()
        message.answer.assert_awaited_once_with("Замовлення недоступне.")
        assert (await state.get_data())["last_menu_message_id"] == 17


def test_order_list_buttons_carry_exact_id_and_back_page():
    from handlers.cabinet_orders import ORDER_CALLBACK, orders_keyboard

    first, second = uuid4(), uuid4()
    keyboard = orders_keyboard("uk", "specialist", 2, True, order_ids=(first, second))
    kinds = [ORDER_CALLBACK.fullmatch(row[0].callback_data).groups() for row in keyboard.inline_keyboard[:2]]
    assert kinds == [(first.hex, "s", "2"), (second.hex, "s", "2")]
    assert all("Відкрити замовлення" in row[0].text for row in keyboard.inline_keyboard[:2])


def test_dialog_order_buttons_open_one_order_and_offer_confirm_to_other_side():
    from datetime import UTC, datetime
    from aiogram.types import InlineKeyboardMarkup
    from handlers import cabinet_orders as ui
    from services.user_orders import TelegramOrderCard

    client, specialist, thread, order_id = (uuid4() for _ in range(4))
    detail = SimpleNamespace(thread_id=thread, thread_status="in_discussion", contact_request_id=uuid4(), active_order_id=None)
    bare = InlineKeyboardMarkup(inline_keyboard=[])
    result = ui.with_dialog_order(bare, detail, "uk")
    assert result.inline_keyboard[0][0].callback_data == f"DORD_NEW:{thread.hex}"
    detail.active_order_id = order_id
    result = ui.with_dialog_order(bare, detail, "uk")
    assert result.inline_keyboard[0][0].callback_data == f"CAB_ORDER:{order_id.hex}"

    order = SimpleNamespace(id=order_id, thread_id=thread, created_by=client, status="draft", updated_at=datetime.now(UTC))
    sender = TelegramOrderCard("uk", "client", order, "B", "Електрик", viewer_user_id=client)
    receiver = TelegramOrderCard("uk", "specialist", order, "A", "Електрик", viewer_user_id=specialist)
    callbacks = lambda card: [
        row[0].callback_data for row in ui.order_card_keyboard("uk", "M_CABINET", card=card).inline_keyboard
    ]
    assert not any(value.startswith("DORD_OK:") for value in callbacks(sender))
    assert callbacks(receiver)[0].startswith(f"DORD_OK:{order_id.hex}:")


@pytest.mark.asyncio
async def test_dialog_order_form_keeps_terms_until_explicit_send(monkeypatch):
    from contextlib import asynccontextmanager
    from decimal import Decimal
    from unittest.mock import AsyncMock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import dialog_order_forms as ui

    @asynccontextmanager
    async def session():
        yield object()

    class FakeMessage:
        chat = SimpleNamespace(type="private")
        message_id = 11
        answer = AsyncMock()
        text = ""

    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "get_session", session)
    thread_id, order_id = uuid4(), uuid4()
    enter = AsyncMock(return_value=("uk", None))
    propose = AsyncMock(return_value=SimpleNamespace(order_id=order_id, changed=True))
    monkeypatch.setattr(ui, "TelegramDialogOrdersService",
                        lambda _: SimpleNamespace(open_form=enter, propose=propose))
    monkeypatch.setattr(ui, "edit_or_replace_menu_message", AsyncMock(return_value=SimpleNamespace(message_id=11)))
    monkeypatch.setattr(ui, "edit_or_replace_tracked_menu_message", AsyncMock(return_value=11))
    notify = AsyncMock(return_value=True)
    show = AsyncMock()
    monkeypatch.setattr(ui, "deliver_order_update", notify)
    monkeypatch.setattr(ui, "show_result_card", show)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
    msg = FakeMessage()
    callback = SimpleNamespace(
        message=msg, bot=object(), answer=AsyncMock(), from_user=SimpleNamespace(id=42, language_code="uk"),
        data=f"DORD_NEW:{thread_id.hex}",
    )

    await ui.start_dialog_order(callback, state)
    for text in ("Монтаж розетки", "15 січня о 10:00", "25,50 eur"):
        msg.text = text
        await ui.receive_order_form_text(msg, state)
    assert await state.get_state() == ui.DialogOrderForm.review.state
    propose.assert_not_awaited()
    form = (await state.get_data())["dialog_order_form"]

    callback.data = "DORD_SEND:ffffffffffff"
    await ui.send_order_terms(callback, state)
    propose.assert_not_awaited()

    callback.data = f"DORD_SEND:{form['nonce']}"
    await ui.send_order_terms(callback, state)
    proposal = propose.await_args.kwargs
    assert proposal["thread_id"] == thread_id
    assert proposal["terms"].amount == Decimal("25.50")
    assert proposal["terms"].currency == "EUR"
    assert proposal["terms"].schedule_text == "15 січня о 10:00"
    notify.assert_awaited_once()
    show.assert_awaited_once_with(callback, state, order_id, delivery_failed=False, answer=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [True, False])
async def test_dialog_confirmation_refreshes_card_and_notifies_only_after_acceptance(monkeypatch, stale):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    from handlers import dialog_order_forms as ui

    @asynccontextmanager
    async def session():
        yield object()

    class FakeMessage:
        chat = SimpleNamespace(type="private")

    order_id = uuid4()
    action = SimpleNamespace(order_id=order_id, changed=True)
    confirm = AsyncMock(return_value=action, side_effect=ui.TelegramOrderTermsChanged() if stale else None)
    notify = AsyncMock(return_value=True)
    show = AsyncMock()
    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "get_session", session)
    monkeypatch.setattr(ui, "TelegramDialogOrdersService", lambda _: SimpleNamespace(confirm=confirm))
    monkeypatch.setattr(ui, "deliver_order_update", notify)
    monkeypatch.setattr(ui, "show_result_card", show)
    callback = SimpleNamespace(
        message=FakeMessage(), data=f"DORD_OK:{order_id.hex}:1234567890abcdef",
        from_user=SimpleNamespace(id=42, language_code="uk"), bot=object(), answer=AsyncMock(),
    )
    state = object()
    await ui.confirm_dialog_order(callback, state)
    confirm.assert_awaited_once_with(platform_user_id=42, order_id=order_id, revision="1234567890abcdef")
    if stale:
        notify.assert_not_awaited()
        callback.answer.assert_awaited_once_with(ui.t("dialog_order_stale", "uk"), show_alert=True)
    else:
        notify.assert_awaited_once_with(callback.bot, action, confirmed=True, revised=False)
    show.assert_awaited_once()


@pytest.mark.parametrize("command", ["propose", "revise", "confirm"])
@pytest.mark.parametrize("ack_failure", ["timeout", "expired"])
@pytest.mark.asyncio
async def test_saved_order_notifies_once_when_callback_ack_fails(monkeypatch, command, ack_failure):
    from asyncio import Event, wait_for
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
    from aiogram.methods import AnswerCallbackQuery
    from handlers import dialog_order_forms as ui

    @asynccontextmanager
    async def session():
        yield object()

    class FakeMessage:
        chat = SimpleNamespace(type="private")

    thread_id, order_id, receiver_id = uuid4(), uuid4(), uuid4()
    action = SimpleNamespace(order_id=order_id, other_user_id=receiver_id, changed=True)
    replay = SimpleNamespace(order_id=order_id, other_user_id=receiver_id, changed=False)
    change_order = AsyncMock(side_effect=[action, replay])
    form = {
        "description": "Test work",
        "schedule": None,
        "amount": "25",
        "currency": "EUR",
        "thread_id": thread_id.hex,
        "language": "en",
    }
    revision = "1234567890abcdef"
    if command == "revise":
        form.update(order_id=order_id.hex, revision=revision, keep_schedule=False)
    show_result = AsyncMock()
    get_delivery = AsyncMock(return_value=SimpleNamespace(platform_user_id=43, language_code="en"))
    notification_sent = Event()
    ack_attempts = 0

    async def send_notification(**kwargs):
        notification_sent.set()

    async def answer_callback():
        nonlocal ack_attempts
        ack_attempts += 1
        if ack_attempts != 1:
            return
        method = AnswerCallbackQuery(callback_query_id="test")
        if ack_failure == "expired":
            raise TelegramBadRequest(method=method, message="query is too old")
        await notification_sent.wait()
        raise TelegramNetworkError(method=method, message="simulated timeout")

    send_message = AsyncMock(side_effect=send_notification)
    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "get_session", session)
    monkeypatch.setattr(ui, "current_form", AsyncMock(return_value=form))
    monkeypatch.setattr(ui, "TelegramDialogOrdersService", lambda _: SimpleNamespace(**{command: change_order}))
    monkeypatch.setattr(ui, "UserService", lambda _: SimpleNamespace(get_telegram_delivery_context=get_delivery))
    monkeypatch.setattr(ui, "show_result_card", show_result)

    confirming = command == "confirm"
    callback = SimpleNamespace(
        message=FakeMessage(),
        data=f"DORD_OK:{order_id.hex}:{revision}" if confirming else "DORD_SEND:123456789abc",
        from_user=SimpleNamespace(id=42, language_code="en"),
        bot=SimpleNamespace(send_message=send_message),
        answer=answer_callback,
    )
    run_action = ui.confirm_dialog_order if confirming else ui.send_order_terms
    state = object()

    await wait_for(run_action(callback, state), timeout=2)
    await wait_for(run_action(callback, state), timeout=2)

    assert ack_attempts == 2
    assert change_order.await_count == 2
    get_delivery.assert_awaited_once_with(user_id=receiver_id)
    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["chat_id"] == 43
    buttons = send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == f"CAB_ORDER:{order_id.hex}"
    assert show_result.await_count == 2
    for call in show_result.await_args_list:
        assert call.args == (callback, state, order_id)
        assert call.kwargs == {"delivery_failed": False, "answer": False}


def test_revised_order_card_shows_human_history_and_current_confirmation_side():
    from datetime import UTC, datetime
    from handlers import cabinet_orders as ui
    from services.user_orders import TelegramOrderCard

    first, second, order_id, thread = (uuid4() for _ in range(4))
    stamp = datetime(2026, 12, 18, 10, tzinfo=UTC)
    order = SimpleNamespace(
        id=order_id, thread_id=thread, status="draft", client_user_id=first, specialist_user_id=second,
        created_by=first, updated_at=stamp, extra_metadata={"terms_proposed_by": str(second)},
        description="Монтаж", start_at=None, end_at=None, scheduled_at=None, agreed_amount=50, currency="EUR",
    )
    history = (("service_order_created", first, stamp), ("service_order_reproposed", second, stamp))
    card = TelegramOrderCard("uk", "client", order, "Майстер", "Електрик", first, history)
    buttons = ui.order_card_keyboard("uk", "M_CABINET", card=card).inline_keyboard
    assert buttons[0][0].callback_data.startswith("DORD_OK:")
    assert buttons[1][0].callback_data.startswith("DORD_EDIT:")
    text = ui.order_card_text(card)
    assert "Очікує підтвердження" in text and "Історія замовлення" in text
    assert "Ви надіслали умови." in text and "Співрозмовник запропонував нові умови." in text
    assert str(order_id) not in text
