"""CON-B008 source preservation through the real local grant workflow."""
# CON_B008_MANUAL_ACCESS_SOURCES_V1
import pytest
from sqlalchemy import select

from services.api_idempotency import ApiIdempotencyKeyReusedError
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case
from test_platform_manual_module_access_workflow import workflow_case, run, counts

# Explicit requirements from rev.12, section 26.3.
SOURCES = ("MANUAL_FREE", "BARTER", "PARTNER", "PROMO", "INTERNAL")


def stored_access(c, identifier):
    return c.sync.execute(select(c.entitlements).where(
        c.entitlements.c.id == identifier,
    )).mappings().one()


def stored_audit(c, identifier):
    return c.sync.execute(select(c.audits).where(
        c.audits.c.id == identifier,
    )).mappings().one()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", SOURCES)
@pytest.mark.parametrize("mode,limit", [("LIMITED", 7), ("UNLIMITED", None)])
async def test_each_manual_source_survives_storage_audit_receipt_and_replay(
    workflow_case, source_type, mode, limit,
):
    c = workflow_case
    first = await run(
        c, source_type=source_type, quota_mode=mode, quota_limit=limit,
    )
    stored = stored_access(c, first.entitlement.id)
    audit = stored_audit(c, first.audit_event_id)
    receipt = c.sync.execute(select(c.receipts)).mappings().one()
    snapshot = c.idempotency.response_codec.decrypt(
        receipt["response_ciphertext"],
    )

    assert stored["source_type"] == source_type
    assert stored["tenant_id"] == c.target
    assert stored["quota_override"] == limit
    assert stored["created_by_user_id"] == c.actor.user_id
    assert audit["entity_id"] == first.entitlement.id
    assert audit["payload"]["source_type"] == source_type
    assert audit["payload"]["quota_mode"] == mode
    assert audit["payload"]["quota_limit"] == limit
    assert snapshot["entitlement"]["source_type"] == source_type
    assert snapshot["entitlement"]["quota_override"] == limit
    assert snapshot["audit_event_id"] == str(first.audit_event_id)

    replay = await run(
        c, source_type=source_type, quota_mode=mode, quota_limit=limit,
    )
    assert replay == first
    assert counts(c) == (2, 1, 1)
    assert stored_access(c, c.free_id) == c.initial


@pytest.mark.asyncio
async def test_different_manual_sources_preserve_one_initial_free_pool(workflow_case):
    c = workflow_case
    issued = []
    for source_type in SOURCES:
        issued.append(await run(
            c, key="source-" + source_type,
            source_type=source_type, quota_mode="LIMITED", quota_limit=7,
        ))

    assert counts(c) == (6, 5, 5)
    free_rows = c.sync.execute(select(c.entitlements).where(
        c.entitlements.c.source_type == "FREE",
    )).mappings().all()
    assert len(free_rows) == 1
    assert free_rows[0] == c.initial

    assert len({result.entitlement.id for result in issued}) == len(SOURCES)
    assert {result.entitlement.source_type for result in issued} == set(SOURCES)
    for result in issued:
        audit = stored_audit(c, result.audit_event_id)
        assert audit["tenant_id"] == c.target
        assert audit["payload"]["source_type"] == result.entitlement.source_type


@pytest.mark.asyncio
@pytest.mark.parametrize("original_source,replacement_source", [
    ("MANUAL_FREE", "BARTER"),
    ("BARTER", "PARTNER"),
    ("PARTNER", "PROMO"),
    ("PROMO", "INTERNAL"),
    ("INTERNAL", "MANUAL_FREE"),
])
async def test_source_change_with_same_key_cannot_reissue_access(
    workflow_case, original_source, replacement_source,
):
    c = workflow_case
    first = await run(c, source_type=original_source)
    with pytest.raises(ApiIdempotencyKeyReusedError):
        await run(c, source_type=replacement_source)

    assert counts(c) == (2, 1, 1)
    assert stored_access(c, first.entitlement.id)["source_type"] == original_source
    assert stored_audit(c, first.audit_event_id)["payload"]["source_type"] == original_source
    assert stored_access(c, c.free_id) == c.initial
