"""Shared encrypted receipts with local SQL transactions; no native acceptance."""
# CON_B007_MANUAL_ACCESS_WORKFLOW_V1
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import Column, DateTime, MetaData, Table, UniqueConstraint, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import registry

from database.models import ApiIdempotencyRecord
from database.repositories.api_idempotency import ApiIdempotencyRepository
from services.api_idempotency import (
    ApiIdempotencyService, ApiIdempotencyResponseCodec, ApiIdempotencyKeyReusedError,
)
from services.platform_manual_module_access import (
    ManualModuleAccessValidationError, ManualModuleAccessOperationError,
)
from services.platform_manual_module_access_workflow import (
    OPERATION, GUARD_KEY, ManualModuleAccessInProgress,
    PlatformManualModuleAccessWorkflow,
    build_platform_manual_module_access_workflow, manual_access_payload,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import (
    access_case, request, count, NOW, NullableLocalUTC,
)


class LocalRecords(ApiIdempotencyRepository):
    """Only reservation/lookup SQL adapts to the local mapped receipt table."""
    def __init__(self, c, Record, table):
        super().__init__(c.session)
        self.Record, self.table = Record, table

    async def reserve_record(self, **values):
        reset = dict(
            request_hash=values["request_hash"],
            status="processing", response_status=None, response_ciphertext=None,
            completed_at=None, created_at=values["now"], expires_at=values["expires_at"],
        )
        fields = {name: values[name] for name in (
            "tenant_id", "principal_type", "principal_id", "operation", "key_hash",
        )}
        statement = (
            insert(self.Record).values(id=uuid4(), **fields, **reset)
            .on_conflict_do_update(
                index_elements=[
                    "tenant_id", "principal_type", "principal_id", "operation", "key_hash",
                ],
                set_=reset, where=self.table.c.expires_at <= values["now"],
            ).returning(self.Record).execution_options(populate_existing=True)
        )
        record = (await self.session.execute(statement)).scalar_one_or_none()
        if record is not None:
            return record, True
        return await self.get_active_record_for_update(**{
            name: values[name] for name in (
                "tenant_id", "principal_type", "principal_id", "operation", "key_hash", "now",
            )
        }), False

    async def get_active_record_for_update(self, **values):
        statement = select(self.Record).where(
            *(getattr(self.Record, name) == values[name] for name in (
                "tenant_id", "principal_type", "principal_id", "operation", "key_hash",
            )),
            self.Record.expires_at > values["now"],
        ).execution_options(populate_existing=True)
        return (await self.session.execute(statement)).scalar_one_or_none()


@pytest.fixture
def workflow_case(access_case):
    c = access_case
    metadata = MetaData()
    table = Table(
        "api_idempotency_records", metadata,
        *[
            Column(
                source.name,
                NullableLocalUTC() if isinstance(source.type, DateTime) else source.type.copy(),
                primary_key=source.primary_key, nullable=source.nullable,
            )
            for source in ApiIdempotencyRecord.__table__.columns
        ],
        UniqueConstraint(
            "tenant_id", "principal_type", "principal_id", "operation", "key_hash",
        ),
    )
    metadata.create_all(c.sync.get_bind())
    mapper = registry()
    Record = type("LocalManualAccessReceipt", (), {})
    mapper.map_imperatively(Record, table)
    c.receipts = table
    c.records = LocalRecords(c, Record, table)
    c.idempotency = ApiIdempotencyService(
        repository=c.records,
        response_codec=ApiIdempotencyResponseCodec(
            encryption_key=Fernet.generate_key().decode("ascii"),
        ),
    )
    c.commits, c.fail_commit = 0, False

    async def commit():
        c.sync.flush()
        if c.fail_commit:
            raise RuntimeError("Private final commit failure")
        c.sync.commit()
        c.commits += 1

    c.session.commit = commit
    c.workflow = PlatformManualModuleAccessWorkflow(
        session=c.session, manual_service=c.service,
        idempotency_service=c.idempotency, now_provider=lambda: NOW,
    )
    yield c
    c.sync.close()
    mapper.dispose()


async def run(c, *, key="manual-access-key", **changes):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.workflow.create(
        actor=c.actor, request=request(c, **changes),
        idempotency_key=key, trace_id="manual-workflow-test",
    )


def counts(c):
    return (
        count(c, c.entitlements), count(c, c.audits), count(c, c.receipts),
    )


@pytest.mark.asyncio
async def test_one_final_commit_contains_access_audit_and_encrypted_receipt(workflow_case):
    c = workflow_case
    result = await run(c)
    assert c.commits == 1
    assert counts(c) == (2, 1, 1)
    record = c.sync.execute(select(c.receipts)).mappings().one()
    assert record["status"] == "completed" and record["response_status"] == 201
    assert record["tenant_id"] == c.actor.tenant_id
    assert record["operation"] == OPERATION
    assert "manual-access-key" not in str(dict(record))
    assert b"Explicit approved access" not in record["response_ciphertext"]
    snapshot = c.idempotency.response_codec.decrypt(record["response_ciphertext"])
    assert snapshot["entitlement"]["id"] == str(result.entitlement.id)
    assert snapshot["audit_event_id"] == str(result.audit_event_id)
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_replay_returns_original_snapshot_without_restoring_current_access(workflow_case):
    c = workflow_case
    first = await run(c)
    c.sync.execute(update(c.entitlements).where(
        c.entitlements.c.id == first.entitlement.id,
    ).values(status="SUSPENDED", row_version=2))
    c.sync.commit()
    second = await run(c)
    assert second == first
    assert counts(c) == (2, 1, 1)
    current = c.sync.execute(select(c.entitlements).where(
        c.entitlements.c.id == first.entitlement.id,
    )).mappings().one()
    assert current["status"] == "SUSPENDED" and current["row_version"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"reason": "Another approved basis"},
    {"source_type": "BARTER"},
    {"quota_limit": 26},
    {"quota_mode": "UNLIMITED", "quota_limit": None},
    {"valid_until": NOW + timedelta(days=91)},
    {"tenant_id": uuid4()},
])
async def test_changed_payload_with_same_key_conflicts_before_second_grant(workflow_case, changes):
    c = workflow_case
    await run(c)
    with pytest.raises(ApiIdempotencyKeyReusedError):
        await run(c, **changes)
    assert counts(c) == (2, 1, 1)


@pytest.mark.asyncio
async def test_replay_requires_current_canonical_administrator(workflow_case):
    c = workflow_case
    await run(c)
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    with pytest.raises(SubscriptionAdminDenied):
        await run(c)
    assert counts(c) == (2, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["complete", "cancel", "revoke", "commit", "early_commit"])
async def test_receipt_failures_roll_back_access_and_audit(workflow_case, failure):
    c = workflow_case
    original = c.idempotency.complete

    async def complete(**values):
        record = await original(**values)
        if failure == "complete":
            raise RuntimeError("Private completion failure")
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "revoke":
            c.sync.execute(update(c.roles).values(status="revoked"))
        if failure == "early_commit":
            c.sync.commit()
        return record

    c.idempotency.complete = AsyncMock(side_effect=complete)
    c.fail_commit = failure == "commit"
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else SubscriptionAdminDenied if failure == "revoke"
        else ManualModuleAccessOperationError
    )
    with pytest.raises(expected):
        await run(c)
    assert counts(c) == (1, 0, 0)
    assert c.commits == 0
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_processing_receipt_does_not_issue_access(workflow_case):
    c = workflow_case
    await c.idempotency.reserve(
        tenant_id=c.actor.tenant_id, principal_type="user",
        principal_id=c.actor.user_id, operation=OPERATION,
        idempotency_key="pending", payload=manual_access_payload(request(c)), now=NOW,
    )
    c.sync.commit()
    with pytest.raises(ManualModuleAccessInProgress):
        await run(c, key="pending")
    assert counts(c) == (1, 0, 1)


@pytest.mark.asyncio
async def test_wrong_tenant_in_receipt_is_rejected_without_another_grant(workflow_case):
    c = workflow_case
    await run(c)
    record = c.sync.execute(select(c.receipts)).mappings().one()
    snapshot = c.idempotency.response_codec.decrypt(record["response_ciphertext"])
    snapshot["entitlement"]["tenant_id"] = str(c.actor.tenant_id)
    c.sync.execute(update(c.receipts).values(
        response_ciphertext=c.idempotency.response_codec.encrypt(snapshot),
    ))
    c.sync.commit()
    with pytest.raises(ManualModuleAccessOperationError):
        await run(c)
    assert counts(c) == (2, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", "  ", True, "x" * 256])
async def test_invalid_key_creates_no_receipt_or_access(workflow_case, key):
    c = workflow_case
    with pytest.raises(ManualModuleAccessValidationError):
        await run(c, key=key)
    assert counts(c) == (1, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,limit", [
    ("LIMITED", 0), ("LIMITED", 2**63 - 1), ("UNLIMITED", None),
])
async def test_replay_preserves_bigint_unlimited_and_nullable_end(workflow_case, mode, limit):
    c = workflow_case
    first = await run(c, quota_mode=mode, quota_limit=limit, valid_until=None)
    second = await run(c, quota_mode=mode, quota_limit=limit, valid_until=None)
    assert second == first
    assert second.entitlement.quota_override == limit
    assert second.entitlement.valid_until is None
    assert counts(c) == (2, 1, 1)


def test_factory_requires_shared_encrypted_receipts_and_opens_no_connection(workflow_case):
    c = workflow_case
    before = c.session.executions
    workflow = build_platform_manual_module_access_workflow(
        c.session,
        idempotency_encryption_key=Fernet.generate_key().decode("ascii"),
    )
    assert workflow.service.session is c.session
    assert workflow.idempotency.repository.session is c.session
    assert c.session.executions == before
    with pytest.raises(ValueError):
        PlatformManualModuleAccessWorkflow(
            session=c.session, manual_service=c.service,
            idempotency_service=NS(
                repository=NS(session=object()), response_codec=c.idempotency.response_codec,
            ),
        )
