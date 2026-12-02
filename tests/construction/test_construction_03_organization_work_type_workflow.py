"""Local atomic receipts for creation of an organization work-type draft."""
from collections import Counter
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
import pytest
from sqlalchemy import select
from sqlalchemy.orm import registry

from database.models import ApiIdempotencyRecord
from services.api_idempotency import ApiIdempotencyResponseCodec, ApiIdempotencyService
from services.construction.construction_onboarding import ConstructionOnboardingOperationError
from services.construction.construction_organization_work_type_workflow import (
    ConstructionOrganizationWorkTypeWorkflow, OPERATION,
)
from services.construction.construction_organization_work_types import OrganizationWorkTypeCodeConflict
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_settings_keyed_workflow import ConstructionSettingsIdempotencyKeyReusedError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profile_workflow import LocalRecords
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_master_work_type_service import catalog
from test_construction_03_organization_work_type_draft import organization, payload, rows


@pytest.fixture
def keyed_organization(organization):
    c = organization
    c.sync.rollback()
    table = ApiIdempotencyRecord.__table__.to_metadata(c.table.metadata)
    for name in ("created_at", "completed_at", "expires_at"):
        table.c[name].type = LocalUTC()
    table.create(c.sync.get_bind())
    mapper = registry()
    record_type = type("LocalOrganizationWorkTypeReceipt", (), {})
    mapper.map_imperatively(record_type, table)
    c.receipts = table
    c.fail_complete = None
    c.order = []
    c.idempotency = ApiIdempotencyService(
        repository=LocalRecords(c, record_type, table),
        response_codec=ApiIdempotencyResponseCodec(encryption_key=Fernet.generate_key().decode("ascii")),
    )
    c.workflow = ConstructionOrganizationWorkTypeWorkflow(
        session=c.session, draft_service=c.org_service, idempotency_service=c.idempotency,
    )
    c.org_service.create_draft = AsyncMock(wraps=c.org_service.create_draft)
    try:
        yield c
    finally:
        c.sync.close()
        mapper.dispose()


async def create(c, *, key="organization-type-key", data=None):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.workflow.create_draft(
        actor=c.actor, payload=payload() if data is None else data,
        idempotency_key=key, trace_id="organization-type-receipt-test",
    )


def receipts(c):
    return c.sync.execute(select(c.receipts)).mappings().all()


@pytest.mark.asyncio
async def test_same_key_replays_original_draft_and_audit_only_once(keyed_organization):
    c = keyed_organization
    result = await create(c)
    assert c.session.commits == 1
    assert result == await create(c, data=payload(source_master_work_type_id=None))
    c.org_service.create_draft.assert_awaited_once()
    assert c.org_service.create_draft.await_args.kwargs["manage_transaction"] is False
    assert [len(values) for values in rows(c)] == [1, 1, 1, 1]

    record, = receipts(c)
    assert record["operation"] == OPERATION and record["response_status"] == 201
    assert record["status"] == "completed" and c.session.commits == 2
    wire = c.idempotency.response_codec.decrypt(record["response_ciphertext"])
    assert wire["work_type_id"] == str(result.work_type_id) and wire["version_id"] == str(result.version_id)
    assert wire["tenant_id"] == str(c.tenant) and wire["user_id"] == str(c.user)
    assert "organization-type-key" not in repr(record)
    assert str(result.version_id).encode() not in record["response_ciphertext"]
    assert Counter(c.order)["complete"] == 1


@pytest.mark.asyncio
async def test_changed_request_cannot_reuse_key_and_new_key_cannot_duplicate_code(keyed_organization):
    c = keyed_organization
    await create(c)
    with pytest.raises(ConstructionSettingsIdempotencyKeyReusedError):
        await create(c, data=payload(active=False))
    with pytest.raises(OrganizationWorkTypeCodeConflict):
        await create(c, key="a-different-key")
    assert [len(values) for values in rows(c)] == [1, 1, 1, 1]
    assert len(receipts(c)) == c.session.commits == 1


@pytest.mark.asyncio
async def test_replay_requires_fresh_tenant_authority(keyed_organization):
    c = keyed_organization
    await create(c)
    c.membership = False
    with pytest.raises(ConstructionPermissionDeniedError):
        await create(c)
    c.org_service.create_draft.assert_awaited_once()
    assert [len(values) for values in rows(c)] == [1, 1, 1, 1]
    assert len(receipts(c)) == c.session.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["completion", "commit"])
async def test_successful_audit_and_receipt_flush_are_rolled_back(keyed_organization, failure):
    c = keyed_organization
    c.fail_complete = "error" if failure == "completion" else None
    c.session.fail_commit = failure == "commit"
    with pytest.raises(ConstructionOnboardingOperationError):
        await create(c)
    c.events.create_event.assert_awaited_once()
    assert Counter(c.order)["complete"] == 1
    assert not any(rows(c)) and not receipts(c)
    assert c.session.commits == 0
