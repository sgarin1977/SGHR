"""Registered HTTP create and exact read for organization work-type drafts."""
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import insert, update

from api.app import create_app
from api.auth import get_current_actor
from api.errors import ApiHttpError
from api.routes import construction_organization_work_types as routes
from api.routes.construction import get_construction_scoped_session
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.construction.construction_content_translation import ConstructionContentTranslator
from services.module_access import ModuleDisabledError, SuiteDisabledError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_master_work_type_http import master_http
from test_construction_03_master_work_type_service import WORK, catalog
from test_construction_03_organization_work_type_draft import organization, payload, rows
from test_construction_03_organization_work_type_parameters import definition as parameter_definition
from test_construction_03_organization_work_type_workflow import keyed_organization, receipts


PATH = "/api/v1/construction/settings/organization-work-types"


@pytest.fixture
def http_case(keyed_organization, master_http):
    c = keyed_organization
    assert c is master_http

    async def workflow(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return c.workflow

    async def draft_service(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return c.org_service

    c.app.dependency_overrides.update({
        routes.get_draft_workflow: workflow,
        routes.get_draft_service: draft_service,
    })
    return c


async def call(c, method, *, path="", data=None, keys=(), params=None):
    headers = [("X-Request-ID", "organization-work-type-http")]
    headers.extend(("Idempotency-Key", key) for key in keys)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.request(method, PATH + path, json=data, headers=headers, params=params)


@pytest.mark.asyncio
async def test_create_replay_and_exact_tenant_draft(http_case):
    c = http_case
    body = payload(source_master_work_type_id=str(WORK))
    first = await call(c, "POST", data=body, keys=("draft-key",))
    assert first.status_code == 201, first.text
    data = first.json()["data"]
    assert data["status"] == "DRAFT" and data["version_row_version"] == 1
    assert first.headers["cache-control"] == "private, no-store"

    replay = await call(c, "POST", data=body, keys=("draft-key",))
    assert replay.status_code == 201, replay.text
    assert replay.json()["data"] == data
    conflict = await call(c, "POST", data=body | {"active": False}, keys=("draft-key",))
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    exact = await call(c, "GET", path=f'/{data["work_type_id"]}/drafts/{data["version_id"]}')
    assert exact.status_code == 200, exact.text
    assert exact.headers["cache-control"] == "private, no-store"
    draft = exact.json()["data"]
    assert draft["work_type"]["id"] == data["work_type_id"]
    assert draft["work_type"]["source_master_work_type_id"] == str(WORK)
    assert draft["version"]["id"] == data["version_id"]
    assert draft["version"]["name"] == "Wall coating" and draft["version"]["status"] == "DRAFT"
    assert len(draft["parameters"]) == 1 and draft["parameters"][0]["parameter_code"] == "LENGTH"
    assert c.org_service.create_draft.await_count == c.events.create_event.await_count == 1
    assert len(receipts(c)) == 1 and c.session.commits == 2
    assert c.rates.ensure_authenticated_user_allowed.await_count == 4


@pytest.mark.asyncio
async def test_foreign_missing_and_published_drafts_have_same_not_found(http_case):
    c = http_case
    root_id, version_id = uuid4(), uuid4()
    c.sync.execute(insert(c.org_repo.work_types).values(
        id=root_id, tenant_id=c.foreign, code="OTHER", active=True, created_by=c.user,
    ))
    c.sync.execute(insert(c.org_repo.versions).values(
        id=version_id, tenant_id=c.foreign, organization_work_type_id=root_id,
        version=1, status="DRAFT", created_by=c.user, **payload()["version"],
    ))
    c.sync.commit()
    owned = await call(c, "POST", data=payload(parameters=[]), keys=("own-draft",))
    assert owned.status_code == 201, owned.text
    data = owned.json()["data"]
    owned_path = f'/{data["work_type_id"]}/drafts/{data["version_id"]}'
    empty = await call(c, "GET", path=owned_path)
    assert empty.status_code == 200, empty.text
    assert empty.json()["data"]["parameters"] == []

    c.sync.execute(update(c.org_repo.versions).where(c.org_repo.versions.c.tenant_id == c.tenant).values(
        status="PUBLISHED", published_at=c.now,
    ))
    c.sync.commit()
    results = [
        await call(c, "GET", path=path)
        for path in (f"/{root_id}/drafts/{version_id}", f"/{uuid4()}/drafts/{uuid4()}", owned_path)
    ]
    assert all(response.status_code == 404 for response in results), [response.text for response in results]
    assert results[0].json() == results[1].json() == results[2].json()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "GET"])
@pytest.mark.parametrize("gate", ["auth", "suite", "core", "rate", "permission", "membership"])
async def test_routes_enforce_existing_platform_and_construction_gates(http_case, method, gate):
    c = http_case
    status = 403
    if gate == "auth":
        def deny():
            raise ApiHttpError(status_code=401, code="authentication_required", message="Authentication required.")

        c.app.dependency_overrides[get_current_actor] = deny
        status = 401
    elif gate == "suite":
        c.suite.require_enabled.side_effect = SuiteDisabledError()
    elif gate == "core":
        c.core.require_enabled.side_effect = ModuleDisabledError()
    elif gate == "rate":
        c.rates.ensure_authenticated_user_allowed.side_effect = ApiRequestRateLimitExceededError()
        status = 429
    elif gate == "permission":
        c.grant.role, c.grant.scope_type = "OBSERVER", "project"
    else:
        c.membership = False
    if method == "POST":
        result = await call(c, method, data=payload(), keys=("draft-key",))
    else:
        result = await call(c, method, path=f"/{uuid4()}/drafts/{uuid4()}")
    assert result.status_code == status, result.text
    c.org_service.create_draft.assert_not_awaited()
    assert not any(rows(c)) and not receipts(c)


@pytest.mark.asyncio
async def test_required_key_and_no_request_tenant_selector(http_case):
    c = http_case
    for data, keys, params in (
        (payload(), (), None),
        (payload(), ("duplicate", "duplicate"), None),
        (payload(tenant_id=str(c.foreign)), ("draft-key",), None),
        (payload(), ("draft-key",), {"tenant_id": str(c.foreign)}),
    ):
        result = await call(c, "POST", data=data, keys=keys, params=params)
        assert result.status_code == 422, result.text
    result = await call(c, "GET", path=f"/{uuid4()}/drafts/{uuid4()}", params={"tenant_id": str(c.foreign)})
    assert result.status_code == 422, result.text
    c.org_service.create_draft.assert_not_awaited()
    assert not any(rows(c)) and not receipts(c)


@pytest.mark.asyncio
async def test_read_rechecks_membership_after_fetch(http_case):
    c = http_case
    created = await call(c, "POST", data=payload(), keys=("draft-key",))
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    read = c.org_repo.read_draft

    async def revoke(**values):
        result = await read(**values)
        c.membership = False
        return result

    c.org_repo.read_draft = revoke
    denied = await call(c, "GET", path=f'/{data["work_type_id"]}/drafts/{data["version_id"]}')
    assert denied.status_code == 403, denied.text
    assert "Wall coating" not in denied.text


def test_registered_openapi_exact_routes_and_row_versions():
    schema = create_app().openapi()
    post = schema["paths"][PATH]["post"]
    catalog = schema["paths"][PATH]["get"]
    assert {"200", "403", "429"} <= set(catalog["responses"])
    params = {(p["in"], p["name"]): p for p in catalog["parameters"]}
    assert set(params) == {
        ("query", "cursor"), ("query", "limit"), ("query", "published_only"),
        ("query", "include_translations"), ("query", "include_classification"),
    }
    classification = params[("query", "include_classification")]
    assert classification["required"] is False
    assert classification["schema"]["default"] == "false"
    assert set(classification["schema"]["enum"]) == {"true", "false"}
    published_only = params[("query", "published_only")]
    assert published_only["required"] is False
    assert published_only["schema"]["type"] == "string"
    assert set(published_only["schema"]["enum"]) == {"true", "false"}
    assert published_only["schema"]["default"] == "false"
    revision = schema["paths"][PATH + "/{work_type_id}/drafts"]["post"]
    assert {"201", "409", "429"} <= set(revision["responses"])
    assert any(p["name"] == "Idempotency-Key" and p["required"] for p in revision["parameters"])
    published = schema["paths"][PATH + "/{work_type_id}/versions/{version_id}"]["get"]
    assert {"200", "404", "429"} <= set(published["responses"])
    assert {(p["in"], p["name"]) for p in published["parameters"]} == {
        ("path", "work_type_id"), ("path", "version_id"), ("query", "include_translations"),
    }
    detail = schema["paths"][PATH + "/{work_type_id}/drafts/{version_id}"]["get"]
    patch = schema["paths"][PATH + "/{work_type_id}/drafts/{version_id}"]["patch"]
    assert {"200", "409", "429"} <= set(patch["responses"])
    assert any(p["name"] == "Idempotency-Key" and p["required"] for p in patch["parameters"])
    expected = schema["components"]["schemas"]["OrganizationWorkTypeDefinitionPatchRequest"]["properties"]["expected_row_version"]
    assert type(expected["maximum"]) is int and expected["maximum"] == 2**63 - 1
    publication = schema["paths"][PATH + "/{work_type_id}/drafts/{version_id}/publish"]["post"]
    assert {"200", "409", "429"} <= set(publication["responses"])
    assert any(p["name"] == "Idempotency-Key" and p["required"] for p in publication["parameters"])
    parameter_path = PATH + "/{work_type_id}/drafts/{version_id}/parameters"
    for method, path, success in (
        ("post", parameter_path, "201"), ("put", parameter_path + "/{parameter_id}", "200"),
    ):
        parameter_write = schema["paths"][path][method]
        assert {success, "409", "429"} <= set(parameter_write["responses"])
        assert any(p["name"] == "Idempotency-Key" and p["required"] for p in parameter_write["parameters"])
    for title, name in (
        ("OrganizationWorkTypeParameterWriteRequest", "expected_row_version"),
        ("OrganizationWorkTypeParameterWriteData", "row_version"),
        ("OrganizationWorkTypePublicationRequest", "expected_row_version"),
        ("OrganizationWorkTypePublicationData", "row_version"),
        ("OrganizationWorkTypeRevisionRequest", "expected_work_type_row_version"),
        ("OrganizationWorkTypeRevisionData", "work_type_row_version"),
    ):
        bound = schema["components"]["schemas"][title]["properties"][name]
        assert type(bound["maximum"]) is int and bound["maximum"] == 2**63 - 1
    assert {"201", "409", "429"} <= set(post["responses"])
    assert any(p["in"] == "header" and p["name"] == "Idempotency-Key" and p["required"]
               for p in post["parameters"])
    assert {(parameter["in"], parameter["name"]) for parameter in detail["parameters"]} == {
        ("path", "work_type_id"), ("path", "version_id"),
    }
    for model in (
        "OrganizationWorkTypeIdentityState", "OrganizationWorkTypeDraftVersionState",
        "OrganizationWorkTypePublishedVersionState",
    ):
        field = schema["components"]["schemas"][model]["properties"]["row_version"]
        assert type(field["maximum"]) is int and field["maximum"] == 2**63 - 1
        assert field["format"] == "int64"


@pytest.mark.asyncio
async def test_draft_patch_replays_exact_result_after_a_later_edit(http_case):
    c = http_case
    created = await call(c, "POST", data=payload(), keys=("initial-key",))
    assert created.status_code == 201, created.text
    ref = created.json()["data"]
    path = f'/{ref["work_type_id"]}/drafts/{ref["version_id"]}'

    first_body = {"expected_row_version": 1, "name": "First title", "appearance_rule": {"visible": True}}
    first = await call(c, "PATCH", path=path, data=first_body, keys=("edit-a",))
    assert first.status_code == 200, first.text
    original = first.json()["data"]
    assert first.headers["cache-control"] == "private, no-store"
    assert original["changed"] is True and original["version"]["row_version"] == 2
    assert original["version"]["source_language"] == "en"

    later = await call(c, "PATCH", path=path, keys=("edit-b",), data={
        "expected_row_version": 2, "name": "Latest title", "appearance_rule": None,
    })
    assert later.status_code == 200, later.text
    assert later.json()["data"]["version"]["row_version"] == 3
    replay = await call(c, "PATCH", path=path, data=first_body, keys=("edit-a",))
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == original

    reused = await call(c, "PATCH", path=path, data=first_body | {"expected_row_version": 3}, keys=("edit-a",))
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    stale = await call(c, "PATCH", path=path, data=first_body, keys=("new-stale-key",))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"

    no_change = await call(c, "PATCH", path=path, keys=("edit-noop",), data={
        "expected_row_version": 3, "name": "Latest title", "appearance_rule": None,
    })
    assert no_change.status_code == 200, no_change.text
    assert no_change.json()["data"]["changed"] is False
    assert no_change.json()["data"]["version"]["row_version"] == 3

    current = await call(c, "GET", path=path)
    assert current.status_code == 200, current.text
    assert current.json()["data"]["version"]["name"] == "Latest title"
    assert current.json()["data"]["version"]["appearance_rule"] is None
    assert len(current.json()["data"]["parameters"]) == 1
    assert len(receipts(c)) == 4 and c.events.create_event.await_count == 3


@pytest.mark.asyncio
async def test_draft_patch_requires_valid_key_fields_and_fresh_authority(http_case):
    c = http_case
    created = await call(c, "POST", data=payload(), keys=("initial-key",))
    assert created.status_code == 201, created.text
    ref = created.json()["data"]
    path = f'/{ref["work_type_id"]}/drafts/{ref["version_id"]}'
    for body, key in (
        ({"expected_row_version": 1, "name": "New title"}, ()),
        ({"expected_row_version": True, "name": "New title"}, ("edit",)),
        ({"expected_row_version": 1, "name": None}, ("edit",)),
        ({"expected_row_version": 1, "status": "PUBLISHED"}, ("edit",)),
    ):
        invalid = await call(c, "PATCH", path=path, data=body, keys=key)
        assert invalid.status_code == 422, invalid.text
    c.membership = False
    denied = await call(c, "PATCH", path=path, keys=("edit",), data={
        "expected_row_version": 1, "name": "New title",
    })
    assert denied.status_code == 403, denied.text
    assert c.events.create_event.await_count == 1 and len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_draft_patch_rolls_back_definition_and_audit_if_receipt_completion_fails(http_case):
    c = http_case
    created = await call(c, "POST", data=payload(), keys=("initial-key",))
    assert created.status_code == 201, created.text
    ref = created.json()["data"]
    path = f'/{ref["work_type_id"]}/drafts/{ref["version_id"]}'
    c.fail_complete = "error"
    failed = await call(c, "PATCH", path=path, keys=("edit-key",), data={
        "expected_row_version": 1, "name": "Lost title",
    })
    assert failed.status_code == 500, failed.text
    assert "private failure" not in failed.text
    saved = await call(c, "GET", path=path)
    assert saved.status_code == 200, saved.text
    version = saved.json()["data"]["version"]
    assert version["name"] == "Wall coating" and version["row_version"] == 1
    assert c.events.create_event.await_count == 2
    assert len(rows(c)[-1]) == len(receipts(c)) == 1



async def create_draft_for_parameters(c):
    response = await call(c, "POST", data=payload(), keys=("initial-draft",))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    return f'/{data["work_type_id"]}/drafts/{data["version_id"]}'


def parameter_body(expected, **fields):
    return {"expected_row_version": expected, "definition": parameter_definition(**fields)}


@pytest.mark.asyncio
async def test_parameter_write_receipts_and_shared_draft_version(http_case):
    c = http_case
    draft = await create_draft_for_parameters(c)
    collection = draft + "/parameters"
    added = await call(c, "POST", path=collection, data=parameter_body(1), keys=("add-parameter",))
    assert added.status_code == 201, added.text
    initial = added.json()["data"]
    assert initial["created"] is True and initial["changed"] is True and initial["row_version"] == 2
    exact = f'{collection}/{initial["parameter"]["id"]}'

    edit_body = parameter_body(2, label="Width", sort_order=0)
    updated = await call(c, "PUT", path=exact, data=edit_body, keys=("edit-parameter",))
    assert updated.status_code == 200, updated.text
    changed = updated.json()["data"]
    assert changed["created"] is False and changed["changed"] is True and changed["row_version"] == 3
    assert changed["parameter"]["id"] == initial["parameter"]["id"]

    add_replay = await call(c, "POST", path=collection, data=parameter_body(1), keys=("add-parameter",))
    assert add_replay.status_code == 201 and add_replay.json()["data"] == initial
    edit_replay = await call(c, "PUT", path=exact, data=edit_body, keys=("edit-parameter",))
    assert edit_replay.status_code == 200 and edit_replay.json()["data"] == changed

    stale = await call(c, "PUT", path=exact, data=edit_body, keys=("new-stale-key",))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
    reused = await call(c, "PUT", path=exact, data=parameter_body(3, label="Updated"), keys=("edit-parameter",))
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    snapshot = await call(c, "GET", path=draft)
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["data"]["version"]["row_version"] == 3
    assert snapshot.json()["data"]["parameters"][0]["label"] == "Width"
    assert c.events.create_event.await_count == len(receipts(c)) == 3


@pytest.mark.asyncio
async def test_parameter_write_rejects_invalid_keys_scope_and_duplicate_codes(http_case):
    c = http_case
    draft = await create_draft_for_parameters(c)
    collection = draft + "/parameters"
    without_key = await call(c, "POST", path=collection, data=parameter_body(1))
    assert without_key.status_code == 422, without_key.text
    missing = await call(c, "PUT", path=f"{collection}/{uuid4()}", data=parameter_body(1), keys=("edit-missing",))
    assert missing.status_code == 404, missing.text
    existing = await call(
        c, "POST", path=collection, data=parameter_body(1, parameter_code="LENGTH"), keys=("duplicate",),
    )
    assert existing.status_code == 409 and existing.json()["error"]["code"] == "WORK_TYPE_PARAMETER_CODE_CONFLICT"
    bad = await call(c, "POST", path=collection, data=parameter_body(1, tenant_id=str(c.foreign)), keys=("bad",))
    assert bad.status_code == 422, bad.text
    assert len(rows(c)[2]) == c.events.create_event.await_count == len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_parameter_write_rolls_back_when_key_completion_fails(http_case):
    c = http_case
    draft = await create_draft_for_parameters(c)
    c.fail_complete = "error"
    failed = await call(c, "POST", path=draft + "/parameters", data=parameter_body(1), keys=("fails",))
    assert failed.status_code == 500, failed.text
    saved = await call(c, "GET", path=draft)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["version"]["row_version"] == 1
    assert len(saved.json()["data"]["parameters"]) == len(rows(c)[-1]) == len(receipts(c)) == 1
    assert c.events.create_event.await_count == 2



@pytest.fixture
def publication_http(http_case):
    c = http_case
    c.org_repo.versions.c.published_at.type = LocalUTC()
    return c


@pytest.mark.asyncio
async def test_publish_replays_original_result_after_draft_leaves_editable_resource(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    path = draft + "/publish"
    body = {"expected_row_version": 1}
    published = await call(c, "POST", path=path, data=body, keys=("publish",))
    assert published.status_code == 200, published.text
    result = published.json()["data"]
    assert published.headers["cache-control"] == "private, no-store"
    assert result["status"] == "PUBLISHED" and result["row_version"] == 2
    assert datetime.fromisoformat(result["published_at"]) == c.now

    hidden = await call(c, "GET", path=draft)
    assert hidden.status_code == 404, hidden.text
    replay = await call(c, "POST", path=path, data=body, keys=("publish",))
    assert replay.status_code == 200 and replay.json()["data"] == result
    reused = await call(c, "POST", path=path, data={"expected_row_version": 2}, keys=("publish",))
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    fresh = await call(c, "POST", path=path, data={"expected_row_version": 2}, keys=("fresh",))
    assert fresh.status_code == 404, fresh.text
    assert len(rows(c)[-1]) == len(receipts(c)) == 2
    assert c.events.create_event.await_args.kwargs["event_type"] == "construction_organization_work_type_published"


@pytest.mark.asyncio
async def test_publish_requires_key_expected_version_and_current_membership(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    path = draft + "/publish"
    no_key = await call(c, "POST", path=path, data={"expected_row_version": 1})
    assert no_key.status_code == 422, no_key.text
    invalid = await call(c, "POST", path=path, data={"expected_row_version": True}, keys=("bad",))
    assert invalid.status_code == 422, invalid.text
    stale = await call(c, "POST", path=path, data={"expected_row_version": 2}, keys=("stale",))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
    c.membership = False
    denied = await call(c, "POST", path=path, data={"expected_row_version": 1}, keys=("denied",))
    assert denied.status_code == 403, denied.text
    assert rows(c)[1][0]["status"] == "DRAFT"
    assert c.events.create_event.await_count == len(receipts(c)) == 1


@pytest.mark.asyncio
async def test_publish_rolls_back_if_receipt_completion_fails(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    c.fail_complete = "error"
    failed = await call(
        c, "POST", path=draft + "/publish", data={"expected_row_version": 1}, keys=("publish",),
    )
    assert failed.status_code == 500, failed.text
    assert "private failure" not in failed.text

    saved = await call(c, "GET", path=draft)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["version"]["row_version"] == 1
    assert c.events.create_event.await_count == 2
    assert len(rows(c)[-1]) == len(receipts(c)) == 1



@pytest.mark.asyncio
async def test_published_read_uses_exact_version_and_keeps_history_after_deactivation(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    published = await call(c, "POST", path=draft + "/publish", data={"expected_row_version": 1}, keys=("publish",))
    assert published.status_code == 200, published.text
    state = published.json()["data"]
    work_type_id, version_id = state["work_type_id"], state["version_id"]
    old = dict(rows(c)[1][0])
    new_id = uuid4()
    c.sync.execute(insert(c.org_repo.versions).values(
        **(old | {"id": new_id, "version": 2, "name": "Newer version"}),
    ))
    c.sync.execute(update(c.org_repo.work_types).values(active=False))
    c.sync.commit()

    old_version = await call(c, "GET", path=f"/{work_type_id}/versions/{version_id}")
    assert old_version.status_code == 200, old_version.text
    assert old_version.headers["cache-control"] == "private, no-store"
    data = old_version.json()["data"]
    assert data["work_type"]["id"] == work_type_id and data["work_type"]["active"] is False
    assert data["version"]["id"] == version_id and data["version"]["version"] == 1
    assert data["version"]["name"] == "Wall coating" and data["version"]["status"] == "PUBLISHED"
    assert datetime.fromisoformat(data["version"]["published_at"]) == c.now
    assert [item["parameter_code"] for item in data["parameters"]] == ["LENGTH"]

    newer = await call(c, "GET", path=f"/{work_type_id}/versions/{new_id}")
    assert newer.status_code == 200, newer.text
    assert newer.json()["data"]["version"]["name"] == "Newer version"
    assert newer.json()["data"]["parameters"] == []
    assert c.events.create_event.await_count == 2 and len(receipts(c)) == 2


@pytest.mark.asyncio
async def test_own_draft_future_and_foreign_versions_match_missing_response(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    work_type_id, version_id = draft.strip("/").split("/drafts/")
    path = f"/{work_type_id}/versions/{version_id}"
    draft_response = await call(c, "GET", path=path)

    c.sync.execute(update(c.org_repo.versions).values(
        status="PUBLISHED", published_at=c.now + timedelta(hours=1),
    ))
    foreign_root, foreign_version = uuid4(), uuid4()
    c.sync.execute(insert(c.org_repo.work_types).values(
        id=foreign_root, tenant_id=c.foreign, code="OTHER", active=True, created_by=c.user,
    ))
    c.sync.execute(insert(c.org_repo.versions).values(
        id=foreign_version, tenant_id=c.foreign, organization_work_type_id=foreign_root,
        version=1, status="PUBLISHED", published_at=c.now, created_by=c.user, **payload()["version"],
    ))
    c.sync.commit()

    future = await call(c, "GET", path=path)
    foreign = await call(c, "GET", path=f"/{foreign_root}/versions/{foreign_version}")
    missing = await call(c, "GET", path=f"/{uuid4()}/versions/{uuid4()}")
    for response in (draft_response, future, foreign, missing):
        assert response.status_code == 404, response.text
        assert response.json() == missing.json()


@pytest.mark.asyncio
async def test_published_read_rechecks_authority_after_load(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    published = await call(c, "POST", path=draft + "/publish", data={"expected_row_version": 1}, keys=("publish",))
    assert published.status_code == 200, published.text
    state = published.json()["data"]
    read = c.org_repo.read_published_version

    async def revoke(**kwargs):
        result = await read(**kwargs)
        c.membership = False
        return result

    c.org_repo.read_published_version = revoke
    path = f'/{state["work_type_id"]}/versions/{state["version_id"]}'
    denied = await call(c, "GET", path=path)
    assert denied.status_code == 403, denied.text
    assert "Wall coating" not in denied.text



async def published_base_for_revision(c):
    draft = await create_draft_for_parameters(c)
    response = await call(
        c, "POST", path=draft + "/publish", data={"expected_row_version": 1}, keys=("base-publication",),
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_mode", ["verified", "automatic", "foreign"])
async def test_published_work_type_translation_uses_organization_sources(publication_http, cache_mode):
    c = publication_http
    state = await published_base_for_revision(c)
    path = f"/{state['work_type_id']}/versions/{state['version_id']}"
    c.actor.language_code = "pl"
    stored = {}

    async def get(*, tenant_id, key, for_update=False):
        assert tenant_id == c.actor.tenant_id
        assert (key.source_language, key.target_language, key.source_version) == ("en", "pl", 1)
        if key.field_name == "name":
            assert key.entity_type == "construction.organization_work_type_version"
            assert key.entity_id == UUID(state["version_id"])
            original, translated = "Wall coating", "Powłoka ścienna"
        else:
            assert key.field_name == "label"
            assert key.entity_type == "construction.organization_work_type_parameter"
            assert key.entity_id == UUID(canonical["parameters"][0]["id"])
            original, translated = "LENGTH", "Długość"
        assert key.source_text_hash == sha256(original.encode()).hexdigest()
        if cache_mode == "automatic":
            return stored.get(key)
        return {
            **vars(key), "tenant_id": c.foreign if cache_mode == "foreign" else tenant_id,
            "translated_text": translated, "translation_status": "VERIFIED",
            "translated_at": c.now, "reviewed_by": None,
        }

    async def save(*, tenant_id, record, as_of):
        assert tenant_id == c.actor.tenant_id and as_of == c.now
        result = {
            **vars(record.key), "tenant_id": tenant_id, "translated_text": record.translated_text,
            "translation_status": record.translation_status.value,
            "translated_at": record.translated_at, "reviewed_by": None,
        }
        stored[record.key] = result
        return result

    async def translate(*, text, source_language, target_language):
        assert (source_language, target_language) == ("en", "pl")
        return {"Wall coating": "Powłoka ścienna", "LENGTH": "Długość"}[text]

    cache = SimpleNamespace(
        session=c.session, get_exact=AsyncMock(side_effect=get), insert_automatic=AsyncMock(side_effect=save),
    )
    provider = SimpleNamespace(translate=AsyncMock(side_effect=translate))
    c.org_service.translation_repository = cache
    c.org_service.translator_factory = lambda: ConstructionContentTranslator(
        provider=provider, now_provider=lambda: c.now,
    )
    before = c.session.commits
    plain = await call(c, "GET", path=path)
    assert plain.status_code == 200, plain.text
    canonical = plain.json()["data"]
    assert plain.json()["meta"] == {}
    cache.get_exact.assert_not_awaited()

    result = await call(c, "GET", path=path, params={"include_translations": "true"})
    if cache_mode == "foreign":
        assert result.status_code == 500, result.text
        provider.translate.assert_not_awaited()
        assert c.session.commits == before
        return
    assert result.status_code == 200, result.text
    assert result.json()["data"] == canonical
    expected = {"localized": {
        "language": "pl", "name": "Powłoka ścienna", "parameters": {"LENGTH": "Długość"},
    }}
    assert result.json()["meta"] == expected
    repeat = await call(c, "GET", path=path, params={"include_translations": "true"})
    assert repeat.status_code == 200 and repeat.json()["meta"] == expected
    listing = await call(c, "GET", params={"include_translations": "true"})
    assert listing.status_code == 200, listing.text
    assert listing.json()["meta"]["localized_names"] == {state["version_id"]: "Powłoka ścienna"}
    assert listing.json()["data"][0]["latest_version"]["name"] == "Wall coating"
    count = 2 if cache_mode == "automatic" else 0
    assert provider.translate.await_count == cache.insert_automatic.await_count == count
    assert c.session.commits == before + (count > 0)


@pytest.mark.asyncio
async def test_revision_creation_replays_original_ids_and_copies_exact_published_data(publication_http):
    c = publication_http
    base = await published_base_for_revision(c)
    path = f'/{base["work_type_id"]}/drafts'
    body = {"base_version_id": base["version_id"], "expected_work_type_row_version": 1}
    first = await call(c, "POST", path=path, data=body, keys=("revision-a",))
    assert first.status_code == 201, first.text
    result = first.json()["data"]
    assert first.headers["cache-control"] == "private, no-store"
    assert result["status"] == "DRAFT" and result["version"] == 2 and result["version_row_version"] == 1
    assert result["base_version_id"] == base["version_id"] != result["version_id"]

    replay = await call(c, "POST", path=path, data=body, keys=("revision-a",))
    assert replay.status_code == 201 and replay.json()["data"] == result
    reused = await call(c, "POST", path=path, data=body | {"base_version_id": str(uuid4())}, keys=("revision-a",))
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    another = await call(c, "POST", path=path, data=body, keys=("revision-b",))
    assert another.status_code == 201, another.text
    assert another.json()["data"]["version"] == 3

    draft = await call(c, "GET", path=f'{path}/{result["version_id"]}')
    source = await call(c, "GET", path=f'/{base["work_type_id"]}/versions/{base["version_id"]}')
    assert draft.status_code == source.status_code == 200
    draft_data, source_data = draft.json()["data"], source.json()["data"]
    assert draft_data["version"]["name"] == source_data["version"]["name"] == "Wall coating"
    assert draft_data["parameters"][0]["parameter_code"] == source_data["parameters"][0]["parameter_code"] == "LENGTH"
    assert draft_data["parameters"][0]["id"] != source_data["parameters"][0]["id"]
    assert len(receipts(c)) == c.events.create_event.await_count == 4


@pytest.mark.asyncio
async def test_revision_creation_rejects_draft_base_stale_version_and_missing_key(publication_http):
    c = publication_http
    draft = await create_draft_for_parameters(c)
    work_type_id, draft_id = draft.strip("/").split("/drafts/")
    path = f"/{work_type_id}/drafts"
    body = {"base_version_id": draft_id, "expected_work_type_row_version": 1}
    missing = await call(c, "POST", path=path, data=body)
    assert missing.status_code == 422, missing.text
    unpublished = await call(c, "POST", path=path, data=body, keys=("revision",))
    assert unpublished.status_code == 404, unpublished.text
    published = await call(
        c, "POST", path=draft + "/publish", data={"expected_row_version": 1}, keys=("base-publication",),
    )
    assert published.status_code == 200, published.text
    stale = await call(c, "POST", path=path, data=body | {"expected_work_type_row_version": 2}, keys=("revision",))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"
    assert len(rows(c)[1]) == 1
    assert len(receipts(c)) == c.events.create_event.await_count == 2


@pytest.mark.asyncio
async def test_revision_rolls_back_copies_and_audit_on_receipt_failure(publication_http):
    c = publication_http
    base = await published_base_for_revision(c)
    c.fail_complete = "error"
    failed = await call(
        c, "POST", path=f'/{base["work_type_id"]}/drafts', keys=("revision",),
        data={"base_version_id": base["version_id"], "expected_work_type_row_version": 1},
    )
    assert failed.status_code == 500, failed.text
    _, (version,), (parameter,), audits = rows(c)
    assert str(version["id"]) == str(parameter["organization_work_type_version_id"]) == base["version_id"]
    assert version["status"] == "PUBLISHED"
    assert c.events.create_event.await_count == 3 and len(audits) == len(receipts(c)) == 2



@pytest.mark.asyncio
async def test_catalog_pages_current_organization_including_disabled_and_draft_types(publication_http):
    c = publication_http
    created = [
        await call(c, "POST", data=payload(code=code, active=active), keys=(code,))
        for code, active in (("DISABLED", False), ("ENABLED", True))
    ]
    assert all(response.status_code == 201 for response in created)
    ordered = sorted(response.json()["data"]["work_type_id"] for response in created)
    c.sync.execute(insert(c.org_repo.work_types).values(
        id=uuid4(), tenant_id=c.foreign, code="OTHER", active=True, created_by=c.user,
    ))
    c.sync.commit()

    page = await call(c, "GET", params={"limit": 1})
    assert page.status_code == 200, page.text
    assert page.headers["cache-control"] == "private, no-store"
    items = page.json()["data"]
    assert len(items) == 1 and items[0]["work_type"]["id"] == ordered[0]
    cursor = page.json()["meta"]["pagination"]["next_cursor"]

    second = await call(c, "GET", params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    selected = second.json()["data"]
    assert len(selected) == 1 and selected[0]["work_type"]["id"] == ordered[1]
    assert second.json()["meta"]["pagination"]["next_cursor"] is None
    assert {item["work_type"]["active"] for item in items + selected} == {False, True}
    assert all(item["latest_version"]["status"] == "DRAFT" for item in items + selected)
    assert c.events.create_event.await_count == len(receipts(c)) == 2


@pytest.mark.asyncio
async def test_catalog_preview_uses_highest_visible_version(publication_http):
    c = publication_http
    base = await published_base_for_revision(c)
    original, = rows(c)[1]
    c.sync.execute(insert(c.org_repo.versions).values(
        **(dict(original) | {
            "id": uuid4(), "version": 2, "name": "Future version", "published_at": c.now + timedelta(hours=1),
        }),
    ))
    c.sync.commit()
    page = await call(c, "GET")
    assert page.status_code == 200, page.text
    assert page.json()["data"][0]["latest_version"]["version_id"] == base["version_id"]

    revised = await call(c, "POST", path=f'/{base["work_type_id"]}/drafts', keys=("revision",), data={
        "base_version_id": base["version_id"], "expected_work_type_row_version": 1,
    })
    assert revised.status_code == 201, revised.text
    next_page = await call(c, "GET")
    assert next_page.status_code == 200, next_page.text
    assert next_page.json()["data"][0]["latest_version"] == {
        "version_id": revised.json()["data"]["version_id"], "version": 3,
        "name": "Wall coating", "status": "DRAFT", "published_at": None,
    }

    assert "classifications" not in next_page.json()["meta"]
    version_id = revised.json()["data"]["version_id"]
    c.sync.execute(
        update(c.org_repo.versions)
        .where(c.org_repo.versions.c.id == UUID(version_id))
        .values(category_code="CUSTOM_TEST", survey_phase_code="DEMOLITION")
    )
    c.sync.commit()
    classified = await call(c, "GET", params={"include_classification": "true"})
    assert classified.status_code == 200, classified.text
    assert classified.json()["meta"]["classifications"] == {
        version_id: {"category_code": "CUSTOM_TEST", "survey_phase_code": "DEMOLITION"},
    }
    published_classified = await call(c, "GET", params={
        "published_only": "true", "include_classification": "true",
    })
    assert published_classified.status_code == 200, published_classified.text
    assert published_classified.json()["meta"]["classifications"] == {
        base["version_id"]: {
            "category_code": original["category_code"],
            "survey_phase_code": original["survey_phase_code"],
        },
    }

    published = await call(c, "GET", params={"published_only": "true"})
    assert published.status_code == 200, published.text
    assert published.json()["data"][0]["latest_version"]["version_id"] == base["version_id"]
    assert published.json()["data"][0]["latest_version"]["status"] == "PUBLISHED"


@pytest.mark.asyncio
async def test_catalog_validates_cursor_context_and_current_permission(http_case):
    c = http_case
    foreign = SimpleNamespace(tenant_id=c.foreign, user_id=c.user)
    foreign_cursor = routes.encode_catalog_cursor(uuid4(), actor=foreign)
    for params in (
        {"cursor": foreign_cursor}, {"cursor": "bad"},
        [("limit", "1"), ("limit", "2")], {"tenant_id": str(c.foreign)},
    ):
        wrong = await call(c, "GET", params=params)
        assert wrong.status_code == 422, wrong.text
    c.membership = False
    denied = await call(c, "GET")
    assert denied.status_code == 403, denied.text
    assert not any(rows(c)) and not receipts(c)

# CON_039_TELEGRAM_QUESTION_BINDING_V1
