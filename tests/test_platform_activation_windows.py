"""Local activation overlap, rollback, replay and HTTP regression tests."""
# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, update

from api.routes import platform_manual_module_access as manual_routes
from api.routes import platform_paid_module_activation as paid_routes
from api.settings import ApiConfigurationError
from database.repositories.platform_manual_module_access import EntitlementWindowConflict
from services.platform_manual_module_access import (
    ManualModuleAccessConflict, ManualModuleAccessOperationError,
    PlatformManualModuleAccessService,
    build_platform_manual_module_access_service,
)
from services.platform_manual_module_access_workflow import (
    build_platform_manual_module_access_workflow,
)
from services.platform_paid_module_activation import (
    PaidModuleActivationConflict, PaidModuleActivationOperationError,
    build_platform_paid_module_activation_service,
)
from services.platform_paid_module_activation_workflow import (
    build_platform_paid_module_activation_workflow,
)
from services.platform_provider_activation import (
    ProviderActivationConflict, ProviderActivationOperationError,
    build_platform_provider_activation_service,
)
from services.platform_provider_notification_workflow import (
    build_platform_provider_notification_workflow,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW, grant
from test_platform_module_bank_transfer import bank_case
from test_platform_paid_module_activation import paid_case, activate
from test_platform_manual_module_access_workflow import workflow_case
from test_platform_paid_module_activation_workflow import paid_workflow_case
from test_platform_manual_module_access_http import manual_http, post as manual_post
from test_platform_paid_module_activation_http import paid_http, post as paid_post
from test_platform_provider_activation import notification_case, payment
from test_platform_provider_notification_workflow import (
    notification_workflow_case, run as provider_run,
)
from test_platform_non_free_window_guard import existing


def facts(c):
    tables = [c.entitlements, c.audits]
    for name in ("payment_table", "receipts"):
        if hasattr(c, name):
            tables.append(getattr(c, name))
    return {
        table.name: [
            dict(row) for row in c.sync.execute(
                select(table).order_by(table.c.id)
            ).mappings().all()
        ]
        for table in tables
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,limit", [("LIMITED", 25), ("UNLIMITED", None)])
async def test_manual_overlap_writes_neither_access_nor_audit(access_case, mode, limit):
    c = access_case
    existing(c)
    before = facts(c)
    with pytest.raises(ManualModuleAccessConflict):
        await grant(c, quota_mode=mode, quota_limit=limit)
    assert facts(c) == before


@pytest.mark.asyncio
async def test_paid_overlap_rolls_back_received_payment_access_and_audit(paid_case):
    c = paid_case
    existing(c)
    before = facts(c)
    with pytest.raises(PaidModuleActivationConflict):
        await activate(c)
    assert facts(c) == before


@pytest.mark.asyncio
async def test_provider_overlap_restores_pending_payment_and_has_no_commit(
    notification_workflow_case,
):
    c = notification_workflow_case
    existing(c)
    before = facts(c)
    with pytest.raises(ProviderActivationConflict):
        await provider_run(c)
    assert c.workflow_commits == 0
    assert payment(c)["status"] == "pending"
    assert payment(c)["metadata"] == c.pending["metadata"]
    assert facts(c) == before


@pytest.mark.asyncio
async def test_nonoverlapping_future_manual_period_keeps_existing_rows(access_case):
    c = access_case
    previous = existing(c)
    before = facts(c)["module_entitlements"]
    transaction = c.sync.get_transaction()
    result = await grant(
        c, valid_from=previous["valid_until"],
        valid_until=previous["valid_until"] + timedelta(days=1),
    )
    assert c.sync.get_transaction() is transaction
    after = facts(c)["module_entitlements"]
    assert [row for row in after if row["id"] != result.entitlement.id] == before
    assert result.entitlement.valid_from == previous["valid_until"]
    c.sync.rollback()
    assert facts(c)["module_entitlements"] == before


@pytest.mark.asyncio
async def test_configured_grace_prevents_manual_activation_before_grace_end(access_case):
    c = access_case
    existing(
        c, valid_from=NOW - timedelta(days=1),
        valid_until=NOW - timedelta(seconds=10),
    )
    c.service = PlatformManualModuleAccessService(
        session=c.session, repository=c.access_repository,
        admin_policy=c.policy, events=c.events,
        now_provider=lambda: NOW, grace_period_seconds=60,
    )
    before = facts(c)
    with pytest.raises(ManualModuleAccessConflict):
        await grant(c)
    assert facts(c) == before


@pytest.mark.asyncio
async def test_configured_grace_is_used_by_shared_payment_activation(paid_case):
    c = paid_case
    existing(
        c, valid_from=NOW - timedelta(days=1),
        valid_until=NOW - timedelta(seconds=10),
    )
    from services.platform_subscription_activation import PlatformSubscriptionService
    current = c.paid_service.subscription
    c.paid_service.subscription = PlatformSubscriptionService(
        session=c.session, repository=c.paid_repository, events=c.events,
        payment_source=current.source,
        now_provider=lambda: NOW, grace_period_seconds=60,
    )
    before = facts(c)
    with pytest.raises(PaidModuleActivationConflict):
        await activate(c)
    assert facts(c) == before


async def check_http_collision_and_replay(c, post, repository):
    first = await post(c)
    assert first.status_code == 201, first.text
    before = facts(c)
    commits = c.commits

    second = await post(c, key="another-activation-command")
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "ENTITLEMENT_CONFLICT"
    assert second.headers["cache-control"] == "private, no-store"
    assert second.headers["pragma"] == "no-cache"
    assert facts(c) == before
    assert c.commits == commits

    repository.assert_non_free_window_available = AsyncMock(
        side_effect=EntitlementWindowConflict("must not run during replay"),
    )
    replay = await post(c)
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()
    repository.assert_non_free_window_available.assert_not_awaited()
    assert facts(c) == before


@pytest.mark.asyncio
async def test_manual_http_409_rolls_back_new_receipt_and_preserves_replay(manual_http):
    c = manual_http
    await check_http_collision_and_replay(c, manual_post, c.access_repository)


@pytest.mark.asyncio
async def test_paid_http_409_rolls_back_new_payment_receipt_and_preserves_replay(paid_http):
    c = paid_http
    await check_http_collision_and_replay(c, paid_post, c.paid_repository)


@pytest.mark.asyncio
async def test_provider_replay_does_not_attempt_a_second_activation(
    notification_workflow_case,
):
    c = notification_workflow_case
    first = await provider_run(c)
    before = facts(c)
    c.provider_repository.assert_non_free_window_available = AsyncMock(
        side_effect=EntitlementWindowConflict("must not run during replay"),
    )
    replay = await provider_run(c, event_id="another-confirmed-delivery")
    assert replay.replayed
    assert replay.entitlement == first.entitlement
    assert replay.payment_audit_event_id == first.payment_audit_event_id
    assert replay.access_audit_event_id == first.access_audit_event_id
    c.provider_repository.assert_non_free_window_available.assert_not_awaited()
    assert facts(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "paid"])
async def test_administrator_is_rechecked_after_waiting_for_the_window(
    request, kind,
):
    c = request.getfixturevalue("access_case" if kind == "manual" else "paid_case")
    repository = c.access_repository if kind == "manual" else c.paid_repository
    original = repository.assert_non_free_window_available
    before = facts(c)

    async def revoke_after_window(**kwargs):
        result = await original(**kwargs)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return result

    repository.assert_non_free_window_available = revoke_after_window
    repository.insert_access = AsyncMock(wraps=repository.insert_access)
    with pytest.raises(SubscriptionAdminDenied):
        await (grant(c) if kind == "manual" else activate(c))
    repository.insert_access.assert_not_awaited()
    assert facts(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "paid", "provider"])
@pytest.mark.parametrize("failure", ["false", "cancel"])
async def test_unverified_window_or_cancellation_cannot_publish_partial_state(
    request, kind, failure,
):
    fixture = {
        "manual": "access_case",
        "paid": "paid_case",
        "provider": "notification_workflow_case",
    }[kind]
    c = request.getfixturevalue(fixture)
    repository = {
        "manual": lambda: c.access_repository,
        "paid": lambda: c.paid_repository,
        "provider": lambda: c.provider_repository,
    }[kind]()
    before = facts(c)
    repository.assert_non_free_window_available = AsyncMock(
        **(
            {"return_value": False} if failure == "false"
            else {"side_effect": asyncio.CancelledError()}
        )
    )
    expected = asyncio.CancelledError if failure == "cancel" else {
        "manual": ManualModuleAccessOperationError,
        "paid": PaidModuleActivationOperationError,
        "provider": ProviderActivationOperationError,
    }[kind]
    with pytest.raises(expected):
        if kind == "manual":
            await grant(c)
        elif kind == "paid":
            await activate(c)
        else:
            await provider_run(c)
    assert facts(c) == before


@pytest.mark.parametrize("seconds", [True, -1, 10**100])
def test_invalid_server_grace_is_rejected_without_sql(notification_case, seconds):
    c = notification_case
    before = c.session.executions
    builders = [
        lambda: build_platform_manual_module_access_service(
            c.session, grace_period_seconds=seconds,
        ),
        lambda: build_platform_paid_module_activation_service(
            c.session, grace_period_seconds=seconds,
        ),
        lambda: build_platform_provider_activation_service(
            session=c.session, gateway=c.gateway,
            grace_period_seconds=seconds,
        ),
    ]
    for builder in builders:
        with pytest.raises(ValueError):
            builder()
    assert c.session.executions == before


def test_workflow_factories_forward_grace_without_opening_connections(
    notification_workflow_case,
):
    c = notification_workflow_case
    before = c.session.executions
    key = Fernet.generate_key().decode("ascii")
    manual = build_platform_manual_module_access_workflow(
        c.session, idempotency_encryption_key=key, grace_period_seconds=72,
    )
    paid = build_platform_paid_module_activation_workflow(
        c.session, idempotency_encryption_key=key, grace_period_seconds=72,
    )
    provider = build_platform_provider_notification_workflow(
        session=c.session, gateway=c.gateway, grace_period_seconds=72,
    )
    assert manual.service.grace_period_seconds == 72
    assert paid.service.subscription.grace_period_seconds == 72
    assert provider.service.subscription.grace_period_seconds == 72
    assert c.session.executions == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "paid"])
@pytest.mark.parametrize("invalid", [False, True])
async def test_http_factory_uses_server_grace_or_returns_safe_503(
    monkeypatch, kind, invalid,
):
    routes = manual_routes if kind == "manual" else paid_routes
    builder_name = (
        "build_platform_manual_module_access_workflow" if kind == "manual"
        else "build_platform_paid_module_activation_workflow"
    )
    factory = (
        routes.get_manual_module_access_workflow if kind == "manual"
        else routes.get_paid_activation_workflow
    )
    selected = object()
    builder = Mock(return_value=selected)
    monkeypatch.setattr(routes, builder_name, builder)
    monkeypatch.setattr(
        routes.ApiIdempotencySettings, "from_env",
        staticmethod(lambda: NS(encryption_key="local-test-config")),
    )

    def settings():
        if invalid:
            raise ApiConfigurationError("private invalid grace configuration")
        return NS(grace_period_seconds=72)

    monkeypatch.setattr(
        routes.ApiSubscriptionSettings, "from_env", staticmethod(settings),
    )
    session = NS(in_transaction=lambda: True)
    if invalid:
        from api.errors import ApiHttpError
        with pytest.raises(ApiHttpError) as caught:
            await factory(session=session, _actor=None, _key="local-test-key")
        assert caught.value.status_code == 503
        assert "private invalid grace configuration" not in str(caught.value)
        builder.assert_not_called()
    else:
        result = await factory(session=session, _actor=None, _key="local-test-key")
        assert result is selected
        builder.assert_called_once_with(
            session,
            idempotency_encryption_key="local-test-config",
            grace_period_seconds=72,
        )
