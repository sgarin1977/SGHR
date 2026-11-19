"""Local atomic lifecycle, encrypted replay and commit-failure tests."""
# CON_B017_LIFECYCLE_WORKFLOW_V1
import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from database.repositories.platform_entitlement_lifecycle_workflow import (
    PlatformEntitlementWorkflowRepository,
)
from services.api_idempotency import ApiIdempotencyKeyReusedError
from services.platform_entitlement_lifecycle import (
    EntitlementSuspendRequest, EntitlementResumeRequest, EntitlementRevokeRequest,
    EntitlementLifecycleConflict, EntitlementLifecycleOperationError,
)
from services.platform_entitlement_period import (
    EntitlementPeriodRequest, PlatformEntitlementPeriodService,
)
from services.platform_entitlement_lifecycle_workflow import (
    GUARD_KEY, OPERATION, PlatformEntitlementLifecycleWorkflow,
    EntitlementLifecycleInProgress,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_entitlement_lifecycle import (
    lifecycle_case, seed, stored, audits,
)
from test_platform_entitlement_period import period_case
from test_platform_manual_module_access_workflow import workflow_case


class LocalWorkflowRepository(PlatformEntitlementWorkflowRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


@pytest.fixture
def lifecycle_workflow_case(period_case, workflow_case):
    assert period_case is workflow_case
    c = period_case
    repository = LocalWorkflowRepository(c.session)
    for name in ("table", "tenants", "modules", "suites", "suite_modules"):
        setattr(repository, name, getattr(c.period_repository, name))
    repository.audits = c.audits
    c.lifecycle_workflow_service = PlatformEntitlementPeriodService(
        session=c.session, repository=repository,
        admin_policy=c.policy, events=c.events, now_provider=lambda: NOW,
    )
    c.lifecycle_workflow = PlatformEntitlementLifecycleWorkflow(
        session=c.session, period_service=c.lifecycle_workflow_service,
        idempotency_service=c.idempotency,
    )
    return c


def request(before, action, **changes):
    values = {
        "tenant_id": before["tenant_id"],
        "entitlement_id": before["id"],
        "expected_row_version": before["row_version"],
        "reason": "Explicit lifecycle workflow reason",
    }
    if action == "PERIOD":
        values["valid_until"] = NOW + timedelta(days=60)
    values.update(changes)
    return {
        "SUSPEND": EntitlementSuspendRequest,
        "RESUME": EntitlementResumeRequest,
        "REVOKE": EntitlementRevokeRequest,
        "PERIOD": EntitlementPeriodRequest,
    }[action](**values)


async def run(c, before, *, action="SUSPEND", key="lifecycle-key", **changes):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.lifecycle_workflow.execute(
        actor=c.actor, action=action, request=request(before, action, **changes),
        idempotency_key=key, trace_id="lifecycle-workflow-test",
    )


def receipts(c):
    return c.sync.execute(select(c.receipts)).mappings().all()


@pytest.mark.asyncio
@pytest.mark.parametrize("action,initial,target", [
    ("SUSPEND", "ACTIVE", "SUSPENDED"),
    ("RESUME", "SUSPENDED", "ACTIVE"),
    ("REVOKE", "ACTIVE", "CANCELLED"),
    ("PERIOD", "ACTIVE", "ACTIVE"),
])
async def test_one_commit_contains_change_audit_and_encrypted_receipt(
    lifecycle_workflow_case, action, initial, target,
):
    c = lifecycle_workflow_case
    before = seed(c, status=initial)
    result = await run(c, before, action=action)
    assert c.commits == 1
    assert c.sync.in_transaction() is False
    assert result.changed is True
    assert result.entitlement.status == target
    assert result.entitlement.row_version == 2
    assert len(audits(c)) == 1
    record = receipts(c)[0]
    assert record["tenant_id"] == c.actor.tenant_id
    assert record["principal_id"] == c.actor.user_id
    assert record["operation"] == OPERATION
    assert record["status"] == "completed" and record["response_status"] == 200
    assert b"Explicit lifecycle workflow reason" not in record["response_ciphertext"]
    saved = c.idempotency.response_codec.decrypt(record["response_ciphertext"])
    assert saved["command"]["tenant_id"] == str(c.target)
    assert saved["result"]["entitlement"]["id"] == str(before["id"])
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_replay_returns_original_without_restoring_current_resource(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    original = c.lifecycle_workflow_service.suspend
    c.lifecycle_workflow_service.suspend = AsyncMock(wraps=original)
    first = await run(c, before)
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == before["id"],
    ).values(status="CANCELLED", row_version=3))
    c.sync.commit()
    second = await run(c, before)
    assert second == first
    assert c.lifecycle_workflow_service.suspend.await_count == 1
    assert stored(c, before["id"])["status"] == "CANCELLED"
    assert stored(c, before["id"])["row_version"] == 3
    assert len(audits(c)) == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"reason": "Changed request"},
    {"expected_row_version": 2},
    {"entitlement_id": uuid4()},
])
async def test_reused_key_with_changed_payload_conflicts_before_second_mutation(
    lifecycle_workflow_case, changes,
):
    c = lifecycle_workflow_case
    before = seed(c)
    await run(c, before)
    with pytest.raises(ApiIdempotencyKeyReusedError):
        await run(c, before, **changes)
    assert stored(c, before["id"])["row_version"] == 2
    assert len(audits(c)) == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_changed_action_with_same_key_conflicts(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    await run(c, before)
    with pytest.raises(ApiIdempotencyKeyReusedError):
        await run(c, before, action="RESUME")
    assert len(audits(c)) == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_no_key_uses_version_control_without_creating_receipts(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    c.lifecycle_workflow = PlatformEntitlementLifecycleWorkflow(
        session=c.session, period_service=c.lifecycle_workflow_service,
    )
    before = seed(c)
    await run(c, before, key=None)
    assert c.commits == 1
    assert len(receipts(c)) == 0 and len(audits(c)) == 1
    with pytest.raises(EntitlementLifecycleConflict):
        await run(c, before, key=None)
    assert stored(c, before["id"])["row_version"] == 2
    assert len(receipts(c)) == 0 and len(audits(c)) == 1


@pytest.mark.asyncio
async def test_current_noop_is_stored_without_audit_or_version_increment(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c, status="SUSPENDED", row_version=3)
    first = await run(c, before)
    second = await run(c, before)
    assert first == second
    assert first.changed is False and first.audit_event_id is None
    assert stored(c, before["id"]) == before
    assert len(audits(c)) == 0 and len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_commit_failure_rolls_back_change_audit_and_receipt(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    c.fail_commit = True
    with pytest.raises(EntitlementLifecycleOperationError):
        await run(c, before)
    assert c.commits == 0
    assert stored(c, before["id"]) == before
    assert audits(c) == [] and receipts(c) == []
    c.fail_commit = False
    result = await run(c, before)
    assert result.changed is True
    assert c.commits == 1
    assert len(audits(c)) == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_lost_reply_after_commit_replays_without_second_change(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    original_commit = c.session.commit

    async def lost_reply():
        await original_commit()
        raise RuntimeError("Private lost acknowledgement detail")

    c.session.commit = lost_reply
    with pytest.raises(EntitlementLifecycleOperationError):
        await run(c, before)
    assert c.commits == 1
    assert stored(c, before["id"])["row_version"] == 2
    c.session.commit = original_commit
    replay = await run(c, before)
    assert replay.entitlement.row_version == 2
    assert c.commits == 2
    assert len(audits(c)) == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["complete", "audit", "cancel"])
async def test_partial_completion_rolls_back_all_local_rows(lifecycle_workflow_case, failure):
    c = lifecycle_workflow_case
    before = seed(c)
    if failure == "complete":
        original = c.idempotency.complete

        async def fail(**kwargs):
            await original(**kwargs)
            raise RuntimeError("Private completion detail")

        c.idempotency.complete = fail
    else:
        original = c.events.create_event

        async def fail(**kwargs):
            await original(**kwargs)
            if failure == "cancel":
                raise asyncio.CancelledError()
            raise RuntimeError("Private audit detail")

        c.events.create_event = fail
    expected = asyncio.CancelledError if failure == "cancel" else EntitlementLifecycleOperationError
    with pytest.raises(expected):
        await run(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == [] and receipts(c) == []
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_replay_requires_current_canonical_admin_authority(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    await run(c, before)
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    with pytest.raises(SubscriptionAdminDenied):
        await run(c, before)
    assert len(audits(c)) == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_authority_loss_after_receipt_completion_rolls_back_everything(
    lifecycle_workflow_case,
):
    c = lifecycle_workflow_case
    before = seed(c)
    original = c.idempotency.complete

    async def revoked(**kwargs):
        result = await original(**kwargs)
        c.sync.execute(update(c.roles).values(status="revoked"))
        return result

    c.idempotency.complete = revoked
    with pytest.raises(SubscriptionAdminDenied):
        await run(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == [] and receipts(c) == []


@pytest.mark.asyncio
async def test_processing_receipt_does_not_trigger_another_action(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    await run(c, before)
    c.sync.execute(update(c.receipts).values(
        status="processing", response_status=None,
        response_ciphertext=None, completed_at=None,
    ))
    c.sync.commit()
    with pytest.raises(EntitlementLifecycleInProgress):
        await run(c, before)
    assert stored(c, before["id"])["row_version"] == 2
    assert len(audits(c)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["tenant", "version", "command", "ciphertext"])
async def test_corrupt_or_misbound_replay_is_rejected(lifecycle_workflow_case, corruption):
    c = lifecycle_workflow_case
    before = seed(c)
    await run(c, before)
    record = receipts(c)[0]
    codec = c.idempotency.response_codec
    if corruption == "ciphertext":
        ciphertext = b"invalid-encrypted-response"
    else:
        saved = codec.decrypt(record["response_ciphertext"])
        if corruption == "tenant":
            saved["result"]["entitlement"]["tenant_id"] = str(uuid4())
        elif corruption == "version":
            saved["result"]["entitlement"]["row_version"] = True
        else:
            saved["command"]["reason"] = "A different command"
        ciphertext = codec.encrypt(saved)
    c.sync.execute(update(c.receipts).values(response_ciphertext=ciphertext))
    c.sync.commit()
    with pytest.raises(EntitlementLifecycleOperationError):
        await run(c, before)
    assert stored(c, before["id"])["row_version"] == 2
    assert len(audits(c)) == 1


@pytest.mark.asyncio
async def test_swallowed_early_commit_cannot_publish_partial_state(lifecycle_workflow_case):
    c = lifecycle_workflow_case
    before = seed(c)
    original = c.events.create_event

    async def early_commit(**kwargs):
        result = await original(**kwargs)
        try:
            c.sync.commit()
        except EntitlementLifecycleOperationError:
            pass
        return result

    c.events.create_event = early_commit
    with pytest.raises(EntitlementLifecycleOperationError):
        await run(c, before)
    assert stored(c, before["id"]) == before
    assert audits(c) == [] and receipts(c) == []
