from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.specialist_services import (
    SpecialistServicesAccessError,
    SpecialistServicesService,
)


class FakeUsers:
    def __init__(self, context):
        self.context = context
        self.calls = []

    async def get_specialist_context_by_telegram_id(
        self,
        platform_user_id,
    ):
        self.calls.append(platform_user_id)
        return self.context


class FakeTranslations:
    def __init__(self, language="en"):
        self.language = language
        self.calls = []

    async def resolve_interface_language(
        self,
        **kwargs,
    ):
        self.calls.append(kwargs)
        return self.language


class FakeSpecialistService:
    def __init__(self):
        self.calls = []
        self.items = [
            SimpleNamespace(id=uuid4())
        ]
        self.edit_item = SimpleNamespace(
            service_id=uuid4()
        )
        self.saved_result = SimpleNamespace(
            id=uuid4()
        )
        self.toggle_result = (
            SimpleNamespace(id=uuid4()),
            "active",
            "paused",
        )
        self.delete_result = (
            SimpleNamespace(id=uuid4()),
            "active",
        )

    async def list_service_items_page_for_viewer(
        self,
        **kwargs,
    ):
        self.calls.append(("list", kwargs))
        return 7, self.items

    async def get_service_item_for_editing(
        self,
        **kwargs,
    ):
        self.calls.append(("get", kwargs))
        return self.edit_item

    async def save_service_item(
        self,
        data,
    ):
        self.calls.append(("save", data))
        return self.saved_result

    async def toggle_service_item_status(
        self,
        **kwargs,
    ):
        self.calls.append(("toggle", kwargs))
        return self.toggle_result

    async def delete_service_item(
        self,
        **kwargs,
    ):
        self.calls.append(("delete", kwargs))
        return self.delete_result


def make_context(
    *,
    specialist=True,
    tenant=True,
    language_code="ru",
):
    user = SimpleNamespace(
        id=uuid4(),
        language_code=language_code,
    )

    return SimpleNamespace(
        user=user,
        specialist=(
            SimpleNamespace(id=uuid4())
            if specialist
            else None
        ),
        tenant_id=(
            uuid4()
            if tenant
            else None
        ),
    )


def build_service(
    context,
    *,
    language="en",
):
    users = FakeUsers(context)
    translations = FakeTranslations(language)
    specialist = FakeSpecialistService()

    service = SpecialistServicesService(
        SimpleNamespace(),
        users=users,
        translations=translations,
        specialist=specialist,
    )

    return (
        service,
        users,
        translations,
        specialist,
    )


@pytest.mark.asyncio
async def test_unknown_user_fails_closed():
    (
        service,
        users,
        translations,
        specialist,
    ) = build_service(None)

    with pytest.raises(
        SpecialistServicesAccessError
    ) as error:
        await service.require_actor(
            platform_user_id=100,
            fallback_language="ru",
        )

    assert error.value.reason == "user_not_found"
    assert users.calls == [100]
    assert translations.calls == []
    assert specialist.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_specialist", "has_tenant"),
    [
        (False, True),
        (True, False),
    ],
)
async def test_invalid_specialist_context_fails_closed(
    has_specialist,
    has_tenant,
):
    context = make_context(
        specialist=has_specialist,
        tenant=has_tenant,
    )
    service, _, _, specialist = build_service(
        context
    )

    with pytest.raises(
        SpecialistServicesAccessError
    ) as error:
        await service.require_actor(
            platform_user_id=101,
            fallback_language="ru",
        )

    assert (
        error.value.reason
        == "specialist_not_found"
    )
    assert specialist.calls == []


@pytest.mark.asyncio
async def test_actor_is_resolved_from_telegram_context():
    context = make_context(
        language_code="de"
    )
    (
        service,
        users,
        translations,
        _,
    ) = build_service(
        context,
        language="ua",
    )

    actor = await service.require_actor(
        platform_user_id=102,
        fallback_language="ru",
    )

    assert actor.user_id == context.user.id
    assert (
        actor.specialist_id
        == context.specialist.id
    )
    assert actor.tenant_id == context.tenant_id
    assert actor.language == "uk"
    assert users.calls == [102]
    assert translations.calls == [
        {
            "user_id": context.user.id,
            "fallback_language": "de",
        }
    ]


@pytest.mark.asyncio
async def test_list_services_uses_actor_context():
    context = make_context()
    service, _, _, specialist = build_service(
        context
    )

    page = await service.list_services(
        platform_user_id=103,
        fallback_language="ru",
        page=-5,
        page_size=0,
    )

    assert page.total == 7
    assert page.items is specialist.items
    assert specialist.calls == [
        (
            "list",
            {
                "tenant_id": context.tenant_id,
                "user_id": context.user.id,
                "specialist_id": (
                    context.specialist.id
                ),
                "page": 0,
                "page_size": 1,
            },
        )
    ]


@pytest.mark.asyncio
async def test_edit_uses_actor_context():
    context = make_context()
    service, _, _, specialist = build_service(
        context
    )
    service_id = uuid4()

    result = (
        await service.get_service_for_editing(
            platform_user_id=104,
            fallback_language="ru",
            service_id=service_id,
        )
    )

    assert result.item is specialist.edit_item
    assert specialist.calls == [
        (
            "get",
            {
                "user_id": context.user.id,
                "specialist_id": (
                    context.specialist.id
                ),
                "service_id": service_id,
            },
        )
    ]


@pytest.mark.asyncio
async def test_save_uses_authoritative_actor_ids():
    context = make_context()
    service, _, _, specialist = build_service(
        context
    )
    service_id = uuid4()
    category_id = uuid4()
    profession_id = uuid4()

    action = await service.save_service(
        platform_user_id=105,
        fallback_language="ru",
        service_id=service_id,
        category_id=category_id,
        profession_id=profession_id,
        title="Consultation",
        description="Detailed consultation",
        price_from=10.0,
        price_to=20.0,
        currency="EUR",
    )

    assert (
        action.result
        is specialist.saved_result
    )

    operation, data = specialist.calls[0]

    assert operation == "save"
    assert data.user_id == context.user.id
    assert data.tenant_id == context.tenant_id
    assert (
        data.specialist_id
        == context.specialist.id
    )
    assert data.service_id == service_id
    assert data.category_id == category_id
    assert data.profession_id == profession_id
    assert data.title == "Consultation"
    assert data.price_from == 10.0
    assert data.price_to == 20.0
    assert data.currency == "EUR"


@pytest.mark.asyncio
async def test_toggle_uses_actor_context():
    context = make_context()
    service, _, _, specialist = build_service(
        context
    )
    service_id = uuid4()

    action = await service.toggle_service_status(
        platform_user_id=106,
        fallback_language="ru",
        service_id=service_id,
    )

    assert (
        action.result
        is specialist.toggle_result
    )
    assert specialist.calls == [
        (
            "toggle",
            {
                "tenant_id": context.tenant_id,
                "user_id": context.user.id,
                "specialist_id": (
                    context.specialist.id
                ),
                "service_id": service_id,
            },
        )
    ]


@pytest.mark.asyncio
async def test_delete_uses_actor_context():
    context = make_context()
    service, _, _, specialist = build_service(
        context
    )
    service_id = uuid4()

    action = await service.delete_service(
        platform_user_id=107,
        fallback_language="ru",
        service_id=service_id,
    )

    assert (
        action.result
        is specialist.delete_result
    )
    assert specialist.calls == [
        (
            "delete",
            {
                "tenant_id": context.tenant_id,
                "user_id": context.user.id,
                "specialist_id": (
                    context.specialist.id
                ),
                "service_id": service_id,
            },
        )
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10", (10.0, None)),
        ("10,5", (10.5, None)),
        ("10-20", (10.0, 20.0)),
        ("10,5 - 20,75", (10.5, 20.75)),
    ],
)
def test_parse_price(value, expected):
    assert (
        SpecialistServicesService.parse_price(
            value
        )
        == expected
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "invalid",
        "-10",
        "20-10",
        "10--20",
    ],
)
def test_invalid_price_fails_closed(value):
    with pytest.raises(ValueError):
        SpecialistServicesService.parse_price(
            value
        )


def test_service_owns_domain_dependencies():
    source = open(
        "services/specialist_services.py",
        encoding="utf-8",
    ).read()

    assert "UserService" in source
    assert "TranslationService" in source
    assert "SpecialistRepository" in source
    assert "SpecialistService" in source
    assert "SpecialistServiceItemData" in source

def test_service_read_handlers_use_application_service():
    import ast

    source = open(
        "handlers/specialist_services.py",
        encoding="utf-8",
    ).read()
    tree = ast.parse(source)
    lines = source.splitlines()

    for function_name in (
        "specialist_services_entry",
        "add_specialist_service",
        "edit_specialist_service",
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
        block = "\n".join(
            lines[
                node.lineno - 1:
                node.end_lineno
            ]
        )

        called_names = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
        }

        assert (
            "SpecialistServicesService"
            in block
        )
        assert (
            "get_current_specialist_for_telegram"
            not in block
        )
        assert (
            "get_billing_interface_language"
            not in block
        )
        assert (
            "SpecialistRepository"
            not in called_names
        )
        assert (
            "SpecialistService"
            not in called_names
        )

def test_service_mutation_handlers_use_application_service():
    import ast

    source = open(
        "handlers/specialist_services.py",
        encoding="utf-8",
    ).read()
    tree = ast.parse(source)
    lines = source.splitlines()

    for function_name in (
        "confirm_specialist_service",
        "pause_specialist_service",
        "delete_specialist_service",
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
        block = "\n".join(
            lines[
                node.lineno - 1:
                node.end_lineno
            ]
        )

        called_names = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
        }

        assert (
            "SpecialistServicesService"
            in block
        )
        assert (
            "get_current_specialist_for_telegram"
            not in block
        )
        assert (
            "get_billing_interface_language"
            not in block
        )
        assert (
            "SpecialistRepository"
            not in called_names
        )
        assert (
            "SpecialistService"
            not in called_names
        )

    confirm_node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name
        == "confirm_specialist_service"
    )
    confirm_block = "\n".join(
        lines[
            confirm_node.lineno - 1:
            confirm_node.end_lineno
        ]
    )

    assert 'data.get("service_tenant_id")' not in confirm_block
    assert 'data.get("service_user_id")' not in confirm_block
    assert 'data.get("service_specialist_id")' not in confirm_block

def test_price_parser_is_service_owned():
    import ast

    source = open(
        "handlers/specialist_services.py",
        encoding="utf-8",
    ).read()
    tree = ast.parse(source)

    node = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.FunctionDef,
        )
        and item.name == "parse_service_price"
    )

    called_attributes = {
        call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
    }

    assert "parse_price" in called_attributes

    forbidden_calls = {
        call.func.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id in {
            "float",
            "ValueError",
        }
    }

    assert not forbidden_calls

def test_service_form_handlers_use_actor_service():
    import ast

    source = open(
        "handlers/specialist_services.py",
        encoding="utf-8",
    ).read()
    tree = ast.parse(source)
    lines = source.splitlines()

    function_names = (
        "receive_service_title",
        "receive_service_description",
        "skip_service_price",
        "receive_service_price",
        "ask_delete_specialist_service",
    )

    for function_name in function_names:
        node = next(
            item
            for item in tree.body
            if isinstance(
                item,
                ast.AsyncFunctionDef,
            )
            and item.name == function_name
        )
        block = "\n".join(
            lines[
                node.lineno - 1:
                node.end_lineno
            ]
        )

        assert (
            "require_specialist_services_actor"
            in block
        )
        assert (
            "get_billing_interface_language"
            not in block
        )

    helper = next(
        item
        for item in tree.body
        if isinstance(
            item,
            ast.AsyncFunctionDef,
        )
        and item.name
        == "require_specialist_services_actor"
    )
    helper_block = "\n".join(
        lines[
            helper.lineno - 1:
            helper.end_lineno
        ]
    )

    assert (
        "SpecialistServicesService"
        in helper_block
    )
    assert "SpecialistRepository" not in helper_block
    assert "SpecialistService(" not in helper_block

def test_specialist_services_owns_its_fsm():
    import ast

    services_source = open(
        "handlers/specialist_services.py",
        encoding="utf-8",
    ).read()
    billing_source = open(
        "handlers/billing.py",
        encoding="utf-8",
    ).read()

    services_tree = ast.parse(
        services_source
    )
    billing_tree = ast.parse(
        billing_source
    )

    services_classes = {
        node.name: node
        for node in services_tree.body
        if isinstance(node, ast.ClassDef)
    }
    billing_classes = {
        node.name: node
        for node in billing_tree.body
        if isinstance(node, ast.ClassDef)
    }

    assert (
        "SpecialistServicesFSM"
        in services_classes
    )
    assert (
        "SpecialistCabinetFSM"
        in billing_classes
    )
    assert (
        "SpecialistServicesFSM"
        not in billing_classes
    )

    expected_states = {
        "entering_service_title",
        "entering_service_description",
        "choosing_service_formats",
        "entering_service_area",
        "choosing_service_coverage",
        "entering_service_price",
        "confirming_service",
    }

    def assigned_names(class_node):
        return {
            target.id
            for node in class_node.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }

    assert (
        assigned_names(
            services_classes[
                "SpecialistServicesFSM"
            ]
        )
        == expected_states
    )
    assert not (
        assigned_names(
            billing_classes[
                "SpecialistCabinetFSM"
            ]
        )
        & expected_states
    )

    for node in ast.walk(services_tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in expected_states
        ):
            assert isinstance(
                node.value,
                ast.Name,
            )
            assert (
                node.value.id
                == "SpecialistServicesFSM"
            )


def test_billing_input_helper_is_shared():
    billing_source = open(
        "handlers/billing.py",
        encoding="utf-8",
    ).read()
    common_source = open(
        "handlers/billing_common.py",
        encoding="utf-8",
    ).read()

    assert (
        "def replace_billing_input_screen"
        not in billing_source
    )
    assert (
        "from handlers.billing_common import"
        in billing_source
    )
    assert (
        "async def replace_billing_input_screen"
        in common_source
    )
    assert (
        "from handlers.billing import"
        not in common_source
    )

def test_specialist_services_router_is_independent():
    import ast

    services_source = open(
        "handlers/specialist_services.py",
        encoding="utf-8",
    ).read()
    billing_source = open(
        "handlers/billing.py",
        encoding="utf-8",
    ).read()
    bot_source = open(
        "bot.py",
        encoding="utf-8",
    ).read()

    assert (
        "specialist_services_router = Router()"
        in services_source
    )
    assert (
        "from handlers.billing import"
        not in services_source
    )
    assert (
        "SpecialistServicesService"
        in services_source
    )
    assert "SpecialistRepository(" not in services_source

    moved_names = {
        "SpecialistServicesFSM",
        "require_specialist_services_actor",
        "specialist_services_entry",
        "add_specialist_service",
        "edit_specialist_service",
        "receive_service_title",
        "receive_service_description",
        "skip_service_price",
        "receive_service_price",
        "confirm_specialist_service",
        "pause_specialist_service",
        "ask_delete_specialist_service",
        "delete_specialist_service",
    }

    services_tree = ast.parse(
        services_source
    )
    billing_tree = ast.parse(
        billing_source
    )

    services_names = {
        node.name
        for node in services_tree.body
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
            ),
        )
    }
    billing_names = {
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

    assert moved_names <= services_names
    assert not (
        moved_names & billing_names
    )

    services_position = bot_source.index(
        "dp.include_router(\n"
        "        specialist_services_router"
    )
    billing_position = bot_source.index(
        "dp.include_router(billing_router)"
    )

    assert services_position < billing_position


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["draft", "retry", "cabinet_changed"])
async def test_service_draft_write_is_bound_to_the_form_cabinet(monkeypatch, case):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services import specialist as domain
    from services.specialist_service_delivery import ServiceDelivery

    tenant, user, specialist_id, cabinet_id, profession_id, category_id, row_id = (uuid4() for _ in range(7))
    item = SimpleNamespace(
        id=row_id, title="Монтаж", price_from=None, price_to=None, currency="EUR", status="draft",
        tenant_id=tenant, professional_cabinet_id=cabinet_id, extra_metadata={"existing": True},
    )
    session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    repo = SimpleNamespace(
        session=session, get_by_user_id=AsyncMock(return_value=SimpleNamespace(id=specialist_id)),
        get_active_professional_cabinet=AsyncMock(return_value=SimpleNamespace(
            id=cabinet_id, profession_id=profession_id, category_id=category_id,
        )),
        get_owned_service_item=AsyncMock(return_value=item if case == "retry" else None),
        get_active_category=AsyncMock(return_value=object()),
        get_active_profession=AsyncMock(return_value=SimpleNamespace(category_id=category_id)),
        create_specialist_service_item=AsyncMock(return_value=item),
    )
    audit = AsyncMock()
    monkeypatch.setattr(domain, "EventRepository", lambda _: SimpleNamespace(create_event=audit))
    service = domain.SpecialistService(repo, rate_limit_service=object())
    values = domain.SpecialistServiceItemData(
        tenant_id=tenant, user_id=user, specialist_id=specialist_id, title="Монтаж", description="Монтаж розетки",
        status="draft", expected_cabinet_id=uuid4() if case == "cabinet_changed" else cabinet_id, new_service_id=row_id,
        delivery=ServiceDelivery(("at_client",), "Львів"),
    )
    if case == "cabinet_changed":
        with pytest.raises(domain.SpecialistRegistrationError, match="another cabinet"):
            await service.save_service_item(values)
    else:
        result, mode = await service.save_service_item(values)
        assert result is item and mode == ("replay" if case == "retry" else "create")

    repo.get_active_professional_cabinet.assert_awaited_once_with(
        tenant_id=tenant, specialist_id=specialist_id, for_update=True,
    )
    if case == "draft":
        created = repo.create_specialist_service_item.await_args.kwargs
        assert created["status"] == "draft" and created["new_service_id"] == row_id
        assert created["professional_cabinet_id"] == cabinet_id
        assert item.extra_metadata == {"existing": True, "service_delivery": {"formats": ["at_client"], "area": "Львів"}}
        audit.assert_awaited_once()
        session.commit.assert_awaited_once()
    else:
        repo.create_specialist_service_item.assert_not_awaited()
        audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["preview_publish", "repeat", "toggle_draft", "closed_cabinet"])
async def test_draft_publication_is_explicit_and_idempotent(monkeypatch, case):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services import specialist as domain

    tenant, user, specialist_id, cabinet_id, item_id = (uuid4() for _ in range(5))
    item = SimpleNamespace(id=item_id, status="active" if case == "repeat" else "draft",
                           tenant_id=tenant, professional_cabinet_id=cabinet_id)
    session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    repo = SimpleNamespace(
        session=session, get_by_user_id=AsyncMock(return_value=SimpleNamespace(id=specialist_id)),
        get_owned_service_item=AsyncMock(return_value=item),
        get_active_professional_cabinet=AsyncMock(
            return_value=None if case == "closed_cabinet" else SimpleNamespace(id=cabinet_id),
        ),
        set_specialist_service_item_status=AsyncMock(return_value=item),
    )
    audit = AsyncMock()
    monkeypatch.setattr(domain, "EventRepository", lambda _: SimpleNamespace(create_event=audit))
    service = domain.SpecialistService(repo, rate_limit_service=object())
    kwargs = dict(tenant_id=tenant, user_id=user, specialist_id=specialist_id, service_id=item_id,
                  publish_draft=case != "toggle_draft")
    if case in {"toggle_draft", "closed_cabinet"}:
        with pytest.raises(domain.SpecialistRegistrationError):
            await service.toggle_service_item_status(**kwargs)
    else:
        result, before, after = await service.toggle_service_item_status(**kwargs)
        assert result is item and after == "active"
    if case == "preview_publish":
        repo.set_specialist_service_item_status.assert_awaited_once_with(
            specialist_id=specialist_id, user_id=user, service_id=item_id, status="active",
        )
        audit.assert_awaited_once()
    else:
        repo.set_specialist_service_item_status.assert_not_awaited()
        audit.assert_not_awaited()


def test_service_preview_offers_a_separate_save_draft_action():
    from types import SimpleNamespace
    from uuid import uuid4
    from handlers import specialist_services as ui

    created = ui.service_confirm_keyboard("uk", {"service_mode": "create"})
    assert created.inline_keyboard[0][0].text == "Опублікувати"
    assert created.inline_keyboard[1][0].callback_data == "SPEC_SERVICE_SAVE_DRAFT"
    existing = ui.service_confirm_keyboard("uk", {"service_mode": "edit", "service_status": "active"})
    assert all(row[0].callback_data != "SPEC_SERVICE_SAVE_DRAFT" for row in existing.inline_keyboard)
    draft = SimpleNamespace(id=uuid4(), status="draft")
    rows = ui.specialist_services_keyboard(services=[draft], page=0, total=1, language="uk").inline_keyboard
    assert rows[1][1].callback_data == f"SPEC_SERVICE_DRAFT:{draft.id.hex}"


def test_service_delivery_preserves_concrete_formats_and_legacy_rows():
    from services.specialist_service_delivery import ServiceDelivery, read_service_delivery

    delivery = ServiceDelivery(("remote", "at_client", "remote", "at_provider"), "  Львів   і Винники ")
    assert delivery.formats == ("at_client", "at_provider", "remote")
    assert delivery.area == "Львів і Винники"
    assert read_service_delivery({"service_delivery": delivery.as_metadata(), "other": "value"}) == delivery
    assert ServiceDelivery(("remote",), "Львів").area is None
    assert read_service_delivery({}) is None
    assert read_service_delivery({"service_delivery": {"formats": ["mixed"]}}) is None
    with pytest.raises(ValueError):
        ServiceDelivery(("at_provider",), "")


@pytest.mark.asyncio
@pytest.mark.parametrize("formats", [["remote"], ["at_client", "remote"]])
async def test_service_form_asks_for_area_only_with_in_person_work(monkeypatch, formats):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import specialist_services as ui

    class FakeMessage:
        chat = SimpleNamespace(type="private")
        message_id = 3

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(ui.SpecialistServicesFSM.choosing_service_formats)
    await state.update_data(last_menu_message_id=3, service_language="uk",
                            service_formats=formats, service_area="Старе місто", service_form_cabinet_id="active")
    callback = SimpleNamespace(message=FakeMessage(), from_user=SimpleNamespace(language_code="uk"), answer=AsyncMock())
    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "edit_or_replace_menu_message", AsyncMock(return_value=SimpleNamespace(message_id=4)))

    await ui.finish_service_formats(callback, state)

    if formats == ["remote"]:
        assert await state.get_state() == ui.SpecialistServicesFSM.entering_service_price.state
        assert (await state.get_data())["service_area"] is None
    else:
        assert await state.get_state() == ui.SpecialistServicesFSM.entering_service_area.state
        assert (await state.get_data())["service_area"] == "Старе місто"


def test_public_profile_labels_the_specific_service_and_hides_empty_biography():
    from uuid import uuid4
    from handlers.search import format_public_card
    from services.geo_search import SpecialistPublicCard
    from services.specialist_service_delivery import ServiceDelivery

    card = SpecialistPublicCard(
        specialist_id=uuid4(), professional_cabinet_id=uuid4(), display_name="Тестовий майстер",
        short_description="", city_id=None, work_format="mixed",
        service_titles=["Монтаж", "Стара послуга"],
        service_deliveries=[("Монтаж", ServiceDelivery(("at_client", "remote"), "Львів"))],
    )
    text = format_public_card(card, "uk")
    assert "Монтаж — Виїжджаю до клієнта, Дистанційно · Львів" in text
    assert text.count("Монтаж") == 1
    assert "Стара послуга" in text
    assert "Змішаний" not in text
    assert "Опис" not in text


@pytest.mark.asyncio
async def test_public_service_delivery_is_limited_to_published_services_in_the_cabinet():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from sqlalchemy.dialects import postgresql
    from database.repositories.search import SpecialistSearchRepository

    tenant, specialist, cabinet = uuid4(), uuid4(), uuid4()
    meta = {"service_delivery": {"formats": ["remote"], "area": None}}
    row = ("Консультація", meta, None, None, "EUR", "service")
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))
    result = await SpecialistSearchRepository(session).get_public_services(
        specialist, professional_cabinet_id=cabinet, tenant_id=tenant,
    )
    assert result == [("Консультація", meta)]
    sql = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert {tenant, specialist, cabinet, "active"} <= set(sql.params.values())


def test_public_profile_shows_the_price_and_unit_for_each_service():
    from decimal import Decimal
    from uuid import uuid4

    from database.repositories.search import PublishedSpecialistService
    from handlers.search import format_public_card
    from services.geo_search import SpecialistPublicCard

    card = SpecialistPublicCard(
        specialist_id=uuid4(), professional_cabinet_id=uuid4(), display_name="Test",
        short_description="", city_id=None,
        published_services=[
            PublishedSpecialistService("Монтаж", None, Decimal("25"), Decimal("40"), "EUR", "hour"),
            PublishedSpecialistService("Консультація", None, None, None, "EUR", "service"),
            PublishedSpecialistService("Оцінка", None, Decimal("0"), None, "EUR", "service"),
        ],
    )

    text = format_public_card(card, "uk")

    assert "Монтаж · 25.00–40.00 EUR за годину" in text
    assert "Консультація · За домовленістю" in text
    assert "Оцінка · 0.00 EUR за послугу" in text


def test_my_services_groups_visible_rows_and_uses_stable_item_actions():
    from types import SimpleNamespace
    from uuid import uuid4
    from handlers import specialist_services as ui

    active, draft, paused = [
        SimpleNamespace(id=uuid4(), status=status, title=title, price_from=None, price_to=None)
        for status, title in (("active", "Монтаж"), ("draft", "Заміри"), ("paused", "Ремонт"))
    ]
    services = [active, draft, paused]
    text = ui.format_specialist_services_list(services, page=0, total=3, language="uk")
    assert text.index("Опубліковано") < text.index("Чернетка") < text.index("На паузі")
    assert "Ремонт · За домовленістю" in text
    assert "1/1" not in text
    buttons = {
        button.callback_data: button.text
        for row in ui.specialist_services_keyboard(services=services, page=0, total=3, language="uk").inline_keyboard
        for button in row
    }
    assert f"SPEC_SERVICE_EDIT:{active.id.hex}" in buttons
    assert f"SPEC_SERVICE_DELETE:{draft.id.hex}" in buttons
    assert f"SPEC_SERVICE_PAUSE:{active.id.hex}:paused" in buttons
    assert buttons[f"SPEC_SERVICE_PAUSE:{paused.id.hex}:active"].endswith("Відновити")


@pytest.mark.asyncio
async def test_my_services_groups_at_query_time_before_pagination():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from sqlalchemy.dialects import postgresql
    from database.repositories.specialist import SpecialistRepository

    count = SimpleNamespace(scalar_one=lambda: 0)
    page = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
    session = SimpleNamespace(execute=AsyncMock(side_effect=[count, page]))
    cabinet, specialist = uuid4(), uuid4()
    repository = SpecialistRepository(session)
    assert await repository.list_specialist_services_page(
        specialist_id=specialist, professional_cabinet_id=cabinet, limit=5, offset=5, group_by_status=True,
    ) == (0, [])
    query = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(query)
    assert sql.index("ORDER BY CASE") < sql.index("LIMIT")
    assert {cabinet, specialist, "active", "draft", "paused", "deleted"} <= set(query.params.values())


@pytest.mark.asyncio
async def test_repeat_pause_action_does_not_resume_the_service(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services import specialist as domain

    tenant, user, specialist, cabinet, item_id = (uuid4() for _ in range(5))
    item = SimpleNamespace(id=item_id, status="paused", tenant_id=tenant, professional_cabinet_id=cabinet)
    session = SimpleNamespace(commit=AsyncMock())
    repo = SimpleNamespace(
        session=session, get_by_user_id=AsyncMock(return_value=SimpleNamespace(id=specialist)),
        get_owned_service_item=AsyncMock(return_value=item),
        get_active_professional_cabinet=AsyncMock(return_value=SimpleNamespace(id=cabinet)),
        set_specialist_service_item_status=AsyncMock(),
    )
    audit = AsyncMock()
    monkeypatch.setattr(domain, "EventRepository", lambda _: SimpleNamespace(create_event=audit))
    service = domain.SpecialistService(repo, rate_limit_service=object())
    assert await service.toggle_service_item_status(
        tenant_id=tenant, user_id=user, specialist_id=specialist, service_id=item_id, target_status="paused",
    ) == (item, "paused", "paused")
    repo.set_specialist_service_item_status.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,radius", [("25", 25), ("none", None)])
async def test_travel_radius_step_and_legacy_metadata(monkeypatch, choice, radius):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import specialist_services as ui
    from services.specialist_service_delivery import ServiceDelivery, read_service_delivery

    class FakeMessage:
        chat = SimpleNamespace(type="private")
        from_user = SimpleNamespace(language_code="uk")
        message_id = 3
        text = "Львів і околиці"

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    await state.set_state(ui.SpecialistServicesFSM.entering_service_area)
    await state.update_data(last_menu_message_id=3, service_language="uk",
                            service_formats=["at_client", "remote"], service_form_cabinet_id="active")
    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "replace_billing_input_screen", AsyncMock())
    monkeypatch.setattr(ui, "edit_or_replace_menu_message", AsyncMock(return_value=SimpleNamespace(message_id=4)))
    message = FakeMessage()
    await ui.receive_service_area(message, state)
    assert await state.get_state() == ui.SpecialistServicesFSM.choosing_service_coverage.state
    keyboard = ui.replace_billing_input_screen.await_args.kwargs["reply_markup"]
    assert f"SPEC_SERVICE_COVERAGE:{choice}" in [row[0].callback_data for row in keyboard.inline_keyboard]
    await ui.choose_service_coverage(
        SimpleNamespace(message=message, from_user=message.from_user, answer=AsyncMock(),
                        data=f"SPEC_SERVICE_COVERAGE:{choice}"),
        state,
    )
    assert await state.get_state() == ui.SpecialistServicesFSM.entering_service_price.state
    data = await state.get_data()
    delivery = ServiceDelivery(tuple(data["service_formats"]), data["service_area"], data["service_coverage_radius_km"])
    assert delivery.coverage_radius_km == radius
    raw = delivery.as_metadata()
    assert read_service_delivery({"service_delivery": raw}) == delivery
    if radius is None:
        assert "coverage_radius_km" not in raw
    raw["coverage_radius_km"] = "invalid"
    assert read_service_delivery({"service_delivery": raw}).coverage_radius_km is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_step", [True, False])
async def test_stale_skip_price_recovers_form_without_clearing_it(monkeypatch, stale_step):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import specialist_services as ui

    class FakeMessage:
        chat = SimpleNamespace(type="private")
        message_id = 9 if stale_step else 8
        answer = AsyncMock()

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    step = (ui.SpecialistServicesFSM.choosing_service_coverage
            if stale_step else ui.SpecialistServicesFSM.entering_service_price)
    await state.set_state(step)
    await state.update_data(
        last_menu_message_id=9, service_language="uk", service_form_cabinet_id="cabinet",
        service_title="Фарбування", service_price_from=20, service_coverage_radius_km=25,
    )
    actor_lookup = AsyncMock()
    render = AsyncMock(return_value=SimpleNamespace(message_id=10))
    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "require_specialist_services_actor", actor_lookup)
    monkeypatch.setattr(ui, "edit_or_replace_menu_message", render)
    callback = SimpleNamespace(
        message=FakeMessage(), from_user=SimpleNamespace(id=2, language_code="uk"), answer=AsyncMock(),
    )

    await ui.skip_service_price(callback, state)
    actor_lookup.assert_not_awaited()
    assert await state.get_state() == step.state
    assert (await state.get_data())["service_price_from"] == 20
    keyboard = callback.message.answer.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == "SPEC_SERVICE_REFRESH"

    await ui.recover_service_form(callback, state)
    data = await state.get_data()
    assert data["service_title"] == "Фарбування" and data["service_price_from"] == 20
    assert data["last_menu_message_id"] == 10
    assert await state.get_state() == step.state
    rows = render.await_args.kwargs["reply_markup"].inline_keyboard
    actions = [button.callback_data for row in rows for button in row]
    assert ("SPEC_SERVICE_COVERAGE:25" if stale_step else "SPEC_SERVICE_PRICE_SKIP") in actions


@pytest.mark.asyncio
async def test_service_form_recovery_after_restart_opens_services(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import specialist_services as ui

    class FakeMessage:
        chat = SimpleNamespace(type="private")

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    callback = SimpleNamespace(message=FakeMessage(), answer=AsyncMock())
    entry = AsyncMock()
    monkeypatch.setattr(ui, "Message", FakeMessage)
    monkeypatch.setattr(ui, "specialist_services_entry", entry)
    await ui.recover_service_form(callback, state)
    entry.assert_awaited_once_with(callback, state)
