"""Local final-commit and retry tests; no native PostgreSQL claim."""
# CON_B016_PROVIDER_NOTIFICATION_WORKFLOW_V1
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import update

from services.platform_payment_notifications import (
    PaymentNotificationRejected,
)
from services.platform_provider_activation import (
    ProviderActivationOperationError,
)
from services.platform_provider_notification_workflow import (
    GUARD_KEY, PlatformProviderNotificationWorkflow,
    ProviderNotificationWorkflowError,
    build_platform_provider_notification_workflow,
)
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_bank_transfer import bank_case
from test_platform_provider_activation import (
    notification_case, counts, payment,
)
from test_platform_payment_notifications import body


@pytest.fixture
def notification_workflow_case(notification_case):
    c = notification_case
    c.workflow_commits = 0
    c.fail_before_commit = False
    c.fail_after_commit = False

    async def commit():
        c.sync.flush()
        if c.fail_before_commit:
            raise RuntimeError("private database commit detail")
        c.sync.commit()
        c.workflow_commits += 1
        if c.fail_after_commit:
            raise RuntimeError("private lost acknowledgement detail")

    c.session.commit = commit
    c.notification_workflow = PlatformProviderNotificationWorkflow(
        session=c.session, activation_service=c.provider_service,
    )
    return c


def request_body(c, **changes):
    return body(**{
        "server_payment_id": str(c.pending["id"]),
        "provider_payment_id": c.pending["provider_payment_id"],
        "amount": "99.90",
        "currency": "EUR",
        "paid_at": NOW.isoformat(),
        **changes,
    })


async def run(c, *, raw=None, headers=None, **changes):
    if not c.sync.in_transaction():
        c.sync.begin()
    raw = request_body(c, **changes) if raw is None else raw
    return await c.notification_workflow.handle(
        provider_code=c.adapter.provider_code,
        raw_body=raw,
        headers=c.adapter.headers(raw) if headers is None else headers,
        trace_id="provider-workflow-test",
    )


@pytest.mark.asyncio
async def test_one_commit_completes_payment_access_audits_and_receipt(
    notification_workflow_case,
):
    c = notification_workflow_case
    result = await run(c)
    assert c.workflow_commits == 1
    assert c.sync.in_transaction() is False
    assert result.replayed is False
    assert counts(c) == (1, 2, 2)
    assert payment(c)["status"] == "paid"
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_repeated_delivery_returns_original_without_additional_mutations(
    notification_workflow_case,
):
    c = notification_workflow_case
    first = await run(c)
    original_metadata = payment(c)["metadata"]
    second = await run(c, event_id="another-provider-delivery")
    assert c.workflow_commits == 2
    assert second.replayed is True
    assert replace(first, replayed=True) == second
    assert counts(c) == (1, 2, 2)
    assert payment(c)["metadata"] == original_metadata


@pytest.mark.asyncio
async def test_commit_failure_rolls_back_all_changes_and_retry_can_complete(
    notification_workflow_case,
):
    c = notification_workflow_case
    c.fail_before_commit = True
    with pytest.raises(ProviderNotificationWorkflowError) as caught:
        await run(c)
    assert "private database commit detail" not in str(caught.value)
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"
    assert payment(c)["metadata"] == c.pending["metadata"]
    assert GUARD_KEY not in c.sync.info

    c.fail_before_commit = False
    result = await run(c)
    assert result.replayed is False
    assert c.workflow_commits == 1
    assert counts(c) == (1, 2, 2)


@pytest.mark.asyncio
async def test_lost_reply_after_commit_replays_persisted_activation(
    notification_workflow_case,
):
    c = notification_workflow_case
    c.fail_after_commit = True
    with pytest.raises(ProviderNotificationWorkflowError) as caught:
        await run(c)
    assert "private lost acknowledgement detail" not in str(caught.value)
    assert c.workflow_commits == 1
    assert c.sync.in_transaction() is False
    saved_metadata = payment(c)["metadata"]
    assert counts(c) == (1, 2, 2)

    c.fail_after_commit = False
    result = await run(c, event_id="delivery-after-lost-reply")
    assert result.replayed is True
    assert c.workflow_commits == 2
    assert counts(c) == (1, 2, 2)
    assert payment(c)["metadata"] == saved_metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing_signature", "tampered_body", "empty_body"])
async def test_unverified_request_never_calls_activation_or_payment_sql(
    notification_workflow_case, invalid,
):
    c = notification_workflow_case
    c.provider_service.process = AsyncMock(wraps=c.provider_service.process)
    original = request_body(c)
    if invalid == "missing_signature":
        raw, headers = original, ()
    elif invalid == "tampered_body":
        raw, headers = request_body(c, amount="100.00"), c.adapter.headers(original)
    else:
        raw, headers = b"", ()
    before = c.session.executions
    with pytest.raises(PaymentNotificationRejected):
        await run(c, raw=raw, headers=headers)
    c.provider_service.process.assert_not_awaited()
    assert c.session.executions == before
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_verified_wrong_amount_is_not_committed(notification_workflow_case):
    c = notification_workflow_case
    with pytest.raises(PaymentNotificationRejected):
        await run(c, amount="100.00")
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["verification", "activation", "commit"])
async def test_cancellation_keeps_no_partial_activation(
    notification_workflow_case, stage,
):
    c = notification_workflow_case
    if stage == "verification":
        c.adapter.verify = AsyncMock(side_effect=asyncio.CancelledError())
    elif stage == "commit":
        c.session.commit = AsyncMock(side_effect=asyncio.CancelledError())
    else:
        original = c.events.create_event

        async def cancel_after_write(**kwargs):
            result = await original(**kwargs)
            if kwargs["event_type"] == "platform_module_access_activated":
                raise asyncio.CancelledError()
            return result

        c.events.create_event = AsyncMock(side_effect=cancel_after_write)

    with pytest.raises(asyncio.CancelledError):
        await run(c)
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_swallowed_early_commit_cannot_publish_partial_state(
    notification_workflow_case,
):
    c = notification_workflow_case
    original = c.events.create_event

    async def early_commit(**kwargs):
        result = await original(**kwargs)
        try:
            c.sync.commit()
        except ProviderActivationOperationError:
            pass
        return result

    c.events.create_event = AsyncMock(side_effect=early_commit)
    with pytest.raises(ProviderActivationOperationError):
        await run(c)
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"


@pytest.mark.asyncio
async def test_returned_result_must_match_persistent_completion(
    notification_workflow_case,
):
    c = notification_workflow_case
    original = c.provider_service.process

    async def changed_result(**kwargs):
        result = await original(**kwargs)
        return replace(result, access_audit_event_id=uuid4())

    c.provider_service.process = changed_result
    with pytest.raises(ProviderNotificationWorkflowError):
        await run(c)
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)


@pytest.mark.asyncio
async def test_late_payment_change_is_rejected_before_commit(
    notification_workflow_case,
):
    c = notification_workflow_case
    original = c.provider_service.process

    async def refund_after_service(**kwargs):
        result = await original(**kwargs)
        c.sync.execute(update(c.payment_table).values(status="refunded"))
        return result

    c.provider_service.process = refund_after_service
    with pytest.raises(ProviderActivationOperationError):
        await run(c)
    assert c.workflow_commits == 0
    assert counts(c) == (1, 1, 0)
    assert payment(c)["status"] == "pending"


def test_factory_does_not_open_connections_or_select_a_provider(
    notification_workflow_case,
):
    c = notification_workflow_case
    before = c.session.executions
    workflow = build_platform_provider_notification_workflow(
        session=c.session, gateway=c.gateway, now_provider=lambda: NOW,
    )
    assert workflow.gateway is c.gateway
    assert c.session.executions == before
    assert c.workflow_commits == 0
