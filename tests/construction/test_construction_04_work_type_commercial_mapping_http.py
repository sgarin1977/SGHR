"""Atomic commercial mapping writes through the registered HTTP boundary."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import Depends
from sqlalchemy import insert, select
from sqlalchemy.orm import registry

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service, get_tenant_suite_access_service,
)
from api.routes import construction_work_type_commercial_mappings as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from database.models import ApiIdempotencyRecord
from services.api_idempotency import ApiIdempotencyResponseCodec, ApiIdempotencyService
from services.construction.construction_work_type_commercial_mapping_workflow import (
    ConstructionCommercialMappingWorkflow, OPERATION, UPDATE_OPERATION,
)
from test_construction_02_tax_profile_workflow import LocalRecords
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_04_work_type_commercial_mapping_service import resolver_case, writer_case
from test_construction_04_work_type_commercial_mappings import mapping, mapping_case


PATH = "/api/v1/construction/settings/work-type-commercial-mappings"


@pytest.fixture
def mapping_http(writer_case):
    c = writer_case
    c.sync.rollback()
    table = ApiIdempotencyRecord.__table__.to_metadata(c.table.metadata)
    for name in ("created_at", "completed_at", "expires_at"):
        table.c[name].type = LocalUTC()
    table.create(c.sync.get_bind())
    mapper = registry()
    record_type = type("LocalCommercialMappingReceipt", (), {})
    mapper.map_imperatively(record_type, table)
    c.receipts, c.order, c.fail_complete = table, [], None
    c.session.flush = AsyncMock(side_effect=c.sync.flush)
    c.idempotency = ApiIdempotencyService(
        repository=LocalRecords(c, record_type, table),
        response_codec=ApiIdempotencyResponseCodec(encryption_key=Fernet.generate_key().decode("ascii")),
    )
    c.app = create_app()
    c.workflow = ConstructionCommercialMappingWorkflow(service=c.writer, idempotency_service=c.idempotency)
    c.suite = NS(require_enabled=AsyncMock())
    c.module = NS(require_enabled=AsyncMock())
    c.rate = NS(ensure_authenticated_user_allowed=AsyncMock())

    async def session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.writer.resolver.resolve(actor=c.actor)

    async def workflow(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session and scoped.in_transaction()
        return c.workflow

    async def reader(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session and scoped.in_transaction()
        return c.writer

    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_mapping_workflow: workflow,
        routes.get_mapping_read_service: reader,
        get_api_request_rate_limit_service: lambda: c.rate,
        get_tenant_suite_access_service: lambda: c.suite,
        get_tenant_module_access_service: lambda: c.module,
    })
    try:
        yield c
    finally:
        c.sync.close()
        mapper.dispose()


async def call(c, *, keys=("mapping-key",), params=None, **changes):
    body = {
        "work_type_source": "MASTER", "work_type_version_id": str(c.version),
        "organization_work_item_id": str(c.item), "active": True,
        "valid_from": c.now.isoformat(),
    } | changes
    return await request(c, "POST", PATH, body, keys=keys, params=params)


async def patch(c, mapping_id, *, keys=("patch-key",), **body):
    return await request(c, "PATCH", f"{PATH}/{mapping_id}", body, keys=keys)


async def request(c, method, path, body, *, keys, params=None):
    headers = [("X-Request-ID", "commercial-mapping-http")]
    headers.extend(("Idempotency-Key", key) for key in keys)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(method, path, json=body, headers=headers, params=params)


@pytest.mark.asyncio
async def test_http_replays_one_mapping_and_one_audit(mapping_http):
    c = mapping_http
    created = await call(c)
    assert created.status_code == 201, created.text
    replay = await call(c, valid_from=c.now.isoformat().replace("+00:00", "Z"))
    assert replay.status_code == 201 and replay.json() == created.json()
    result = created.json()["data"]
    assert result["organization_work_item_id"] == str(c.item)
    assert result["row_version"] == 1 and "tenant_id" not in result
    assert created.headers["cache-control"] == "private, no-store"

    changed = await call(c, active=False)
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    overlap = await call(c, keys=("other-mapping-key",))
    assert overlap.status_code == 409 and overlap.json()["error"]["code"] == "WORK_MAPPING_CONFLICT"
    assert c.events.create_event.await_count == c.order.count("complete") == 1
    receipt, = c.sync.execute(select(c.receipts)).mappings().all()
    assert receipt["operation"] == OPERATION and receipt["response_status"] == 201
    assert c.idempotency.response_codec.decrypt(receipt["response_ciphertext"])["id"] == result["id"]


@pytest.mark.asyncio
async def test_http_requires_key_and_rechecks_permission_on_replay(mapping_http):
    c = mapping_http
    for options in (
        {"keys": ()}, {"keys": ("one", "two")}, {"params": {"tenant_id": str(c.foreign)}},
        {"technology_card_version_id": str(c.version)}, {"valid_from": 123},
    ):
        denied = await call(c, **options)
        assert denied.status_code == 422, denied.text

    result = await call(c)
    assert result.status_code == 201, result.text
    c.membership = False
    denied = await call(c)
    assert denied.status_code == 403, denied.text
    assert c.events.create_event.await_count == c.order.count("complete") == 1


@pytest.mark.asyncio
async def test_http_rolls_back_mapping_audit_and_receipt_when_completion_fails(mapping_http):
    c = mapping_http
    c.fail_complete = "error"
    failed = await call(c)
    assert failed.status_code == 500, failed.text
    assert c.events.create_event.await_count == c.order.count("complete") == 1
    for table in (c.mapping_repository.table, c.audits, c.receipts):
        assert c.sync.execute(select(table.c.id)).all() == []
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_http_patch_returns_original_receipt_and_checks_versions(mapping_http):
    c = mapping_http
    created = await call(c)
    assert created.status_code == 201, created.text
    original = created.json()["data"]
    mapping_id = original["id"]
    edited = await patch(c, mapping_id, expected_row_version=1, valid_from=None, active=False)
    assert edited.status_code == 200, edited.text
    assert edited.json()["data"] == original | {
        "valid_from": None, "active": False, "row_version": 2, "changed": True,
    }
    assert edited.headers["cache-control"] == "private, no-store"

    no_op = await patch(c, mapping_id, keys=("noop",), expected_row_version=2, active=False)
    assert no_op.status_code == 200, no_op.text
    assert no_op.json()["data"] == edited.json()["data"] | {"changed": False}

    later = await patch(c, mapping_id, keys=("later",), expected_row_version=2, active=True)
    assert later.status_code == 200, later.text
    assert later.json()["data"]["row_version"] == 3
    replay = await patch(c, mapping_id, expected_row_version=1, valid_from=None, active=False)
    assert replay.status_code == 200 and replay.json() == edited.json()

    stale = await patch(c, mapping_id, keys=("stale",), expected_row_version=2, active=True)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT", stale.text
    reused = await patch(c, mapping_id, expected_row_version=1, active=False)
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert c.events.create_event.await_count == 3
    receipts = c.sync.execute(select(c.receipts).where(c.receipts.c.operation == UPDATE_OPERATION)).mappings().all()
    assert sorted(receipt["response_status"] for receipt in receipts) == [200, 200, 200]


@pytest.mark.asyncio
async def test_http_patch_rolls_back_and_reauthorizes_replay(mapping_http):
    c = mapping_http
    created = await call(c)
    assert created.status_code == 201, created.text
    mapping_id = created.json()["data"]["id"]
    for body in (
        {}, {"expected_row_version": 1}, {"expected_row_version": True, "active": False},
        {"expected_row_version": 1, "active": None}, {"expected_row_version": 1, "valid_from": 123},
        {"expected_row_version": 1, "work_type_version_id": str(c.version)},
    ):
        invalid = await patch(c, mapping_id, **body)
        assert invalid.status_code == 422, invalid.text

    denied = await patch(c, mapping_id, keys=(), expected_row_version=1, active=False)
    assert denied.status_code == 422, denied.text

    c.fail_complete = "error"
    failed = await patch(c, mapping_id, expected_row_version=1, active=False)
    assert failed.status_code == 500, failed.text
    mapping = c.sync.execute(select(c.mapping_repository.table)).mappings().one()
    assert mapping["active"] and mapping["row_version"] == 1
    assert len(c.sync.execute(select(c.audits.c.id)).all()) == 1
    assert len(c.sync.execute(select(c.receipts.c.id)).all()) == 1

    c.fail_complete = None
    retried = await patch(c, mapping_id, expected_row_version=1, active=False)
    assert retried.status_code == 200, retried.text
    c.membership = False
    denied = await patch(c, mapping_id, expected_row_version=1, active=False)
    assert denied.status_code == 403, denied.text
    assert len(c.sync.execute(select(c.audits.c.id)).all()) == 2

# CON_039H_BASE_MAPPING_PATCH_HTTP_V1


@pytest.mark.asyncio
async def test_admin_reads_mapping_versions_without_writes_and_with_tenant_scope(mapping_http):
    c = mapping_http
    own = mapping(c, id=UUID(int=1), active=False, row_version=7)
    expired = mapping(c, id=UUID(int=2), valid_until=c.now)
    other_source = mapping(c, id=UUID(int=3), work_type_source="ORGANIZATION")
    foreign = mapping(c, id=UUID(int=4), tenant_id=c.foreign)
    technology = mapping(c, id=UUID(int=5), technology_card_version_id=uuid4())
    c.sync.execute(insert(c.mapping_repository.table), [own, expired, other_source, foreign, technology])
    c.sync.commit()

    async def read(mapping_id=None, params=None):
        path = PATH if mapping_id is None else f"{PATH}/{mapping_id}"
        return await request(c, "GET", path, None, keys=(), params=params)

    filters = {"work_type_source": "MASTER", "work_type_version_id": str(c.version), "limit": 1}
    first = await read(params=filters)
    assert first.status_code == 200, first.text
    item, = first.json()["data"]
    assert item["id"] == str(own["id"]) and item["active"] is False and item["row_version"] == 7
    assert "tenant_id" not in item and "technology_card_version_id" not in item
    assert first.headers["cache-control"] == "private, no-store"
    cursor = first.json()["meta"]["pagination"]["next_after_id"]
    assert cursor == item["id"]

    second = await read(params=filters | {"after_id": cursor})
    assert second.status_code == 200, second.text
    assert [row["id"] for row in second.json()["data"]] == [str(expired["id"])]
    assert second.json()["meta"]["pagination"]["next_after_id"] is None
    detail = await read(own["id"])
    assert detail.status_code == 200 and detail.json()["data"] == item
    for unavailable in (foreign["id"], technology["id"], uuid4()):
        missing = await read(unavailable)
        assert missing.status_code == 404, missing.text

    for params in ({"work_type_source": "MASTER"}, {"tenant_id": str(c.foreign)}, [("limit", "1"), ("limit", "2")]):
        invalid = await read(params=params)
        assert invalid.status_code == 422, invalid.text

    c.grant.scope_type, c.grant.scope_id = "project", c.project.id
    denied = await read(own["id"])
    assert denied.status_code == 403, denied.text
    assert c.session.commits == 0
    assert c.sync.execute(select(c.receipts.c.id)).all() == []
    c.events.create_event.assert_not_awaited()

# CON_039H_BASE_MAPPING_ADMIN_READ_V1
