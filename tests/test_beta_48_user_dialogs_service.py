from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.user_dialogs import (
    UserDialogsAccessError,
    UserDialogsService,
    UserDialogsThreadError,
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

    async def get_context(self, **kwargs):
        if self.error:
            raise self.error
        return self.context


class FakeUsers:
    def __init__(self, roles=None):
        self.roles = roles or ["client"]
        self.calls = []

    async def get_role_switch_context(
        self,
        platform_user_id,
    ):
        self.calls.append(platform_user_id)
        return SimpleNamespace(
            available_roles=self.roles
        )


class FakeChats:
    def __init__(self):
        self.calls = []
        self.specialist_items = list(
            range(6)
        )
        self.client_items = list(range(5))

    async def list_specialist_threads(
        self,
        **kwargs,
    ):
        self.calls.append(
            ("specialist_list", kwargs)
        )
        return self.specialist_items

    async def list_client_threads(
        self,
        **kwargs,
    ):
        self.calls.append(
            ("client_list", kwargs)
        )
        return self.client_items

    async def count_unread_messages(
        self,
        **kwargs,
    ):
        self.calls.append(("unread", kwargs))
        return 4

    async def record_messages_opened(
        self,
        **kwargs,
    ):
        self.calls.append(("opened", kwargs))

    async def get_thread_detail_for_viewer(
        self,
        **kwargs,
    ):
        self.calls.append(
            ("specialist_detail", kwargs)
        )
        return "specialist-detail"

    async def get_thread_detail(
        self,
        **kwargs,
    ):
        self.calls.append(
            ("client_detail", kwargs)
        )
        return "client-detail"

    async def mark_thread_read(
        self,
        **kwargs,
    ):
        self.calls.append(("read", kwargs))


def context():
    return SimpleNamespace(
        user_id=uuid4(),
        tenant_id=uuid4(),
        interface_language="uk",
    )


def build_service(
    *,
    current_context=None,
    settings_error=None,
    roles=None,
):
    chats = FakeChats()
    users = FakeUsers(roles)
    service = UserDialogsService(
        object(),
        settings=FakeSettings(
            current_context,
            settings_error,
        ),
        users=users,
        chats=chats,
    )
    return service, users, chats


@pytest.mark.asyncio
async def test_missing_actor_fails_closed():
    service, _, chats = build_service(
        settings_error=UserSettingsNotFoundError()
    )

    with pytest.raises(
        UserDialogsAccessError
    ):
        await service.list_client_dialogs(
            platform_user_id=123
        )

    assert chats.calls == []


@pytest.mark.asyncio
async def test_specialist_dialog_list_uses_actor_scope():
    current = context()
    service, _, chats = build_service(
        current_context=current
    )

    result = await service.list_specialist_dialogs(
        platform_user_id=123,
        view="archive",
        page=2,
        page_size=5,
        search_query="query",
    )

    assert result.items == list(range(5))
    assert result.has_next is True
    assert result.unread_messages == 4
    assert result.actor.user_id == current.user_id

    assert chats.calls[0] == (
        "specialist_list",
        {
            "tenant_id": current.tenant_id,
            "user_id": current.user_id,
            "view": "archive",
            "limit": 6,
            "offset": 10,
            "language": "uk",
            "search_query": "query",
        },
    )
    assert chats.calls[2][1] == {
        "tenant_id": current.tenant_id,
        "user_id": current.user_id,
        "participant_role": "specialist",
        "view": "archive",
        "page": 2,
    }


@pytest.mark.asyncio
async def test_client_dialog_list_uses_actor_scope():
    current = context()
    service, users, chats = build_service(
        current_context=current,
        roles=["client", "specialist"],
    )

    result = await service.list_client_dialogs(
        platform_user_id=456,
        view="completed",
        page=1,
        page_size=5,
    )

    assert result.items == list(range(5))
    assert result.has_next is True
    assert result.show_role_switch is True
    assert users.calls == [456]

    assert chats.calls[0][1] == {
        "tenant_id": current.tenant_id,
        "user_id": current.user_id,
        "view": "completed",
        "limit": 5,
        "offset": 5,
        "language": "uk",
        "search_query": None,
    }
    assert chats.calls[2][1][
        "items_count"
    ] == 5


@pytest.mark.asyncio
async def test_specialist_detail_validates_actor():
    current = context()
    service, _, chats = build_service(
        current_context=current
    )
    thread_id = uuid4()

    result = await service.get_specialist_dialog(
        platform_user_id=123,
        thread_id=str(thread_id),
    )

    assert result.detail == "specialist-detail"
    assert chats.calls[0][1] == {
        "tenant_id": current.tenant_id,
        "thread_id": thread_id,
        "user_id": current.user_id,
        "participant_role": "specialist",
        "language": "uk",
    }
    assert chats.calls[1][1] == {
        "tenant_id": current.tenant_id,
        "thread_id": thread_id,
        "user_id": current.user_id,
    }


@pytest.mark.asyncio
async def test_client_detail_validates_actor():
    current = context()
    service, _, chats = build_service(
        current_context=current
    )
    thread_id = uuid4()

    result = await service.get_client_dialog(
        platform_user_id=456,
        thread_id=thread_id,
    )

    assert result.detail == "client-detail"
    assert chats.calls[0][1] == {
        "thread_id": thread_id,
        "user_id": current.user_id,
        "language": "uk",
    }


@pytest.mark.asyncio
async def test_invalid_thread_id_fails_before_read():
    service, _, chats = build_service(
        current_context=context()
    )

    with pytest.raises(
        UserDialogsThreadError
    ):
        await service.get_client_dialog(
            platform_user_id=123,
            thread_id="invalid",
        )

    assert chats.calls == []

def test_dialog_list_handlers_use_application_service():
    import ast

    source = open(
        "handlers/user_dialogs.py",
        encoding="utf-8",
    ).read()
    tree = ast.parse(source)

    expected = {
        "show_specialist_dialogs": (
            "list_specialist_dialogs"
        ),
        "show_client_dialogs": (
            "list_client_dialogs"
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

        assert "UserDialogsService" in (
            called_names
        )
        assert service_method in called_methods
        assert (
            "ContactChatRepository"
            not in called_names
        )
        assert (
            "ContactChatService"
            not in called_names
        )
        assert "UserService" not in (
            called_names
        )
        assert (
            "get_billing_user_context"
            not in called_names
        )
        assert (
            "get_billing_interface_language"
            not in called_names
        )


def test_dialog_detail_handlers_use_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    expected = {
        "send_specialist_thread_detail": (
            "get_specialist_dialog"
        ),
        "send_client_thread_detail": (
            "get_client_dialog"
        ),
    }

    for function_name, service_method in (
        expected.items()
    ):
        matches = [
            node
            for node in tree.body
            if isinstance(
                node,
                ast.AsyncFunctionDef,
            )
            and node.name == function_name
        ]
        assert len(matches) == 1

        node = matches[0]
        called_names = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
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

        assert (
            "UserDialogsService"
            in called_names
        )
        assert service_method in called_methods

        forbidden_calls = {
            "ContactChatRepository",
            "ContactChatService",
            "get_billing_user_context",
        }
        assert not (
            called_names & forbidden_calls
        )

        attributes = {
            item.attr
            for item in ast.walk(node)
            if isinstance(item, ast.Attribute)
        }
        assert "actor" in attributes
        assert "detail" in attributes
        assert "language" in attributes


@pytest.mark.asyncio
async def test_finish_dialog_uses_actor_scope():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogCompletion,
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="en",
    )
    thread_id = uuid4()
    finish_result = SimpleNamespace(
        thread_id=thread_id,
        action="requested",
    )

    class FakeChats:
        def __init__(self):
            self.calls = []

        async def finish_thread(self, **kwargs):
            self.calls.append(kwargs)
            return finish_result

    chats = FakeChats()
    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats

    async def require_actor(
        *,
        platform_user_id,
    ):
        assert platform_user_id == 456
        return actor

    service.require_actor = require_actor

    result = await service.finish_dialog(
        platform_user_id=456,
        thread_id=str(thread_id),
    )

    assert isinstance(
        result,
        UserDialogCompletion,
    )
    assert result.actor is actor
    assert result.result is finish_result
    assert chats.calls == [
        {
            "tenant_id": actor.tenant_id,
            "thread_id": thread_id,
            "actor_user_id": actor.user_id,
        }
    ]


@pytest.mark.asyncio
async def test_finish_dialog_resolves_notification_recipient():
    current = context()
    receiver_user_id = uuid4()
    thread_id = uuid4()
    account = SimpleNamespace(
        platform_user_id="987654"
    )
    finish_result = SimpleNamespace(
        thread_id=thread_id,
        action="requested",
        requested_for_user_id=(
            receiver_user_id
        ),
    )

    class CompletionChats(FakeChats):
        async def finish_thread(
            self,
            **kwargs,
        ):
            self.calls.append(
                ("finish", kwargs)
            )
            return finish_result

    class FakeUserRepository:
        def __init__(self):
            self.calls = []

        async def get_telegram_account_by_user_id(
            self,
            user_id,
        ):
            self.calls.append(
                ("account", user_id)
            )
            return account

        async def get_language_code(
            self,
            user_id,
        ):
            self.calls.append(
                ("language", user_id)
            )
            return "uk"

    chats = CompletionChats()
    user_repository = FakeUserRepository()

    service = UserDialogsService(
        object(),
        settings=FakeSettings(current),
        users=FakeUsers(),
        chats=chats,
        user_repository=user_repository,
    )

    completion = await service.finish_dialog(
        platform_user_id=123,
        thread_id=str(thread_id),
    )

    assert completion.actor.user_id == (
        current.user_id
    )
    assert completion.result is finish_result
    assert completion.receiver_chat_id == (
        "987654"
    )
    assert completion.receiver_language == "uk"

    assert chats.calls[-1] == (
        "finish",
        {
            "tenant_id": current.tenant_id,
            "thread_id": thread_id,
            "actor_user_id": current.user_id,
        },
    )
    assert user_repository.calls == [
        ("account", receiver_user_id),
        ("language", receiver_user_id),
    ]


def test_dialog_completion_handlers_use_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    function_names = (
        "finish_thread_from_chat",
        (
            "confirm_thread_completion_"
            "from_notification"
        ),
    )

    for function_name in function_names:
        matches = [
            node
            for node in tree.body
            if isinstance(
                node,
                ast.AsyncFunctionDef,
            )
            and node.name == function_name
        ]
        assert len(matches) == 1
        node = matches[0]

        called_names = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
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

        assert (
            "UserDialogsService"
            in called_names
        )
        assert "finish_dialog" in called_methods

        forbidden = {
            "ContactChatRepository",
            "ContactChatService",
            "UserRepository",
            "get_billing_user_context",
        }
        assert not (
            called_names & forbidden
        )

        block = ast.get_source_segment(
            source,
            node,
        ) or ""
        assert "completion.result" in block
        assert "completion.actor.language" in block

    finish_node = next(
        node
        for node in tree.body
        if isinstance(
            node,
            ast.AsyncFunctionDef,
        )
        and node.name
        == "finish_thread_from_chat"
    )
    finish_block = ast.get_source_segment(
        source,
        finish_node,
    ) or ""

    assert (
        "completion.receiver_chat_id"
        in finish_block
    )
    assert (
        "completion.receiver_language"
        in finish_block
    )


@pytest.mark.asyncio
async def test_resolve_complaint_target_uses_actor_scope():
    current = context()
    thread_id = uuid4()
    target_id = uuid4()
    conversation_thread_id = uuid4()

    class FakeModeration:
        def __init__(self):
            self.calls = []

        async def resolve_thread_complaint_target(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)
            return (
                "user",
                target_id,
                conversation_thread_id,
            )

    moderation = FakeModeration()

    service = UserDialogsService(
        object(),
        settings=FakeSettings(current),
        users=FakeUsers(),
        chats=FakeChats(),
        moderation=moderation,
    )

    result = await (
        service.resolve_complaint_target(
            platform_user_id=321,
            thread_id=str(thread_id),
        )
    )

    assert result.actor.user_id == (
        current.user_id
    )
    assert result.target_type == "user"
    assert result.target_id == target_id
    assert (
        result.conversation_thread_id
        == conversation_thread_id
    )

    assert moderation.calls == [
        {
            "tenant_id": current.tenant_id,
            "reporter_user_id": (
                current.user_id
            ),
            "thread_id": thread_id,
        }
    ]


def test_dialog_report_handler_uses_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    matches = [
        node
        for node in tree.body
        if isinstance(
            node,
            ast.AsyncFunctionDef,
        )
        and node.name
        == "report_specialist_thread"
    ]
    assert len(matches) == 1
    node = matches[0]

    called_names = {
        call.func.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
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

    assert "UserDialogsService" in called_names
    assert (
        "resolve_complaint_target"
        in called_methods
    )

    forbidden = {
        "ModerationRepository",
        "ModerationService",
        "get_billing_user_context",
        "UUID",
    }
    assert not (
        called_names & forbidden
    )

    block = ast.get_source_segment(
        source,
        node,
    ) or ""

    assert "target.actor.language" in block
    assert "target.target_type" in block
    assert "target.target_id" in block
    assert (
        "target.conversation_thread_id"
        in block
    )


@pytest.mark.asyncio
async def test_client_dialog_search_uses_actor_scope():
    current = context()
    service, _, chats = build_service(
        current_context=current
    )

    result = await service.search_dialogs(
        platform_user_id=123,
        role="client",
        view="archive",
        search_query="  hello  ",
        page_size=5,
    )

    assert result.actor.user_id == (
        current.user_id
    )
    assert result.role == "client"
    assert result.view == "archive"
    assert result.items == list(range(5))
    assert result.unread_messages == 4
    assert result.has_next is False

    assert chats.calls == [
        (
            "client_list",
            {
                "tenant_id": current.tenant_id,
                "user_id": current.user_id,
                "view": "archive",
                "limit": 5,
                "offset": 0,
                "language": "uk",
                "search_query": "hello",
            },
        ),
        (
            "unread",
            {
                "tenant_id": current.tenant_id,
                "user_id": current.user_id,
                "participant_role": "client",
            },
        ),
    ]


@pytest.mark.asyncio
async def test_specialist_dialog_search_uses_lookahead():
    current = context()
    service, _, chats = build_service(
        current_context=current
    )

    result = await service.search_dialogs(
        platform_user_id=456,
        role="specialist",
        view="active",
        search_query="query",
        page_size=5,
    )

    assert result.role == "specialist"
    assert result.items == list(range(5))
    assert result.has_next is True

    assert chats.calls == [
        (
            "specialist_list",
            {
                "tenant_id": current.tenant_id,
                "user_id": current.user_id,
                "view": "active",
                "limit": 6,
                "offset": 0,
                "language": "uk",
                "search_query": "query",
            },
        ),
        (
            "unread",
            {
                "tenant_id": current.tenant_id,
                "user_id": current.user_id,
                "participant_role": (
                    "specialist"
                ),
            },
        ),
    ]


def test_dialog_search_handler_uses_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    matches = [
        node
        for node in tree.body
        if isinstance(
            node,
            ast.AsyncFunctionDef,
        )
        and node.name
        == "receive_messages_search"
    ]
    assert len(matches) == 1
    node = matches[0]

    called_names = {
        call.func.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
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

    assert "UserDialogsService" in called_names
    assert "search_dialogs" in called_methods

    forbidden = {
        "ContactChatRepository",
        "ContactChatService",
        "get_billing_user_context",
    }
    assert not (
        called_names & forbidden
    )

    block = ast.get_source_segment(
        source,
        node,
    ) or ""

    assert "search_result.actor.language" in block
    assert "search_result.items" in block
    assert (
        "search_result.unread_messages"
        in block
    )
    assert "search_result.has_next" in block

    assert "items[:5]" not in block
    assert "len(items) > 5" not in block


def test_user_dialogs_owns_search_fsm():
    import ast
    from pathlib import Path

    dialogs_source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    billing_source = Path(
        "handlers/billing.py"
    ).read_text(encoding="utf-8")

    dialogs_tree = ast.parse(
        dialogs_source
    )
    billing_tree = ast.parse(
        billing_source
    )

    dialog_classes = {
        node.name: node
        for node in dialogs_tree.body
        if isinstance(node, ast.ClassDef)
    }
    billing_classes = {
        node.name: node
        for node in billing_tree.body
        if isinstance(node, ast.ClassDef)
    }

    assert "UserDialogsFSM" in (
        dialog_classes
    )
    assert "SpecialistCabinetFSM" in (
        billing_classes
    )

    def assigned_names(class_node):
        return {
            target.id
            for node in class_node.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }

    assert (
        "entering_messages_search"
        in assigned_names(
            dialog_classes[
                "UserDialogsFSM"
            ]
        )
    )
    assert (
        "entering_messages_search"
        not in assigned_names(
            billing_classes[
                "SpecialistCabinetFSM"
            ]
        )
    )

    references = [
        item
        for item in ast.walk(dialogs_tree)
        if isinstance(item, ast.Attribute)
        and item.attr
        == "entering_messages_search"
    ]
    assert len(references) == 2

    for reference in references:
        assert isinstance(
            reference.value,
            ast.Name,
        )
        assert (
            reference.value.id
            == "UserDialogsFSM"
        )


def test_dialog_language_is_application_service_owned():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    functions = {
        node.name: node
        for node in tree.body
        if isinstance(
            node,
            ast.AsyncFunctionDef,
        )
    }

    helper = functions[
        "get_user_dialog_language"
    ]

    helper_calls = {
        call.func.id
        for call in ast.walk(helper)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
    }
    helper_methods = {
        call.func.attr
        for call in ast.walk(helper)
        if isinstance(call, ast.Call)
        and isinstance(
            call.func,
            ast.Attribute,
        )
    }

    assert (
        "UserDialogsService"
        in helper_calls
    )
    assert "require_actor" in helper_methods
    assert "UserService" not in helper_calls
    assert (
        "get_billing_user_context"
        not in helper_calls
    )

    target_names = {
        (
            "confirm_thread_completion_"
            "from_notification"
        ),
        "finish_thread_from_chat",
        "open_client_dialog",
        "open_messages_search_prompt",
        "open_specialist_dialog",
        "receive_messages_search",
        "report_specialist_thread",
    }

    for name in target_names:
        node = functions[name]
        called_names = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
        }

        assert (
            "get_user_dialog_language"
            in called_names
        )
        assert (
            "get_billing_interface_language"
            not in called_names
        )


def test_user_dialogs_router_imports_independently():
    import ast
    from pathlib import Path

    from handlers.user_dialogs import (
        user_dialogs_router,
    )

    source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    assert (
        "user_dialogs_router = Router()"
        in source
    )
    assert (
        "from handlers.billing import"
        not in source
    )

    called_names = {
        call.func.id
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
    }

    forbidden = {
        "ContactChatRepository",
        "ContactChatService",
        "ModerationRepository",
        "ModerationService",
        "UserRepository",
        "UserService",
        "get_billing_user_context",
        "get_billing_interface_language",
    }
    assert not (
        called_names & forbidden
    )

    assert len(
        user_dialogs_router
        .callback_query.handlers
    ) == 12
    assert len(
        user_dialogs_router
        .message.handlers
    ) == 1


def test_user_dialogs_router_cutover():
    import ast
    from pathlib import Path

    billing_source = Path(
        "handlers/billing.py"
    ).read_text(encoding="utf-8")
    dialogs_source = Path(
        "handlers/user_dialogs.py"
    ).read_text(encoding="utf-8")
    bot_source = Path(
        "bot.py"
    ).read_text(encoding="utf-8")

    billing_tree = ast.parse(
        billing_source
    )
    dialogs_tree = ast.parse(
        dialogs_source
    )

    moved = {
        "UserDialogsFSM",
        "show_specialist_dialogs",
        "send_specialist_thread_detail",
        "finish_thread_from_chat",
        "report_specialist_thread",
        "receive_messages_search",
        "show_client_dialogs",
        "send_client_thread_detail",
        "open_client_dialog",
    }

    billing_definitions = {
        node.name
        for node in billing_tree.body
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
            ),
        )
    }
    dialogs_definitions = {
        node.name
        for node in dialogs_tree.body
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
            ),
        )
    }

    assert not (
        moved & billing_definitions
    )
    assert moved <= dialogs_definitions

    assert (
        bot_source.index(
            "dp.include_router("
            "user_dialogs_router)"
        )
        < bot_source.index(
            "dp.include_router("
            "billing_router)"
        )
    )


@pytest.mark.asyncio
async def test_notification_translation_is_service_owned():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsService,
    )

    message_id = uuid4()
    receiver_user_id = uuid4()
    expected = SimpleNamespace(
        display_text="translated",
        used_translation=True,
        translation_status="translated",
    )

    class FakeTranslation:
        def __init__(self):
            self.calls = []

        async def translate_notification_message(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)
            return expected

    translation = FakeTranslation()
    service = object.__new__(
        UserDialogsService
    )
    service.translation = translation

    result = await (
        service.translate_notification_message(
            message_id=message_id,
            receiver_user_id=receiver_user_id,
        )
    )

    assert result is expected
    assert translation.calls == [
        {
            "message_id": message_id,
            "receiver_user_id": (
                receiver_user_id
            ),
        }
    ]


@pytest.mark.asyncio
async def test_open_contact_uses_actor_scope():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )
    specialist_id = uuid4()
    profession_id = uuid4()
    cabinet_id = uuid4()
    chat = SimpleNamespace(
        thread_id=uuid4(),
        contact_request_id=uuid4(),
    )

    class FakeChats:
        def __init__(self):
            self.calls = []

        async def open_contact_chat(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)
            return chat

    chats = FakeChats()
    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats

    async def require_actor(
        *,
        platform_user_id,
    ):
        assert platform_user_id == 456
        return actor

    service.require_actor = require_actor

    result = await service.open_contact(
        platform_user_id=456,
        specialist_id=str(specialist_id),
        profession_id=str(profession_id),
        original_language="uk",
        professional_cabinet_id=str(cabinet_id),
        service_title_query="Door Finish Repair",
    )

    assert result.actor is actor
    assert result.chat is chat
    assert chats.calls == [
        {
            "tenant_id": actor.tenant_id,
            "from_user_id": actor.user_id,
            "specialist_id": specialist_id,
            "profession_id": profession_id,
            "original_language": "uk",
            "professional_cabinet_id": cabinet_id,
            "service_title_query": "Door Finish Repair",
        }
    ]


@pytest.mark.asyncio
async def test_open_contact_rejects_invalid_ids():
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsSelectionError,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )

    class FakeChats:
        def __init__(self):
            self.calls = []

        async def open_contact_chat(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)

    chats = FakeChats()
    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats

    async def require_actor(
        *,
        platform_user_id,
    ):
        return actor

    service.require_actor = require_actor

    with pytest.raises(
        UserDialogsSelectionError,
        match="Invalid specialist",
    ):
        await service.open_contact(
            platform_user_id=123,
            specialist_id="invalid",
            profession_id=None,
            original_language="uk",
        )

    assert chats.calls == []


def test_contact_start_uses_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/search.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name == "contact_start"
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

    assert "UserDialogsService" in called_names
    assert "open_contact" in called_methods
    assert not (
        called_names
        & {
            "UUID",
            "ContactChatRepository",
            "ContactChatService",
            "get_requester_context",
        }
    )

    block = ast.get_source_segment(
        source,
        node,
    ) or ""

    assert "store_post_auth_action" in block
    assert 'action="contact"' in block


@pytest.mark.asyncio
async def test_contact_chat_detail_uses_actor_scope():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )
    thread_id = uuid4()
    detail = SimpleNamespace(
        messages=[]
    )

    class FakeChats:
        def __init__(self):
            self.detail_calls = []
            self.read_calls = []

        async def get_thread_detail_for_viewer(
            self,
            **kwargs,
        ):
            self.detail_calls.append(kwargs)
            return detail

        async def mark_thread_read(
            self,
            **kwargs,
        ):
            self.read_calls.append(kwargs)

    chats = FakeChats()
    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats

    async def require_actor(
        *,
        platform_user_id,
    ):
        assert platform_user_id == 456
        return actor

    service.require_actor = require_actor

    result = await service.get_contact_chat(
        platform_user_id=456,
        thread_id=str(thread_id),
        viewer_role="client",
    )

    assert result.actor is actor
    assert result.detail is detail
    assert chats.detail_calls == [
        {
            "tenant_id": actor.tenant_id,
            "thread_id": thread_id,
            "user_id": actor.user_id,
            "participant_role": "client",
            "language": "uk",
        }
    ]
    assert chats.read_calls == [
        {
            "tenant_id": actor.tenant_id,
            "thread_id": thread_id,
            "user_id": actor.user_id,
        }
    ]


@pytest.mark.asyncio
async def test_contact_chat_detail_rejects_invalid_thread():
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
        UserDialogsThreadError,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )

    class FakeChats:
        def __init__(self):
            self.detail_calls = []
            self.read_calls = []

        async def get_thread_detail_for_viewer(
            self,
            **kwargs,
        ):
            self.detail_calls.append(kwargs)

        async def mark_thread_read(
            self,
            **kwargs,
        ):
            self.read_calls.append(kwargs)

    chats = FakeChats()
    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats

    async def require_actor(
        *,
        platform_user_id,
    ):
        return actor

    service.require_actor = require_actor

    with pytest.raises(
        UserDialogsThreadError,
        match="Invalid dialog thread",
    ):
        await service.get_contact_chat(
            platform_user_id=123,
            thread_id="invalid",
            viewer_role="client",
        )

    assert chats.detail_calls == []
    assert chats.read_calls == []


def test_show_contact_chat_uses_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/search.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name
        == "show_contact_chat"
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

    assert "UserDialogsService" in called_names
    assert "get_contact_chat" in called_methods

    assert not (
        called_names
        & {
            "UUID",
            "ContactChatRepository",
            "ContactChatService",
        }
    )

    block = ast.get_source_segment(
        source,
        node,
    ) or ""

    assert "platform_user_id" in block
    assert "message.from_user.id" in block
    assert "user_id=user_id" not in block


@pytest.mark.asyncio
async def test_thread_notification_keeps_original_specialist_context():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )
    thread_id = uuid4()
    context = SimpleNamespace(
        receiver_role="specialist",
        specialist_id=uuid4(),
        professional_cabinet_id=uuid4(),
    )

    class FakeChats:
        def __init__(self):
            self.calls = []

        async def get_thread_notification_context(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)
            return context

    class FakeSpecialists:
        def __init__(self):
            self.calls = []

        async def switch_active_professional_cabinet(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)

    class FakeUsers:
        def __init__(self):
            self.calls = []

        async def switch_active_role(
            self,
            *args,
        ):
            self.calls.append(args)

    from unittest.mock import AsyncMock
    roles = AsyncMock(return_value=["specialist"])
    chats = FakeChats()
    specialists = FakeSpecialists()
    users = FakeUsers()

    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats
    service.specialists = specialists
    service.users = users
    service.user_repository = SimpleNamespace(list_active_roles=roles)

    async def require_actor(
        *,
        platform_user_id,
    ):
        assert platform_user_id == 456
        return actor

    service.require_actor = require_actor

    result = await (
        service.open_thread_notification(
            platform_user_id=456,
            thread_id=str(thread_id),
        )
    )

    roles.assert_awaited_once_with(actor.user_id, tenant_id=actor.tenant_id)
    assert result.actor is actor
    assert result.context is context
    assert chats.calls == [
        {
            "thread_id": thread_id,
            "receiver_user_id": (
                actor.user_id
            ),
            "language": "uk",
            "tenant_id": actor.tenant_id,
        }
    ]
    assert specialists.calls == []
    assert users.calls == []


@pytest.mark.asyncio
async def test_client_notification_skips_cabinet_switch():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )
    context = SimpleNamespace(
        receiver_role="client",
    )

    class FakeChats:
        async def get_thread_notification_context(
            self,
            **kwargs,
        ):
            return context

    class FakeSpecialists:
        def __init__(self):
            self.calls = []

        async def switch_active_professional_cabinet(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)

    class FakeUsers:
        def __init__(self):
            self.calls = []

        async def switch_active_role(
            self,
            *args,
        ):
            self.calls.append(args)

    specialists = FakeSpecialists()
    users = FakeUsers()

    service = object.__new__(
        UserDialogsService
    )
    service.chats = FakeChats()
    service.specialists = specialists
    service.users = users
    from unittest.mock import AsyncMock
    service.user_repository = SimpleNamespace(list_active_roles=AsyncMock(return_value=["client"]))

    async def require_actor(
        *,
        platform_user_id,
    ):
        return actor

    service.require_actor = require_actor

    await service.open_thread_notification(
        platform_user_id=123,
        thread_id=uuid4(),
    )

    assert specialists.calls == []
    assert users.calls == []


def test_notification_open_handler_uses_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/search.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name
        == "open_contact_thread_from_notification"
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

    assert "UserDialogsService" in called_names
    assert (
        "open_thread_notification"
        in called_methods
    )

    assert not (
        called_names
        & {
            "UUID",
            "ContactChatRepository",
            "ContactChatService",
            "SpecialistRepository",
            "SpecialistService",
            "UserService",
            "get_requester_context",
        }
    )

    block = ast.get_source_segment(
        source,
        node,
    ) or ""

    assert "show_contact_chat" in block
    assert (
        "notification.actor.user_id"
        in block
    )


@pytest.mark.asyncio
async def test_contact_message_send_uses_actor_scope():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )
    thread_id = uuid4()
    receiver_user_id = uuid4()
    result = SimpleNamespace(
        thread_id=thread_id,
        message_id=uuid4(),
        receiver_user_id=receiver_user_id,
    )
    delivery = SimpleNamespace(
        platform_user_id=987654,
        language_code="en",
    )
    context = SimpleNamespace(
        receiver_role="specialist",
    )
    translation_result = SimpleNamespace(
        display_text="Translated",
        used_translation=True,
        translation_status="translated",
    )

    class FakeChats:
        def __init__(self):
            self.send_calls = []
            self.context_calls = []

        async def send_thread_message(
            self,
            **kwargs,
        ):
            self.send_calls.append(kwargs)
            return result

        async def get_thread_notification_context(
            self,
            **kwargs,
        ):
            self.context_calls.append(kwargs)
            return context

    class FakeUsers:
        def __init__(self):
            self.calls = []

        async def get_telegram_delivery_context(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)
            return delivery

    class FakeTranslation:
        def __init__(self):
            self.calls = []

        async def translate_notification_message(
            self,
            **kwargs,
        ):
            self.calls.append(kwargs)
            return translation_result

    chats = FakeChats()
    users = FakeUsers()
    translation = FakeTranslation()

    service = object.__new__(
        UserDialogsService
    )
    service.chats = chats
    service.users = users
    service.translation = translation

    async def require_actor(
        *,
        platform_user_id,
    ):
        assert platform_user_id == 456
        return actor

    service.require_actor = require_actor

    attachment = {
        "type": "photo",
        "file_id": "photo-id",
    }

    action = await service.send_contact_message(
        platform_user_id=456,
        thread_id=str(thread_id),
        text="Hello",
        original_language="uk",
        attachment=attachment,
    )

    assert action.actor is actor
    assert action.result is result
    assert (
        action.receiver_platform_user_id
        == 987654
    )
    assert action.receiver_language == "en"
    assert (
        action.receiver_notification_context
        is context
    )
    assert (
        action.receiver_notification_message
        == "Translated"
    )
    assert action.receiver_used_translation is True
    assert (
        action.receiver_translation_status
        == "translated"
    )

    assert chats.send_calls == [
        {
            "tenant_id": actor.tenant_id,
            "thread_id": thread_id,
            "sender_user_id": actor.user_id,
            "text": "Hello",
            "original_language": "uk",
            "attachment": attachment,
        }
    ]
    assert chats.context_calls == [
        {
            "thread_id": thread_id,
            "receiver_user_id": (
                receiver_user_id
            ),
            "language": "en",
        }
    ]
    assert users.calls == [
        {
            "user_id": receiver_user_id,
        }
    ]
    assert translation.calls == [
        {
            "message_id": result.message_id,
            "receiver_user_id": (
                receiver_user_id
            ),
        }
    ]


@pytest.mark.asyncio
async def test_contact_message_tolerates_missing_notification_context():
    from types import SimpleNamespace
    from uuid import uuid4

    from services.contact_chat import (
        ContactChatError,
    )
    from services.user_dialogs import (
        UserDialogsActor,
        UserDialogsService,
    )

    actor = UserDialogsActor(
        user_id=uuid4(),
        tenant_id=uuid4(),
        language="uk",
    )
    result = SimpleNamespace(
        thread_id=uuid4(),
        message_id=uuid4(),
        receiver_user_id=uuid4(),
    )

    class FakeChats:
        async def send_thread_message(
            self,
            **kwargs,
        ):
            return result

        async def get_thread_notification_context(
            self,
            **kwargs,
        ):
            raise ContactChatError(
                "Context unavailable."
            )

    class FakeUsers:
        async def get_telegram_delivery_context(
            self,
            **kwargs,
        ):
            return SimpleNamespace(
                platform_user_id=None,
                language_code=None,
            )

    class FakeTranslation:
        async def translate_notification_message(
            self,
            **kwargs,
        ):
            return SimpleNamespace(
                display_text="Original",
                used_translation=False,
                translation_status=(
                    "not_needed"
                ),
            )

    service = object.__new__(
        UserDialogsService
    )
    service.chats = FakeChats()
    service.users = FakeUsers()
    service.translation = FakeTranslation()

    async def require_actor(
        *,
        platform_user_id,
    ):
        return actor

    service.require_actor = require_actor

    action = await service.send_contact_message(
        platform_user_id=123,
        thread_id=result.thread_id,
        text="Hello",
        original_language="uk",
    )

    assert (
        action.receiver_notification_context
        is None
    )
    assert action.receiver_language == "uk"
    assert (
        action.receiver_notification_message
        == "Original"
    )


def test_receive_thread_message_uses_application_service():
    import ast
    from pathlib import Path

    source = Path(
        "handlers/search.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name
        == "receive_thread_message"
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

    assert "UserDialogsService" in called_names
    assert (
        "send_contact_message"
        in called_methods
    )

    assert not (
        called_names
        & {
            "UUID",
            "ContactChatRepository",
            "ContactChatService",
            "UserService",
            "get_requester_context",
            "translate_message_for_notification",
        }
    )

    block = ast.get_source_segment(
        source,
        node,
    ) or ""

    assert "message_action.actor.user_id" in block
    assert "receiver_notification_message" in block
    assert "send_contact_notification" in called_names
    assert "message.bot.send_photo" not in block
    assert "message.bot.send_document" not in block
    assert "show_contact_chat" in block


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "allowed"), [("active", True), ("archived", False), ("foreign", False)])
async def test_notification_rechecks_tenant_and_cabinet_before_read(monkeypatch, scope, allowed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services import contact_chat as domain

    tenant_id, thread_id, specialist_id, cabinet_id, receiver_id = (uuid4() for _ in range(5))
    thread = SimpleNamespace(
        id=thread_id, tenant_id=uuid4() if scope == "foreign" else tenant_id,
        client_user_id=uuid4(), specialist_id=specialist_id, professional_cabinet_id=cabinet_id,
    )
    repository = SimpleNamespace(session=object(), get_thread_for_user=AsyncMock(return_value=thread))
    get_cabinet = AsyncMock(return_value=(SimpleNamespace(is_active=scope == "active"), object()))
    monkeypatch.setattr(domain, "SpecialistRepository",
                        lambda _: SimpleNamespace(get_professional_cabinet=get_cabinet))
    service = domain.ContactChatService(repository)
    detail = AsyncMock(return_value=SimpleNamespace(
        contact_request_id=None, specialist_name="B", client_name="A", profession_name="Електрик",
    ))
    monkeypatch.setattr(service, "get_thread_detail", detail)
    kwargs = dict(thread_id=thread_id, receiver_user_id=receiver_id, tenant_id=tenant_id, language="uk")

    if allowed:
        result = await service.get_thread_notification_context(**kwargs)
        assert result.professional_cabinet_id == cabinet_id
        assert result.receiver_role == "specialist"
        detail.assert_awaited_once()
    else:
        with pytest.raises(domain.ContactChatError):
            await service.get_thread_notification_context(**kwargs)
        detail.assert_not_awaited()
    if scope == "foreign":
        get_cabinet.assert_not_awaited()
    else:
        get_cabinet.assert_awaited_once_with(
            tenant_id=tenant_id, specialist_id=specialist_id, professional_cabinet_id=cabinet_id,
        )


@pytest.mark.asyncio
async def test_notification_renders_with_clickers_identity_and_back_button(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import search

    thread_id, user_id = uuid4(), uuid4()
    actor = SimpleNamespace(language="uk", user_id=user_id)
    thread = SimpleNamespace(thread_id=thread_id, contact_request_id=None, receiver_role="specialist")
    detail = SimpleNamespace(
        client_name="Олена",
        profession_name="Електрик",
        cabinet_label="Аварійний виїзд",
        thread_status="waiting_specialist",
        messages=[],
        show_original_button=False,
    )
    open_thread = AsyncMock(return_value=SimpleNamespace(context=thread, actor=actor))
    get_chat = AsyncMock(return_value=SimpleNamespace(detail=detail, actor=actor))

    @asynccontextmanager
    async def session():
        yield object()

    class FakeMessage:
        chat = SimpleNamespace(id=42, type="private")
        from_user = SimpleNamespace(id=999, is_bot=True)
        bot = object()
        message_id = 17
        answer = AsyncMock(return_value=SimpleNamespace(message_id=18))

    monkeypatch.setattr(search, "Message", FakeMessage)
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "get_search_language", AsyncMock(return_value="uk"))
    monkeypatch.setattr(search, "UserDialogsService", lambda _: SimpleNamespace(
        open_thread_notification=open_thread, get_contact_chat=get_chat,
    ))
    monkeypatch.setattr(search, "delete_telegram_messages", AsyncMock())

    callback = SimpleNamespace(
        data=f"CONTACT_THREAD_OPEN:{thread_id}", from_user=SimpleNamespace(id=42),
        message=FakeMessage(), answer=AsyncMock(),
    )
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
    await search.open_contact_thread_from_notification(callback, state)

    get_chat.assert_awaited_once_with(platform_user_id=42, thread_id=str(thread_id), viewer_role="specialist")
    screen = callback.message.answer.await_args.args[0]
    assert "💬 Олена" in screen
    assert "💼 Електрик" in screen
    assert screen.count("Ви відповідаєте як Аварійний виїзд.") == 1
    rows = callback.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert rows[-1][0].callback_data == "CONTACT_NOTIFICATION_BACK"
    assert (await state.get_data())["active_thread_id"] == str(thread_id)


def test_dialog_header_uses_thread_cabinet_and_falls_back_to_profession():
    from handlers.user_dialogs import (
        format_client_thread_detail_text,
        format_specialist_thread_detail_text,
    )

    detail = SimpleNamespace(
        client_name="Олена",
        specialist_name="Іван",
        profession_name="Електрик",
        cabinet_label="Аварійний виїзд",
        thread_status="waiting_specialist",
        messages=[],
    )
    specialist_screen = format_specialist_thread_detail_text(detail, "uk")
    assert "💬 Олена" in specialist_screen
    assert "💼 Електрик" in specialist_screen
    assert "Ви відповідаєте як Аварійний виїзд." in specialist_screen

    client_screen = format_client_thread_detail_text(detail, "uk")
    assert "💬 Іван" in client_screen
    assert "💼 Електрик" in client_screen
    assert "Ви відповідаєте як Аварійний виїзд." not in client_screen

    detail.cabinet_label = None
    assert "Ви відповідаєте як Електрик." in format_specialist_thread_detail_text(detail, "uk")


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.asyncio
async def test_open_contact_snapshots_topic_only_for_new_dialog(existing):
    from unittest.mock import AsyncMock
    from services.contact_chat import ContactChatService, ExistingContactChat

    thread_id, request_id, tenant_id, user_id = uuid4(), uuid4(), uuid4(), uuid4()
    specialist_id, profession_id, cabinet_id = uuid4(), uuid4(), uuid4()
    repository = SimpleNamespace(
        create_empty_contact_thread=AsyncMock(return_value=(
            SimpleNamespace(id=request_id), SimpleNamespace(id=thread_id),
        )),
    )
    rate_limit = SimpleNamespace(ensure_contact_request_allowed=AsyncMock())
    service = ContactChatService(repository, rate_limit_service=rate_limit)
    service.find_existing_contact_chat = AsyncMock(
        return_value=ExistingContactChat(contact_request_id=request_id, thread_id=thread_id) if existing else None,
    )
    service._get_contact_cabinet_context = AsyncMock(return_value=SimpleNamespace(
        specialist_id=specialist_id, profession_id=profession_id,
        professional_cabinet_id=cabinet_id, specialist_user_id=uuid4(),
    ))

    result = await service.open_contact_chat(
        tenant_id=tenant_id, from_user_id=user_id, specialist_id=specialist_id,
        profession_id=profession_id, service_title_query="Door Finish Repair",
    )

    assert (result.thread_id, result.contact_request_id) == (thread_id, request_id)
    if existing:
        repository.create_empty_contact_thread.assert_not_awaited()
    else:
        repository.create_empty_contact_thread.assert_awaited_once()
        kwargs = repository.create_empty_contact_thread.await_args.kwargs
        assert kwargs["professional_cabinet_id"] == cabinet_id
        assert kwargs["service_title_query"] == "Door Finish Repair"


def test_dialog_topic_is_shown_on_both_sides_and_in_the_list():
    from handlers.search import format_contact_chat_text
    from handlers.user_dialogs import format_dialog_card, format_specialist_thread_detail_text

    detail = SimpleNamespace(
        specialist_name="Alex", client_name="Sam", profession_name="Joiner",
        service_title="Door Finish Repair", cabinet_label="Joinery",
        thread_status="open", messages=[], unread_count=0,
        status="open", last_message_text=None, last_message_at=None,
    )
    assert detail.service_title in format_dialog_card(item=detail, display_number=1, language="en")
    assert detail.service_title in format_specialist_thread_detail_text(detail, "en")
    assert detail.service_title in format_contact_chat_text(detail, viewer_role="client", language="en")
    detail.service_title = None
    assert "Joiner" in format_contact_chat_text(detail, viewer_role="client", language="en")


def test_empty_chat_hint_is_shown_only_to_the_client():
    from handlers.search import format_contact_chat_text
    from handlers.user_dialogs import format_client_thread_detail_text, format_specialist_thread_detail_text

    detail = SimpleNamespace(
        client_name="Client",
        specialist_name="Specialist",
        profession_name="Electrician",
        thread_status="open",
        messages=[],
    )
    prompt = "Describe what needs to be done."
    assert prompt in format_contact_chat_text(detail, viewer_role="client", language="en")
    assert prompt in format_client_thread_detail_text(detail, "en")
    assert prompt not in format_contact_chat_text(detail, viewer_role="specialist", language="en")
    assert prompt not in format_specialist_thread_detail_text(detail, "en")


def test_telegram_update_identity_separates_individual_deliveries():
    from handlers.search import telegram_message_identity

    first = telegram_message_identity(100, 42, 7)
    assert first is not None
    assert first == telegram_message_identity(100, 42, 7)
    assert first != telegram_message_identity(100, 42, 8)
    assert first != telegram_message_identity(100, 43, 7)
    assert first != telegram_message_identity(101, 42, 7)
    assert telegram_message_identity(100, -42, 7) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("already_seen", [True, False])
async def test_telegram_delivery_is_reserved_before_rate_limit_and_commits_after_moderation(monkeypatch, already_seen):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services import contact_chat as domain

    tenant_id, thread_id, sender, receiver, message_id, notification_id = (uuid4() for _ in range(6))
    operations = []

    async def check(value):
        operations.append("reserve")
        assert value == message_id
        return already_seen

    async def rate(**kwargs):
        operations.append("rate")

    async def save(**kwargs):
        operations.append("insert")
        assert kwargs["message_id"] == message_id
        assert kwargs["commit"] is False
        return (
            SimpleNamespace(id=thread_id, status="in_discussion"),
            SimpleNamespace(id=message_id, sender_user_id=sender, receiver_user_id=receiver),
            SimpleNamespace(id=notification_id),
        )

    async def moderate(value, *, commit):
        operations.append("moderate")
        assert value == message_id and commit is False
        return SimpleNamespace(is_masked=False, detected_types=[], thread_restricted=False)

    async def commit():
        operations.append("commit")

    session = SimpleNamespace(commit=commit)
    repository = SimpleNamespace(
        session=session, telegram_message_already_received=check,
        get_thread_for_user=AsyncMock(return_value=SimpleNamespace(tenant_id=tenant_id)),
        create_thread_message=save,
    )
    service = domain.ContactChatService(repository, rate_limit_service=SimpleNamespace(ensure_chat_message_allowed=rate))
    monkeypatch.setattr(domain, "ContactDetectionService", lambda _: SimpleNamespace(process_message=moderate))
    kwargs = dict(tenant_id=tenant_id, thread_id=thread_id, sender_user_id=sender,
                  text="Вітаю", original_language="uk", telegram_message_id=message_id)
    if already_seen:
        with pytest.raises(domain.ContactChatMessageReplay):
            await service.send_thread_message(**kwargs)
        assert operations == ["reserve"]
    else:
        result = await service.send_thread_message(**kwargs)
        assert result.message_id == message_id and result.notification_id == notification_id
        assert operations == ["reserve", "rate", "insert", "moderate", "commit"]


@pytest.mark.asyncio
async def test_replayed_bot_message_does_not_send_or_render_again(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from handlers import search
    from services.contact_chat import ContactChatMessageReplay

    @asynccontextmanager
    async def session():
        yield object()

    thread_id = str(uuid4())
    replay = AsyncMock(side_effect=ContactChatMessageReplay())
    notify = AsyncMock()
    render = AsyncMock()
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "get_search_language", AsyncMock(return_value="uk"))
    monkeypatch.setattr(search, "UserDialogsService", lambda session: SimpleNamespace(send_contact_message=replay))
    monkeypatch.setattr(search, "send_contact_notification", notify)
    monkeypatch.setattr(search, "show_contact_chat", render)
    message = SimpleNamespace(
        bot=SimpleNamespace(id=123), chat=SimpleNamespace(id=42), message_id=7, from_user=SimpleNamespace(id=42),
        text="Вітаю", caption=None, photo=None, document=None,
    )
    state = SimpleNamespace(get_data=AsyncMock(return_value={"active_thread_id": thread_id}))
    await search.receive_thread_message(message, state)
    assert replay.await_args.kwargs["telegram_message_id"] == search.telegram_message_identity(123, 42, 7)
    notify.assert_not_awaited()
    render.assert_not_awaited()


@pytest.mark.asyncio
async def test_reply_to_unavailable_cabinet_exits_input_and_keeps_typed_message(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from handlers import search
    from services.contact_chat import ContactChatThreadNotFoundError

    @asynccontextmanager
    async def session():
        yield object()

    thread_id = str(uuid4())
    denied = AsyncMock(side_effect=ContactChatThreadNotFoundError())
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "get_search_language", AsyncMock(return_value="en"))
    monkeypatch.setattr(search, "UserDialogsService", lambda _: SimpleNamespace(send_contact_message=denied))
    notify = AsyncMock()
    monkeypatch.setattr(search, "send_contact_notification", notify)

    message = SimpleNamespace(
        bot=SimpleNamespace(id=123), chat=SimpleNamespace(id=42),
        from_user=SimpleNamespace(id=42), message_id=7,
        text="Test", caption=None, photo=None, document=None,
        answer=AsyncMock(return_value=SimpleNamespace(message_id=8)), delete=AsyncMock(),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={
            "active_thread_id": thread_id,
            "active_thread_role": "specialist",
            "specialist_dialog_return_thread": thread_id,
        }),
        update_data=AsyncMock(), set_state=AsyncMock(),
    )
    await search.receive_thread_message(message, state)

    denied.assert_awaited_once()
    notify.assert_not_awaited()
    state.set_state.assert_awaited_once_with(None)
    assert state.update_data.await_args_list[0].kwargs == {
        "active_thread_id": None, "active_contact_request_id": None,
    }
    message.answer.assert_awaited_once()
    assert message.answer.await_args.args[0] == "Replies are no longer available in this conversation."
    buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == "SPEC_DIALOGS_BACK"
    message.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_contact_screen_waits_for_replacement_before_cleanup(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramNetworkError
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.methods import SendMessage
    from handlers import search

    @asynccontextmanager
    async def session():
        yield object()

    user_id, thread_id = uuid4(), uuid4()
    get_chat = AsyncMock(return_value=SimpleNamespace(
        detail=SimpleNamespace(
            specialist_name="Alex", profession_name="Joiner", thread_status="in_discussion",
            messages=[], show_original_button=False,
        ),
        actor=SimpleNamespace(language="en"),
    ))
    delete = AsyncMock()
    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "delete_telegram_messages", delete)
    monkeypatch.setattr(search, "UserDialogsService", lambda _: SimpleNamespace(get_contact_chat=get_chat))
    failure = TelegramNetworkError(method=SendMessage(chat_id=42, text="Test"), message="simulated")
    message = SimpleNamespace(
        bot=object(), chat=SimpleNamespace(id=42), message_id=15,
        answer=AsyncMock(side_effect=[failure, SimpleNamespace(message_id=16)]),
    )
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=123, chat_id=42, user_id=42))
    await state.update_data(last_contact_chat_message_ids=[10], last_menu_message_id=10)
    kwargs = dict(
        message=message, state=state, thread_id=str(thread_id), user_id=user_id,
        viewer_role="client", language="en", include_attachments=False, platform_user_id=42,
        preserve_previous_screen=True, source_message_id=7,
    )

    with pytest.raises(TelegramNetworkError):
        await search.show_contact_chat(**kwargs)
    delete.assert_not_awaited()
    assert (await state.get_data())["last_contact_chat_message_ids"] == [10]

    assert await search.show_contact_chat(**kwargs) is True
    delete.assert_awaited_once()
    assert set(delete.await_args.kwargs["message_ids"]) == {7, 10, 15}
    assert (await state.get_data())["last_contact_chat_message_ids"] == [16]


@pytest.mark.parametrize("failure", [None, "network", "server", "screen_replay", "screen_refresh"])
@pytest.mark.asyncio
async def test_committed_message_is_shown_and_replay_keeps_one_notification(monkeypatch, failure):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramNetworkError, TelegramServerError
    from aiogram.methods import SendMessage
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import search
    from services.contact_chat import ContactChatMessageReplay
    from ui.texts import t

    @asynccontextmanager
    async def session():
        yield object()

    thread_id, sender_id = uuid4(), uuid4()
    action = SimpleNamespace(
        actor=SimpleNamespace(user_id=sender_id),
        result=SimpleNamespace(thread_id=thread_id, message_masked=True),
        receiver_platform_user_id=43,
        receiver_language="uk",
        receiver_notification_context=None,
        receiver_notification_message="Test",
        receiver_used_translation=False,
        receiver_translation_status="not_needed",
    )
    persist = AsyncMock(side_effect=[action, ContactChatMessageReplay()])
    bot_send = AsyncMock()
    failed_notification = failure in {"network", "server"}
    failed_screen = failure in {"screen_replay", "screen_refresh"}
    if failed_notification:
        error_type = TelegramNetworkError if failure == "network" else TelegramServerError
        bot_send.side_effect = error_type(method=SendMessage(chat_id=43, text="Test"), message="simulated")
    render = AsyncMock(return_value=True)
    if failed_screen:
        render.side_effect = [
            TelegramNetworkError(method=SendMessage(chat_id=42, text="Test"), message="simulated"),
            True,
        ]

    monkeypatch.setattr(search, "get_session", session)
    monkeypatch.setattr(search, "get_search_language", AsyncMock(return_value="uk"))
    monkeypatch.setattr(search, "UserDialogsService", lambda _: SimpleNamespace(send_contact_message=persist))
    monkeypatch.setattr(search, "show_contact_chat", render)

    class FakeMessage:
        bot = SimpleNamespace(id=123, send_message=bot_send)
        chat = SimpleNamespace(id=42, type="private")
        message_id = 7
        from_user = SimpleNamespace(id=42)
        text, caption, photo, document = "Test", None, None, None
        answer = AsyncMock(return_value=SimpleNamespace(message_id=8))

    monkeypatch.setattr(search, "Message", FakeMessage)
    message = FakeMessage()
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=123, chat_id=42, user_id=42))
    await state.update_data(active_thread_id=str(thread_id), active_thread_role="client")
    await search.receive_thread_message(message, state)

    if failed_screen:
        keyboard = message.answer.await_args.kwargs["reply_markup"]
        assert keyboard.inline_keyboard[0][0].callback_data == "CONTACT_CHAT_REFRESH:7"
        assert (await state.get_data())["pending_contact_render"]["thread_id"] == str(thread_id)

    if failure == "screen_refresh":
        callback = SimpleNamespace(
            data="CONTACT_CHAT_REFRESH:7", from_user=SimpleNamespace(id=42),
            message=message, answer=AsyncMock(),
        )
        await search.refresh_saved_contact_message(callback, state)
        await search.refresh_saved_contact_message(callback, state)
        persist.assert_awaited_once()

    await search.receive_thread_message(message, state)

    assert [call.kwargs["telegram_message_id"] for call in persist.await_args_list] == [
        search.telegram_message_identity(123, 42, 7),
        search.telegram_message_identity(123, 42, 7),
    ]
    bot_send.assert_awaited_once()
    assert render.await_count == (2 if failed_screen else 1)
    assert render.await_args.kwargs["thread_id"] == str(thread_id)
    assert render.await_args.kwargs["user_id"] == sender_id
    assert render.await_args.kwargs["preserve_previous_screen"] is True
    notice = render.await_args.kwargs["notice"]
    assert t("contact_detection_warning", "uk") in notice
    assert (t("contact_chat_saved_notification_unconfirmed", "uk") in notice) == failed_notification
    assert (await state.get_data()).get("pending_contact_render") is None
    assert await state.get_state() == search.SpecialistSearchFSM.entering_thread_message.state


@pytest.mark.asyncio
async def test_all_specialist_dialogs_and_badge_are_limited_to_owned_active_cabinets():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from sqlalchemy.dialects import postgresql
    from database.repositories.contact import ContactChatRepository

    tenant, user = uuid4(), uuid4()
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [], scalar_one=lambda: 0)))
    repo = ContactChatRepository(session)
    await repo.list_threads_for_user(
        tenant_id=tenant, user_id=user, participant_role="specialist", all_specialist_cabinets=True,
    )
    await repo.count_unread_messages_for_user(
        tenant_id=tenant, user_id=user, participant_role="specialist", all_specialist_cabinets=True,
    )
    for call in session.execute.await_args_list:
        compiled = call.args[0].compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "professional_cabinets.is_active IS true" in sql
        assert "specialists.user_id =" in sql and "conversation_participants.user_id =" in sql
        assert "professional_cabinets.tenant_id =" in sql
        assert all(value in compiled.params.values() for value in (tenant, user, "specialist"))
    assert "cabinet_label" in str(session.execute.await_args_list[0].args[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_all_cabinets_requires_specialist_role_and_uses_same_scope_for_unread(allowed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services.user_dialogs import UserDialogsAccessError, UserDialogsActor, UserDialogsService

    actor = UserDialogsActor(user_id=uuid4(), tenant_id=uuid4(), language="uk")
    service = object.__new__(UserDialogsService)
    service.require_actor = AsyncMock(return_value=actor)
    service.user_repository = SimpleNamespace(list_active_roles=AsyncMock(return_value=["specialist"] if allowed else ["client"]))
    service.chats = SimpleNamespace(
        list_specialist_threads=AsyncMock(return_value=[]), count_unread_messages=AsyncMock(return_value=0),
        record_messages_opened=AsyncMock(),
    )
    if allowed:
        result = await service.list_specialist_dialogs(platform_user_id=42, all_cabinets=True)
        assert result.items == []
        assert service.chats.list_specialist_threads.await_args.kwargs["all_cabinets"] is True
        assert service.chats.count_unread_messages.await_args.kwargs["all_cabinets"] is True
    else:
        with pytest.raises(UserDialogsAccessError):
            await service.list_specialist_dialogs(platform_user_id=42, all_cabinets=True)
        service.chats.list_specialist_threads.assert_not_awaited()


@pytest.mark.asyncio
async def test_specialist_dialog_back_preserves_explicit_scope_and_page(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from handlers import user_dialogs as ui
    from handlers.search import notification_thread_keyboard

    thread_id = uuid4()
    keyboard = ui.specialist_dialogs_keyboard(
        items_count=5, page=2, view="new", has_next=True, language="uk", all_cabinets=True,
    )
    buttons = {button.callback_data for row in keyboard.inline_keyboard for button in row}
    assert {"SPEC_DIALOGS_VIEW:new:0", "SPEC_DIALOGS_VIEW:new:1:all", "SPEC_DIALOGS_VIEW:new:3:all"} <= buttons
    card = ui.specialist_dialog_card_keyboard(thread_id=thread_id, language="uk", all_cabinets=True)
    assert card.inline_keyboard[0][0].callback_data == f"SPEC_DIALOG_OPEN:{thread_id.hex}:all"
    chat = ui.message_thread_keyboard("uk", role="specialist")
    rewired = notification_thread_keyboard(chat, {"specialist_dialog_return_thread": str(thread_id)}, str(thread_id))
    assert rewired.inline_keyboard[-1][0].callback_data == "SPEC_DIALOGS_BACK"

    callback = object()
    state = SimpleNamespace(get_data=AsyncMock(return_value={
        "specialist_dialogs_view": "new", "specialist_dialogs_page": 2, "specialist_dialogs_all_cabinets": True,
    }))
    show = AsyncMock()
    monkeypatch.setattr(ui, "clear_cross_feature_messages", AsyncMock())
    monkeypatch.setattr(ui, "show_specialist_dialogs", show)
    await ui.return_to_specialist_dialogs(callback, state)
    show.assert_awaited_once_with(callback, state, view="new", page=2, all_cabinets=True)


def test_waiting_status_is_relative_to_the_viewer():
    from types import SimpleNamespace
    from handlers import user_dialogs as ui

    item = SimpleNamespace(specialist_name="Тестер", profession_name=None, unread_count=0,
                           last_message_text=None, last_message_at=None, status="waiting_specialist")
    specialist = ui.format_dialog_card(item=item, display_number=1, language="uk", role="specialist")
    client = ui.format_dialog_card(item=item, display_number=1, language="uk", role="client")
    assert ui.t("messages_card_status_waiting_you", "uk") in specialist
    assert ui.t("messages_card_status_waiting_other", "uk") in client
