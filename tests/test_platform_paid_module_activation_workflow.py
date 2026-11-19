"""Local encrypted paid-workflow atomicity; no native acceptance claim."""
# CON_B014_PAID_ACTIVATION_WORKFLOW_V1
import asyncio
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, update

from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.platform_paid_module_activation import (
    PaidModuleActivationRequest, PaidModuleActivationValidationError,
    PaidModuleActivationOperationError,
)
from services.platform_paid_module_activation_workflow import (
    OPERATION, GUARD_KEY, PaidModuleActivationInProgress,
    PlatformPaidModuleActivationWorkflow,
    build_platform_paid_module_activation_workflow, activation_payload,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW, count
from test_platform_module_bank_transfer import bank_case, request as bank_request
from test_platform_paid_module_activation import paid_case
from test_platform_manual_module_access_workflow import workflow_case


@pytest.fixture
def paid_workflow_case(paid_case, workflow_case):
    assert paid_case is workflow_case
    c = paid_case
    c.paid_workflow = PlatformPaidModuleActivationWorkflow(
        session=c.session,
        activation_service=c.paid_service,
        idempotency_service=c.idempotency,
    )
    return c


def request(c, *, policy="REQUIRE_SUBSCRIPTION", **changes):
    return PaidModuleActivationRequest(bank_request(c, **changes), policy)


async def run(c, *, key="paid-activation-key", policy="REQUIRE_SUBSCRIPTION", **changes):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.paid_workflow.create(
        actor=c.actor, request=request(c, policy=policy, **changes),
        idempotency_key=key, trace_id="paid-workflow-test",
    )


def counts(c):
    return (
        count(c, c.payment_table), count(c, c.entitlements),
        count(c, c.audits), count(c, c.receipts),
    )


@pytest.mark.asyncio
async def test_one_commit_contains_payment_access_audits_and_encrypted_receipt(
    paid_workflow_case,
):
    c = paid_workflow_case
    result = await run(c)
    assert c.commits == 1
    assert counts(c) == (1, 2, 2, 1)
    receipt = c.sync.execute(select(c.receipts)).mappings().one()
    assert receipt["tenant_id"] == c.actor.tenant_id
    assert receipt["principal_id"] == c.actor.user_id
    assert receipt["operation"] == OPERATION
    assert receipt["status"] == "completed" and receipt["response_status"] == 201
    assert "paid-activation-key" not in str(dict(receipt))
    assert b"Explicit bank transfer reference" not in receipt["response_ciphertext"]
    saved = c.idempotency.response_codec.decrypt(receipt["response_ciphertext"])
    assert saved["result"]["payment_result"]["payment"]["amount"] == "99.90"
    assert saved["result"]["entitlement"]["id"] == str(result.entitlement.id)
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_replay_preserves_snapshot_without_payment_or_access_reissue(
    paid_workflow_case,
):
    c = paid_workflow_case
    c.paid_service.record_and_activate = AsyncMock(
        wraps=c.paid_service.record_and_activate,
    )
    first = await run(c)
    c.sync.execute(update(c.plan_table).values(price=Decimal("199.90"), quota_limit=99))
    c.sync.execute(
        update(c.entitlements).where(c.entitlements.c.id == first.entitlement.id)
        .values(status="EXPIRED", row_version=2)
    )
    c.sync.commit()
    second = await run(c)

    assert second == first
    assert counts(c) == (1, 2, 2, 1)
    assert c.paid_service.record_and_activate.await_count == 1
    actual = c.sync.execute(
        select(c.entitlements).where(c.entitlements.c.id == first.entitlement.id)
    ).mappings().one()
    assert actual["status"] == "EXPIRED" and actual["row_version"] == 2
    assert second.entitlement.quota_override == 25


@pytest.mark.asyncio
async def test_equivalent_amount_representation_uses_same_canonical_request(
    paid_workflow_case,
):
    c = paid_workflow_case
    first = await run(c)
    assert await run(c, amount=Decimal("99.9000")) == first
    assert counts(c) == (1, 2, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"amount": Decimal("100.00")},
    {"tenant_id": uuid4()},
    {"plan_id": uuid4()},
    {"period_end": NOW + timedelta(days=31)},
    {"payment_reference": "A different transfer"},
    {"policy": "FALLBACK_FREE_IF_QUOTA_REMAINS"},
])
async def test_changed_payload_with_same_key_is_conflict_without_second_payment(
    paid_workflow_case, change,
):
    c = paid_workflow_case
    await run(c)
    with pytest.raises(ApiIdempotencyKeyReusedError):
        await run(c, **change)
    assert counts(c) == (1, 2, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["complete", "cancel", "revoke", "commit", "early_commit"])
async def test_completion_failures_roll_back_every_local_write(paid_workflow_case, failure):
    c = paid_workflow_case
    original = c.idempotency.complete

    async def failing(**kwargs):
        receipt = await original(**kwargs)
        if failure == "complete":
            raise RuntimeError("Private receipt completion fault")
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "revoke":
            c.sync.execute(update(c.roles).values(status="revoked"))
        if failure == "early_commit":
            c.sync.commit()
        return receipt

    c.idempotency.complete = AsyncMock(side_effect=failing)
    c.fail_commit = failure == "commit"
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else SubscriptionAdminDenied if failure == "revoke"
        else PaidModuleActivationOperationError
    )
    with pytest.raises(expected):
        await run(c)
    assert counts(c) == (0, 1, 0, 0)
    assert c.commits == 0
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_processing_receipt_does_not_activate_or_record_payment(paid_workflow_case):
    c = paid_workflow_case
    await c.idempotency.reserve(
        tenant_id=c.actor.tenant_id, principal_type="user",
        principal_id=c.actor.user_id, operation=OPERATION,
        idempotency_key="pending-paid",
        payload=activation_payload(request(c), as_of=NOW), now=NOW,
    )
    c.sync.commit()
    with pytest.raises(PaidModuleActivationInProgress):
        await run(c, key="pending-paid")
    assert counts(c) == (0, 1, 0, 1)


@pytest.mark.asyncio
async def test_replay_requires_current_platform_administrator(paid_workflow_case):
    c = paid_workflow_case
    await run(c)
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    with pytest.raises(SubscriptionAdminDenied):
        await run(c)
    assert counts(c) == (1, 2, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tenant", "amount", "boolean_quota", "extra_field"])
async def test_corrupt_receipt_context_fails_closed(paid_workflow_case, failure):
    c = paid_workflow_case
    await run(c)
    receipt = c.sync.execute(select(c.receipts)).mappings().one()
    saved = c.idempotency.response_codec.decrypt(receipt["response_ciphertext"])
    if failure == "tenant":
        saved["result"]["entitlement"]["tenant_id"] = str(c.actor.tenant_id)
    elif failure == "amount":
        saved["result"]["payment_result"]["payment"]["amount"] = "1.00"
    elif failure == "boolean_quota":
        saved["result"]["payment_result"]["payment"]["plan"]["quota_limit"] = True
    else:
        saved["unexpected"] = "not-accepted"
    c.sync.execute(update(c.receipts).values(
        response_ciphertext=c.idempotency.response_codec.encrypt(saved),
    ))
    c.sync.commit()
    with pytest.raises(PaidModuleActivationOperationError):
        await run(c)
    assert counts(c) == (1, 2, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", " ", True, "x" * 256])
async def test_invalid_key_has_no_financial_effect(paid_workflow_case, key):
    c = paid_workflow_case
    with pytest.raises(PaidModuleActivationValidationError):
        await run(c, key=key)
    assert counts(c) == (0, 1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, limit", [
    ("LIMITED", 0), ("LIMITED", 2**63 - 1), ("UNLIMITED", None),
])
async def test_replay_preserves_exact_limits_and_nullable_end(
    paid_workflow_case, mode, limit,
):
    c = paid_workflow_case
    c.sync.execute(update(c.plan_table).values(quota_mode=mode, quota_limit=limit))
    c.sync.commit()
    first = await run(c, period_end=None)
    assert await run(c, period_end=None) == first
    assert first.entitlement.quota_override == limit
    assert first.entitlement.valid_until is None


def test_factory_uses_shared_session_without_opening_connection(paid_workflow_case):
    c = paid_workflow_case
    before = c.session.executions
    workflow = build_platform_paid_module_activation_workflow(
        c.session,
        idempotency_encryption_key=Fernet.generate_key().decode("ascii"),
    )
    assert workflow.service.session is c.session
    assert workflow.idempotency.repository.session is c.session
    assert c.session.executions == before
