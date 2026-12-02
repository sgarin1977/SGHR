"""CON-022 replay and atomicity using local SQLite and the real receipt codec."""
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
import pytest
from sqlalchemy import select
from sqlalchemy.orm import registry

from database.models import ApiIdempotencyRecord
from services.api_idempotency import ApiIdempotencyResponseCodec, ApiIdempotencyService
from services.construction.construction_organization_work_item_workflow import (
    CREATE, UPDATE, ConstructionOrganizationWorkItemWorkflow, WorkItemIdempotencyKeyReusedError,
)
from services.construction.construction_organization_work_items import ConstructionWorkItemOperationError
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_tax_profile_workflow import LocalRecords
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_work_items import FIELDS, begin, work_items


@pytest.fixture
def work_item_writes(work_items):
    c = work_items
    c.sync.rollback()
    table = ApiIdempotencyRecord.__table__.to_metadata(c.table.metadata)
    for name in ("created_at", "completed_at", "expires_at"):
        table.c[name].type = LocalUTC()
    table.create(c.sync.get_bind())
    mapper = registry()
    record = type("LocalWorkItemReceipt", (), {})
    mapper.map_imperatively(record, table)
    c.receipts = table
    c.order = []
    c.fail_complete = None
    c.session.flush = AsyncMock(side_effect=c.sync.flush)
    c.codec = ApiIdempotencyResponseCodec(encryption_key=Fernet.generate_key().decode("ascii"))
    c.workflow = ConstructionOrganizationWorkItemWorkflow(
        session=c.session, service=c.work_item_service,
        idempotency_service=ApiIdempotencyService(repository=LocalRecords(c, record, table), response_codec=c.codec),
    )
    try:
        yield c
    finally:
        c.sync.close()
        mapper.dispose()


async def create(c, *, key="work-item-create", **fields):
    begin(c)
    return await c.workflow.create_item(
        actor=c.actor, fields=FIELDS | fields, idempotency_key=key, trace_id="create-test",
    )


async def edit(c, original, *, key="work-item-edit", **fields):
    begin(c)
    return await c.workflow.update_item(
        actor=c.actor, item_id=original.id, expected_row_version=original.row_version,
        fields=fields, idempotency_key=key, trace_id="edit-test",
    )


def snapshot(c):
    return tuple(c.sync.execute(select(table).order_by(table.c.id)).mappings().all()
                 for table in (c.work_items, c.audits, c.receipts))


@pytest.mark.asyncio
async def test_replay_keeps_original_create_and_edit_without_duplicates(work_item_writes):
    c = work_item_writes
    original = await create(c)
    assert c.session.commits == 1
    edited = await edit(c, original.item, name="Фарбування стін 2")
    assert c.session.commits == 2 and edited.item.row_version == 2
    assert await create(c) == original
    assert await edit(c, original.item, name="Фарбування стін 2") == edited
    items, audits, receipts = snapshot(c)
    assert (len(items), len(audits), len(receipts)) == (1, 2, 2)
    assert items[0]["row_version"] == 2 and c.order.count("complete") == 2
    assert {(row["operation"], row["response_status"]) for row in receipts} == {(CREATE, 201), (UPDATE, 200)}
    for row in receipts:
        assert str(original.item.id).encode() not in row["response_ciphertext"]
        assert c.codec.decrypt(row["response_ciphertext"])["item"]["id"] == str(original.item.id)


@pytest.mark.asyncio
async def test_changed_request_conflicts_and_replay_needs_live_membership(work_item_writes):
    c = work_item_writes
    await create(c)
    before = snapshot(c)
    with pytest.raises(WorkItemIdempotencyKeyReusedError):
        await create(c, active=False)
    c.membership = False
    with pytest.raises(ConstructionPermissionDeniedError):
        await create(c)
    assert snapshot(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["completion", "commit"])
async def test_receipt_and_mutation_rollback_together(work_item_writes, failure):
    c = work_item_writes
    c.fail_complete = "error" if failure == "completion" else None
    c.session.fail_commit = failure == "commit"
    with pytest.raises(ConstructionWorkItemOperationError):
        await create(c)
    assert c.order.count("complete") == 1
    assert snapshot(c) == ([], [], [])
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_write_without_key_uses_service_and_has_no_receipt(work_item_writes):
    c = work_item_writes
    created = await create(c, key=None)
    items, audits, receipts = snapshot(c)
    assert created.item.row_version == 1
    assert len(items) == len(audits) == c.session.commits == 1
    assert receipts == []
