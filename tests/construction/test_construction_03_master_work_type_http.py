"""Registered HTTP boundary for CON-021 using the local settings authorization fixture."""
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service, get_tenant_suite_access_service,
)
from api.errors import ApiHttpError
from api.routes import construction_master_work_types as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.construction.construction_content_translation import ConstructionContentTranslator
from services.construction.construction_master_work_types import MasterWorkTypeCursor
from services.module_access import ModuleDisabledError, SuiteDisabledError
from test_construction_03_master_work_type_service import WORK, VERSION, case, catalog, onboarding, parameter, row

from test_construction_03_work_type_settings_write import records, settings

PATH = "/api/v1/construction/settings/master-work-types"
DETAIL = f"/{WORK}/versions/{VERSION}"
SETTINGS = f"/{WORK}/settings"


@pytest.fixture
def master_http(catalog):
    c = catalog
    c.app = create_app()
    c.suite = NS(require_enabled=AsyncMock())
    c.core = NS(require_enabled=AsyncMock())
    c.rates = NS(ensure_authenticated_user_allowed=AsyncMock())

    async def session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.progress.resolver.resolve(actor=c.actor)

    async def service(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return c.catalog

    c.app.dependency_overrides[get_current_actor] = lambda: c.actor
    c.app.dependency_overrides[get_construction_scoped_session] = session
    c.app.dependency_overrides[get_construction_access_context] = context
    c.app.dependency_overrides[routes.get_master_work_type_service] = service
    c.app.dependency_overrides[get_api_request_rate_limit_service] = lambda: c.rates
    c.app.dependency_overrides[get_tenant_suite_access_service] = lambda: c.suite
    c.app.dependency_overrides[get_tenant_module_access_service] = lambda: c.core
    return c


async def call(c, *, path="", params=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(
            PATH + path, params=params, headers={"X-Request-ID": "master-work-types-http"},
        )


@pytest.mark.asyncio
async def test_registered_routes_read_source_names_and_the_exact_historical_contract(master_http):
    c = master_http
    first = await call(c, params={"limit": 1})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["request_id"] == "master-work-types-http"
    assert body["data"][0]["work_type_id"] == str(WORK)
    assert body["data"][0]["source_language"] == "en"
    assert "ukrainian_names" not in body["meta"]
    assert "appearance_rule" not in body["data"][0]
    assert first.headers["cache-control"] == "private, no-store"
    cursor = body["meta"]["pagination"]["next_cursor"]
    c.master_repository.list_latest.return_value = [row(c, 2, 21)]
    second = await call(c, params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert second.json()["meta"]["pagination"]["next_cursor"] is None
    assert c.master_repository.list_latest.await_args.kwargs["after_work_type_id"] == WORK

    detail = await call(c, path=DETAIL)
    assert detail.status_code == 200, detail.text
    data = detail.json()["data"]
    assert data["version"]["version_id"] == str(VERSION)
    assert data["version"]["active"] is False
    assert data["parameters"][0]["work_type_version_id"] == str(VERSION)
    assert c.rates.ensure_authenticated_user_allowed.await_count == 3
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("gate", ["auth", "suite", "core", "rate", "permission", "membership"])
async def test_catalog_uses_current_platform_and_construction_gates(master_http, gate, write):
    c = master_http
    expected = 403
    if gate == "auth":
        async def denied():
            raise ApiHttpError(status_code=401, code="authentication_required", message="Authentication required.")

        c.app.dependency_overrides[get_current_actor] = denied
        expected = 401
    elif gate == "suite":
        c.suite.require_enabled.side_effect = SuiteDisabledError()
    elif gate == "core":
        c.core.require_enabled.side_effect = ModuleDisabledError()
    elif gate == "rate":
        c.rates.ensure_authenticated_user_allowed.side_effect = ApiRequestRateLimitExceededError()
        expected = 429
    elif gate == "permission":
        c.grant.role, c.grant.scope_type = "OBSERVER", "project"
    else:
        c.membership = False
    response = (
        await patch_settings(c, {"expected_row_version": None, "enabled": False})
        if write else await call(c, path=DETAIL)
    )
    assert response.status_code == expected, response.text
    c.master_repository.get_version.assert_not_awaited()
    c.master_repository.get_latest_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("version, expected", [(1, True), (2, False)])
async def test_ukrainian_projection_preserves_canonical_version(master_http, version, expected):
    c = master_http
    c.actor.language_code = "uk"
    source = row(c, code="WALL_PRIMING", name="Грунтование стен", source_language="ru", version=version)
    c.master_repository.list_latest.return_value = [source]
    c.master_repository.get_version.return_value = source
    args = {"include_translations": "true"}
    listing = await call(c, params=args)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["data"][0]["name"] == "Грунтование стен"
    assert body["meta"]["ukrainian_names"] == ({str(VERSION): "Ґрунтування стін"} if expected else {})
    c.master_repository.list_parameters.return_value = [
        dict(parameter(100, 11, "AREA", 1), label="Площадь грунтования"),
    ]
    detail = await call(c, path=DETAIL, params=args)
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["parameters"][0]["label"] == "Площадь грунтования"
    labels = {"name": "Ґрунтування стін", "parameters": {"AREA": "Площа ґрунтування"}}
    assert detail.json()["meta"] == ({"ukrainian": labels} if expected else {})
    original = await call(c, path=DETAIL)
    assert original.status_code == 200 and original.json()["meta"] == {}
    assert c.session.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "language"), [
    ("VERIFIED", "pl"), ("VERIFIED", "uk"), ("AUTO_TRANSLATED", "pl"),
    ("STALE", "pl"), ("wrong_version", "pl"), ("wrong_tenant", "pl"),
])
async def test_master_localized_read_uses_exact_cache_and_keeps_source(master_http, state, language):
    c = master_http
    c.actor.language_code = language
    canonical = row(c, name="Wall priming", source_language="en", version=2)
    param = dict(parameter(100, 11, "AREA", 1), label="Priming area")
    c.master_repository.list_latest.return_value = [canonical]
    c.master_repository.get_version.return_value = canonical
    c.master_repository.list_parameters.return_value = [param]

    async def cached(*, tenant_id, key):
        assert tenant_id == c.actor.tenant_id
        assert (key.source_language, key.target_language, key.source_version) == ("en", language, 2)
        if key.field_name == "name":
            assert key.entity_type == "construction.master_work_type_version"
            assert key.entity_id == VERSION
            original = "Wall priming"
            translated = "Ґрунтування стін" if language == "uk" else "Gruntowanie ścian"
        else:
            assert key.field_name == "label"
            assert key.entity_type == "construction.master_work_type_parameter"
            assert key.entity_id == param["id"]
            original = "Priming area"
            translated = "Площа ґрунтування" if language == "uk" else "Powierzchnia gruntowania"
        assert key.source_text_hash == sha256(original.encode()).hexdigest()
        return {
            **vars(key), "tenant_id": c.foreign if state == "wrong_tenant" else tenant_id,
            "source_version": 1 if state == "wrong_version" else 2,
            "translated_text": translated,
            "translation_status": "VERIFIED" if state.startswith("wrong_") else state,
            "translated_at": canonical["published_at"], "reviewed_by": None,
        }

    cache = AsyncMock(side_effect=cached)
    c.catalog.translation_repository = NS(session=c.session, get_exact=cache)
    original = await call(c, path=DETAIL)
    assert original.status_code == 200, original.text
    assert original.json()["meta"] == {}
    cache.assert_not_awaited()
    args = {"include_translations": "true"}
    listing = await call(c, params=args)
    detail = await call(c, path=DETAIL, params=args)
    if state.startswith("wrong_"):
        assert listing.status_code == detail.status_code == 500
        return
    assert listing.status_code == detail.status_code == 200, (listing.text, detail.text)
    assert listing.json()["data"][0]["name"] == "Wall priming"
    assert detail.json()["data"]["parameters"][0]["label"] == "Priming area"
    assert cache.await_count == 3
    if state == "STALE":
        assert "localized_names" not in listing.json()["meta"]
        assert detail.json()["meta"] == {}
    elif language == "uk":
        assert listing.json()["meta"]["ukrainian_names"] == {str(VERSION): "Ґрунтування стін"}
        assert detail.json()["meta"] == {"ukrainian": {
            "name": "Ґрунтування стін", "parameters": {"AREA": "Площа ґрунтування"},
        }}
    else:
        assert listing.json()["meta"]["localized_names"] == {str(VERSION): "Gruntowanie ścian"}
        assert detail.json()["meta"]["localized"] == {
            "language": "pl", "name": "Gruntowanie ścian",
            "parameters": {"AREA": "Powierzchnia gruntowania"},
        }
    assert c.session.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["absent", "stale", "winner", "unavailable", "revoked", "ukrainian"])
async def test_master_automatic_translation_uses_authorized_cache(master_http, state):
    c = master_http
    c.actor.language_code = "uk" if state == "ukrainian" else "pl"
    facts = (
        {"code": "WALL_PRIMING", "name": "Грунтование стен", "source_language": "ru"}
        if state == "ukrainian" else {"name": "Wall priming", "source_language": "en"}
    )
    c.master_repository.get_version.return_value = row(c, **facts)
    c.master_repository.list_latest.return_value = [row(c, **facts)]
    c.master_repository.list_parameters.return_value = [
        dict(parameter(100, 11, "AREA", 1), label="Priming area"),
    ]
    stored = {}

    def cache_row(tenant_id, key, text, status, row_version):
        return {
            **vars(key), "tenant_id": tenant_id, "translated_text": text,
            "translation_status": status, "translated_at": c.now,
            "reviewed_by": None, "row_version": row_version,
        }

    async def get(*, tenant_id, key, for_update=False):
        assert tenant_id == c.actor.tenant_id
        if for_update:
            c.serialization.lock_member.assert_awaited()
        if state == "stale" and key not in stored:
            stored[key] = cache_row(tenant_id, key, "Old translation", "STALE", 4)
        if state == "winner" and for_update and key not in stored:
            stored[key] = cache_row(tenant_id, key, "Verified winner", "VERIFIED", 1)
        return stored.get(key)

    async def save(*, tenant_id, record, as_of, expected_row_version=None):
        assert as_of == c.now and record.translation_status.value == "AUTO_TRANSLATED"
        assert expected_row_version == (4 if state == "stale" else None)
        stored[record.key] = cache_row(
            tenant_id, record.key, record.translated_text, "AUTO_TRANSLATED", (expected_row_version or 0) + 1,
        )
        return stored[record.key]

    async def translate(*, text, source_language, target_language):
        assert target_language == c.actor.language_code
        c.serialization.lock_member.assert_not_awaited()
        if state == "unavailable":
            raise RuntimeError("provider unavailable")
        if state == "revoked":
            c.membership = False
        return {"Wall priming": "Gruntowanie ścian", "Priming area": "Powierzchnia gruntowania"}[text]

    provider = NS(translate=AsyncMock(side_effect=translate))
    c.catalog.translator_factory = lambda: ConstructionContentTranslator(
        provider=provider, now_provider=lambda: c.now,
    )
    repo = NS(
        session=c.session, get_exact=AsyncMock(side_effect=get),
        insert_automatic=AsyncMock(side_effect=save), replace_stale_automatic=AsyncMock(side_effect=save),
    )
    c.catalog.translation_repository = repo

    if state == "ukrainian":
        result = await call(c, params={"include_translations": "true"})
        assert result.status_code == 200, result.text
        assert result.json()["meta"]["ukrainian_names"] == {str(VERSION): "Ґрунтування стін"}
        provider.translate.assert_not_awaited()
        assert c.session.commits == 0
        return

    response = await call(c, path=DETAIL, params={"include_translations": "true"})
    assert provider.translate.await_count == 2
    if state in ("revoked", "unavailable"):
        assert response.status_code == (403 if state == "revoked" else 200), response.text
        if state == "unavailable":
            assert response.json()["meta"] == {}
        repo.insert_automatic.assert_not_awaited()
        repo.replace_stale_automatic.assert_not_awaited()
        assert c.session.commits == 0
        return

    assert response.status_code == 200, response.text
    assert response.json()["data"]["version"]["name"] == "Wall priming"
    name = "Verified winner" if state == "winner" else "Gruntowanie ścian"
    assert response.json()["meta"]["localized"]["name"] == name
    assert repo.insert_automatic.await_count == (2 if state == "absent" else 0)
    assert repo.replace_stale_automatic.await_count == (2 if state == "stale" else 0)
    assert c.session.commits == (0 if state == "winner" else 1)

    repeat = await call(c, path=DETAIL, params={"include_translations": "true"})
    assert repeat.status_code == 200 and repeat.json()["meta"] == response.json()["meta"]
    assert provider.translate.await_count == 2
    assert c.session.commits == (0 if state == "winner" else 1)


@pytest.mark.asyncio
async def test_query_and_cursor_cannot_replace_the_actor_or_exact_version(master_http):
    c = master_http
    foreign = NS(tenant_id=c.foreign, user_id=c.user)
    cursor = routes.encode_cursor(MasterWorkTypeCursor(c.foreign, c.user, WORK), actor=foreign)
    cases = [
        ("", {"cursor": cursor}), ("", [("limit", "1"), ("limit", "2")]),
        ("", {"tenant_id": str(uuid4())}), (DETAIL, {"version_id": str(uuid4())}),
    ]
    for path, params in cases:
        response = await call(c, path=path, params=params)
        assert response.status_code == 422, response.text
    c.master_repository.list_latest.assert_not_awaited()
    c.master_repository.get_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_version_and_read_error_are_sanitized(master_http):
    c = master_http
    c.master_repository.get_version.return_value = None
    missing = await call(c, path=DETAIL)
    assert missing.status_code == 404, missing.text
    assert missing.json()["error"]["code"] == "not_found"
    c.master_repository.list_parameters.assert_not_awaited()
    c.master_repository.list_latest.side_effect = RuntimeError("private repository detail")
    unavailable = await call(c)
    assert unavailable.status_code == 500, unavailable.text
    assert "private repository detail" not in unavailable.text


def test_openapi_has_one_settings_write_and_exact_nullable_versions():
    schema = create_app().openapi()
    paths = schema["paths"]
    assert set(paths[PATH]) == {"get"}
    assert set(paths[PATH + "/{work_type_id}/versions/{version_id}"]) == {"get"}
    assert set(paths[PATH + "/{work_type_id}/settings"]) == {"patch"}
    operation = paths[PATH + "/{work_type_id}/settings"]["patch"]
    assert {"409", "429"} <= set(operation["responses"])
    assert {(p["in"], p["name"]) for p in operation["parameters"]} == {("path", "work_type_id")}
    models = schema["components"]["schemas"]
    assert "expected_row_version" in models["MasterWorkTypeSettingsPatch"]["required"]
    for title, name in (
        ("MasterWorkTypeSettingsPatch", "expected_row_version"),
        ("MasterWorkTypePreference", "row_version"),
    ):
        field = models[title]["properties"][name]
        variants = {variant["type"]: variant for variant in field["anyOf"]}
        assert set(variants) == {"integer", "null"}
        assert type(variants["integer"]["maximum"]) is int
        assert variants["integer"]["maximum"] == 2**63 - 1
        assert variants["integer"]["format"] == "int64"


async def patch_settings(c, payload, *, params=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.patch(
            PATH + SETTINGS, json=payload, params=params,
            headers={"X-Request-ID": "master-work-types-http"},
        )


@pytest.mark.asyncio
async def test_settings_patch_exposes_exact_tenant_override_in_existing_list(master_http, settings):
    c = master_http
    assert c is settings
    before = await call(c, params={"limit": 1})
    assert before.status_code == 200, before.text
    assert before.json()["data"][0]["settings"] == {
        "enabled": True, "display_order": None, "preferred": None,
        "label_override": None, "row_version": None,
    }
    first = await patch_settings(c, {
        "expected_row_version": None, "enabled": False, "preferred": True,
        "display_order": 12, "label_override": "Company name",
    })
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, no-store"
    assert first.json()["data"] == {
        "work_type_id": str(WORK), "changed": True,
        "settings": {"enabled": False, "display_order": 12, "preferred": True,
                     "label_override": "Company name", "row_version": 1},
    }

    no_change = await patch_settings(c, {"expected_row_version": 1, "enabled": False})
    assert no_change.status_code == 200, no_change.text
    assert no_change.json()["data"]["changed"] is False
    assert no_change.json()["data"]["settings"]["row_version"] == 1
    stale = await patch_settings(c, {"expected_row_version": None, "enabled": False})
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "ROW_VERSION_CONFLICT"

    second = await patch_settings(c, {"expected_row_version": 1, "label_override": None})
    assert second.status_code == 200, second.text
    assert second.json()["data"]["settings"] == {
        "enabled": False, "display_order": 12, "preferred": True,
        "label_override": None, "row_version": 2,
    }
    listing = await call(c)
    assert listing.status_code == 200, listing.text
    item = listing.json()["data"][0]
    assert item["name"] == "Wall coating"
    assert item["settings"] == second.json()["data"]["settings"]
    historical = await call(c, path=DETAIL)
    assert historical.status_code == 200, historical.text
    assert set(historical.json()["data"]) == {"version", "parameters"}
    assert c.events.create_event.await_count == 2
    assert c.events.create_event.await_args.kwargs["trace_id"] == "master-work-types-http"
    assert c.rates.ensure_authenticated_user_allowed.await_count == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,params", [
    ({"enabled": False}, None),
    ({"expected_row_version": True, "enabled": False}, None),
    ({"expected_row_version": 2**63, "enabled": False}, None),
    ({"expected_row_version": None, "enabled": None}, None),
    ({"expected_row_version": None, "enabled": False, "tenant_id": str(WORK)}, None),
    ({"expected_row_version": None, "enabled": False}, {"tenant_id": str(WORK)}),
])
async def test_settings_patch_rejects_invalid_version_types_and_tenant_selectors(master_http, payload, params):
    c = master_http
    invalid = await patch_settings(c, payload, params=params)
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["error"]["code"] == "validation_error"
    c.master_repository.get_latest_version.assert_not_awaited()
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_settings_patch_missing_catalog_and_write_failures_are_sanitized(master_http, settings):
    c = master_http
    current = c.master_repository.get_latest_version.return_value
    c.master_repository.get_latest_version.return_value = None
    missing = await patch_settings(c, {"expected_row_version": None, "enabled": False})
    assert missing.status_code == 404, missing.text
    assert missing.json()["error"]["code"] == "not_found"
    c.master_repository.get_latest_version.return_value = current

    c.fail_audit = True
    failure = await patch_settings(c, {"expected_row_version": None, "enabled": False})
    assert failure.status_code == 500, failure.text
    assert failure.json()["error"]["message"] == "Work-type settings update failed."
    assert not any(records(c))
