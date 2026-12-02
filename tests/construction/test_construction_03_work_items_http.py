"""CON-022 HTTP reads and writes with local SQLite and encrypted receipts."""
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service,
    get_tenant_suite_access_service,
)
from api.routes import construction_organization_work_items as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from services.construction.construction_content_translation import ConstructionContentTranslator
from test_construction_03_work_item_workflow import snapshot, work_item_writes
from test_construction_03_work_items import FIELDS, case, create, work_items

PATH = "/api/v1/construction/settings/work-items"


@pytest.fixture
def work_items_http(work_item_writes):
    c = work_item_writes
    c.app = create_app()
    c.suite = SimpleNamespace(require_enabled=AsyncMock())
    c.core = SimpleNamespace(require_enabled=AsyncMock())
    c.rates = SimpleNamespace(ensure_authenticated_user_allowed=AsyncMock())

    async def session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.work_item_service.resolver.resolve(actor=c.actor)

    async def service(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return c.work_item_service

    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_work_item_service: service,
        routes.get_work_item_write_workflow: lambda: c.workflow,
        get_api_request_rate_limit_service: lambda: c.rates,
        get_tenant_suite_access_service: lambda: c.suite,
        get_tenant_module_access_service: lambda: c.core,
    })
    return c


async def read(c, path="", params=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            PATH + path, params=params, headers={"X-Request-ID": "work-items-http"},
        )


@pytest.mark.asyncio
async def test_private_list_detail_and_cursor_through_public_routes(work_items_http):
    c = work_items_http
    left = await create(c)
    right = await create(c, name="Ґрунтування стін", active=False)
    expected = sorted((left, right), key=lambda item: item.id)
    commits = c.session.commits
    c.events.create_event.reset_mock()
    first = await read(c, params={"limit": 1})
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, no-store"
    body = first.json()
    assert body["request_id"] == "work-items-http"
    assert body["data"][0]["id"] == str(expected[0].id)
    cursor = body["meta"]["pagination"]["next_cursor"]
    second = await read(c, params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert second.json()["data"][0]["id"] == str(expected[1].id)
    assert second.json()["meta"]["pagination"]["next_cursor"] is None

    detail = await read(c, f"/{right.id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"] == {
        "id": str(right.id), "name": "Ґрунтування стін", "unit_code": "M2",
        "work_phase_code": "PAINT_FINISH", "source_language": "uk", "active": False, "row_version": 1,
    }
    assert c.rates.ensure_authenticated_user_allowed.await_count == 3
    assert c.suite.require_enabled.await_count == c.core.require_enabled.await_count == 3
    assert c.session.commits == commits
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_cursor_and_query_selectors_are_rejected(work_items_http):
    c = work_items_http
    cursor = routes.encode_cursor(uuid4(), actor=SimpleNamespace(tenant_id=c.foreign, user_id=c.user))
    for params in ({"cursor": cursor}, [("limit", "1"), ("limit", "2")], {"tenant_id": str(c.foreign)}):
        response = await read(c, params=params)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_foreign_and_missing_detail_return_same_error(work_items_http):
    c = work_items_http
    item = await create(c)
    c.sync.execute(c.work_items.update().where(c.work_items.c.id == item.id).values(tenant_id=c.foreign))
    c.sync.commit()
    foreign = await read(c, f"/{item.id}")
    missing = await read(c, f"/{uuid4()}")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()


@pytest.mark.asyncio
async def test_access_is_rechecked_and_internal_error_is_sanitized(work_items_http):
    c = work_items_http
    item = await create(c)
    c.membership = False
    forbidden = await read(c, f"/{item.id}")
    assert forbidden.status_code == 403, forbidden.text
    c.membership = True
    c.work_item_service.get_item = AsyncMock(side_effect=RuntimeError("private-storage-error"))
    failed = await read(c, f"/{item.id}")
    assert failed.status_code == 500
    assert "private-storage-error" not in failed.text


def test_openapi_has_registered_reads_with_exact_work_item_version(work_items_http):
    schema = work_items_http.app.openapi()
    assert "get" in schema["paths"][PATH]
    assert "get" in schema["paths"][PATH + "/{item_id}"]
    maximum = schema["components"]["schemas"]["WorkItemReadData"]["properties"]["row_version"]["maximum"]
    assert type(maximum) is int and maximum == (2**63) - 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [
    ("VERIFIED", "Wall priming"),
    ("AUTO_TRANSLATED", "Wall priming"),
    ("STALE", "Фарбування стін"),
    (None, "Фарбування стін"),
])
async def test_localized_detail_uses_only_exact_current_cache(work_items_http, status, expected):
    c = work_items_http
    item = await create(c)
    c.actor.language_code = "en"

    async def lookup(*, tenant_id, key):
        assert tenant_id == c.tenant and key.entity_id == item.id
        assert key.entity_type == "construction.organization_work_item" and key.field_name == "name"
        assert key.source_language == "uk" and key.target_language == "en"
        assert key.source_version == item.row_version
        if status is None:
            return None
        return dict(
            asdict(key), tenant_id=tenant_id, translated_text="Wall priming",
            translation_status=status, translated_at=c.now, reviewed_by=None,
        )

    cache = AsyncMock(side_effect=lookup)
    c.work_item_service.translations = SimpleNamespace(session=c.session, get_exact=cache)
    commits = c.session.commits
    plain = await read(c, f"/{item.id}")
    both = await read(c, f"/{item.id}", params={"include_translations": "true"})
    assert plain.status_code == both.status_code == 200, both.text
    assert plain.json()["data"] == both.json()["data"]
    assert both.json()["meta"]["translations"]["name"] == {
        "display_text": expected, "target_language": "en", "source_language": "uk",
        "source_version": item.row_version,
        "translation_status": status if status in ("VERIFIED", "AUTO_TRANSLATED") else None,
    }
    cache.assert_awaited_once()
    assert c.session.commits == commits

    denied = await read(c, f"/{item.id}", params={"include_translations": "true", "language": "pl"})
    assert denied.status_code == 422, denied.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_automatic_work_name_is_cached_and_reused(work_items_http, stale):
    c = work_items_http
    item = await create(c)
    c.actor.language_code = "en"
    sent = AsyncMock(return_value="Wall painting")
    c.work_item_service.translator_factory = lambda: ConstructionContentTranslator(
        provider=SimpleNamespace(translate=sent), now_provider=lambda: c.now,
    )
    c.work_item_service.translation_authority = AsyncMock()
    rows = {}

    async def get_exact(*, tenant_id, key, for_update=False):
        assert tenant_id == c.tenant and key.source_version == item.row_version
        if key not in rows and stale:
            rows[key] = dict(asdict(key), tenant_id=tenant_id, row_version=1, translation_status="STALE",
                             translated_text="Old name", translated_at=c.now, reviewed_by=None)
        return rows.get(key)

    async def save(*, tenant_id, record, as_of, expected_row_version=None):
        assert tenant_id == c.tenant
        assert expected_row_version == (1 if stale else None)
        rows[record.key] = dict(
            asdict(record.key), tenant_id=tenant_id, row_version=2 if stale else 1,
            translation_status=record.translation_status.value, translated_text=record.translated_text,
            translated_at=record.translated_at, reviewed_by=None,
        )
        return rows[record.key]

    cache = SimpleNamespace(
        session=c.session, get_exact=AsyncMock(side_effect=get_exact),
        insert_automatic=AsyncMock(side_effect=save), replace_stale_automatic=AsyncMock(side_effect=save),
    )
    c.work_item_service.translations = cache
    path = f"/{item.id}"
    commits = c.session.commits
    translated = await read(c, path, params={"include_translations": "true"})
    assert translated.status_code == 200, translated.text
    assert translated.json()["data"]["name"] == item.name
    name = translated.json()["meta"]["translations"]["name"]
    assert name["display_text"] == "Wall painting" and name["translation_status"] == "AUTO_TRANSLATED"
    again = await read(c, path, params={"include_translations": "true"})
    assert again.status_code == 200 and again.json()["meta"] == translated.json()["meta"]
    sent.assert_awaited_once_with(text=item.name, source_language="uk", target_language="en")
    assert cache.insert_automatic.await_count == int(not stale)
    assert cache.replace_stale_automatic.await_count == int(stale)
    assert c.session.commits == commits + 1


@pytest.mark.asyncio
async def test_automatic_work_name_rechecks_membership_before_save(work_items_http):
    c = work_items_http
    item = await create(c)
    c.actor.language_code = "en"

    async def translate(**kwargs):
        c.membership = False
        return "Wall painting"

    c.work_item_service.translator_factory = lambda: ConstructionContentTranslator(
        provider=SimpleNamespace(translate=translate), now_provider=lambda: c.now,
    )
    c.work_item_service.translation_authority = AsyncMock()
    cache = SimpleNamespace(session=c.session, get_exact=AsyncMock(return_value=None),
                            insert_automatic=AsyncMock(), replace_stale_automatic=AsyncMock())
    c.work_item_service.translations = cache
    commits = c.session.commits
    response = await read(c, f"/{item.id}", params={"include_translations": "true"})
    assert response.status_code == 403, response.text
    cache.insert_automatic.assert_not_awaited()
    cache.replace_stale_automatic.assert_not_awaited()
    assert c.session.commits == commits


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_fails", [False, True])
async def test_localized_work_page_keeps_cursor_and_commits_once(work_items_http, provider_fails):
    c = work_items_http
    originals = [await create(c, name=f"Робота {index}") for index in range(3)]
    originals.sort(key=lambda item: item.id)
    c.actor.language_code = "en"

    async def translate(**args):
        if provider_fails and args["text"] == originals[1].name:
            raise RuntimeError("provider offline")
        return "EN " + args["text"]

    translated = AsyncMock(side_effect=translate)
    c.work_item_service.translator_factory = lambda: ConstructionContentTranslator(
        provider=SimpleNamespace(translate=translated), now_provider=lambda: c.now,
    )
    c.work_item_service.translation_authority = AsyncMock()
    stored = {}

    async def lookup(*, tenant_id, key, for_update=False):
        assert tenant_id == c.tenant
        return stored.get(key)

    async def insert(*, tenant_id, record, as_of):
        row = dict(asdict(record.key), tenant_id=tenant_id, row_version=1,
                   translated_text=record.translated_text, translation_status=record.translation_status.value,
                   translated_at=record.translated_at, reviewed_by=None)
        stored[record.key] = row
        return row

    writes = AsyncMock(side_effect=insert)
    c.work_item_service.translations = SimpleNamespace(
        session=c.session, get_exact=lookup, insert_automatic=writes,
    )

    before = c.session.commits
    plain = await read(c, params={"limit": 2})
    first = await read(c, params={"limit": 2, "include_translations": "true"})
    if provider_fails:
        assert first.status_code == 503 and first.json()["error"]["code"] == "TRANSLATION_UNAVAILABLE"
        writes.assert_not_awaited()
        assert c.session.commits == before
        return

    assert plain.status_code == first.status_code == 200, first.text
    assert plain.json()["data"] == first.json()["data"]
    original_names = [item.name for item in originals[:2]]
    assert [item["name"] for item in first.json()["data"]] == original_names
    meta = first.json()["meta"]
    assert meta["pagination"] == plain.json()["meta"]["pagination"]
    assert meta["translations"]["target_language"] == "en"
    assert [entry["item_id"] for entry in meta["translations"]["names"]] == [
        str(item.id) for item in originals[:2]
    ]
    assert [entry["display_text"] for entry in meta["translations"]["names"]] == [
        "EN " + name for name in original_names
    ]
    assert {call.kwargs["text"] for call in translated.await_args_list} == set(original_names)
    assert writes.await_count == 2 and c.session.commits == before + 1

    again = await read(c, params={"limit": 2, "include_translations": "true"})
    assert again.status_code == 200 and again.json() == first.json()
    assert translated.await_count == 2 and c.session.commits == before + 1

    cursor = meta["pagination"]["next_cursor"]
    last = await read(c, params={"limit": 2, "cursor": cursor, "include_translations": "true"})
    assert last.status_code == 200, last.text
    assert [item["id"] for item in last.json()["data"]] == [str(originals[-1].id)]
    assert last.json()["meta"]["pagination"]["next_cursor"] is None
    assert translated.await_args.kwargs["text"] == originals[-1].name


async def write(c, method, body, *, path="", key=None):
    headers = {"X-Request-ID": "work-items-write-http"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(method, PATH + path, json=body, headers=headers)


@pytest.mark.asyncio
async def test_create_patch_replay_and_version_conflict_through_http(work_items_http):
    c = work_items_http
    created = await write(c, "POST", FIELDS, key="create-work")
    assert created.status_code == 201, created.text
    first = created.json()["data"]
    assert first["row_version"] == 1 and first["changed"] is True
    assert created.headers["cache-control"] == "private, no-store"
    path = "/" + first["id"]

    fields = {"expected_row_version": 1, "name": "Ґрунтування стін"}
    updated = await write(c, "PATCH", fields, path=path, key="edit-work")
    assert updated.status_code == 200, updated.text
    second = updated.json()["data"]
    assert second["row_version"] == 2 and second["name"] == fields["name"] and second["changed"] is True

    replay = await write(c, "POST", FIELDS, key="create-work")
    assert replay.status_code == 201 and replay.json()["data"] == first
    replay = await write(c, "PATCH", fields, path=path, key="edit-work")
    assert replay.status_code == 200 and replay.json()["data"] == second

    reused = await write(c, "PATCH", fields | {"name": "Інша назва"}, path=path, key="edit-work")
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    stale = await write(c, "PATCH", fields, path=path, key="stale-edit")
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
    assert tuple(map(len, snapshot(c))) == (1, 2, 2)


@pytest.mark.asyncio
async def test_write_checks_key_fields_and_current_membership(work_items_http):
    c = work_items_http
    missing = await write(c, "POST", FIELDS)
    assert missing.status_code == 422, missing.text
    invalid = await write(c, "PATCH", {"expected_row_version": 1, "name": None},
                          path=f"/{uuid4()}", key="null-name")
    assert invalid.status_code == 422, invalid.text
    c.membership = False
    denied = await write(c, "POST", FIELDS, key="forbidden-create")
    assert denied.status_code == 403, denied.text
    assert snapshot(c) == ([], [], [])


def test_write_openapi_advertises_exact_versions_and_required_key(work_items_http):
    schema = work_items_http.app.openapi()
    paths = schema["paths"]
    for operation in (paths[PATH]["post"], paths[PATH + "/{item_id}"]["patch"]):
        keys = [param for param in operation["parameters"] if param["name"] == "Idempotency-Key"]
        assert len(keys) == 1 and keys[0]["required"] is True
    models = schema["components"]["schemas"]
    for model, name in (("WorkItemPatchRequest", "expected_row_version"), ("WorkItemWriteData", "row_version")):
        maximum = models[model]["properties"][name]["maximum"]
        assert type(maximum) is int and maximum == (2**63) - 1
