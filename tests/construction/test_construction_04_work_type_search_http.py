"""Registered HTTP boundary for CON-039E using the local catalog search service."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import Boolean, Column, DateTime, MetaData, String, Table, Uuid, insert, update

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import (
    get_api_request_rate_limit_service, get_tenant_module_access_service, get_tenant_suite_access_service,
)
from api.errors import ApiHttpError
from api.routes import construction_work_type_search as routes
from api.routes.construction import get_construction_access_context, get_construction_scoped_session
from services.api_rate_limits import ApiRequestRateLimitExceededError
from services.module_access import ModuleDisabledError, SuiteDisabledError
from test_construction_02_tax_profiles import case
from test_construction_04_work_type_search import work_search


@pytest.fixture
def search_http(work_search):
    c = work_search
    c.app = create_app()
    c.suite = NS(require_enabled=AsyncMock())
    c.core = NS(require_enabled=AsyncMock())
    c.rates = NS(ensure_authenticated_user_allowed=AsyncMock())
    c.search_repository.search = AsyncMock(wraps=c.search_repository.search)

    async def session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    async def context(scoped=Depends(get_construction_scoped_session)):
        assert scoped is c.session
        return await c.search_service.resolver.resolve(actor=c.actor)

    c.app.dependency_overrides.update({
        get_current_actor: lambda: c.actor,
        get_construction_scoped_session: session,
        get_construction_access_context: context,
        routes.get_work_type_search_service: lambda: c.search_service,
        get_api_request_rate_limit_service: lambda: c.rates,
        get_tenant_suite_access_service: lambda: c.suite,
        get_tenant_module_access_service: lambda: c.core,
    })
    return c


async def call(c, params, project_id=None, *, action="search"):
    path = f"/api/v1/construction/projects/{project_id or c.project.id}/work-types/{action}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as client:
        return await client.get(path, params=params, headers={"X-Request-ID": "work-type-search-http"})


@pytest.mark.asyncio
async def test_http_returns_exact_versions_and_empty_result_without_writes(search_http):
    c = search_http
    first = await call(c, {"q": " wall ", "limit": 1})
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, no-store"
    payload = first.json()
    assert payload["request_id"] == "work-type-search-http"
    (item,) = payload["data"]
    assert (item["work_type_source"], item["version_id"]) == ("MASTER", str(UUID(int=11)))
    assert "tenant_id" not in item
    cursor = payload["meta"]["pagination"]["next_cursor"]
    assert isinstance(cursor, str) and len(cursor) == routes.CURSOR_SIZE

    second = await call(c, {"q": "wall", "limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    (item,) = second.json()["data"]
    assert (item["work_type_source"], item["version_id"]) == ("ORGANIZATION", str(UUID(int=61)))
    assert second.json()["meta"] == {"pagination": {"next_cursor": None}}

    empty = await call(c, {"q": "A free-text work proposal"})
    assert empty.status_code == 200, empty.text
    assert empty.json()["data"] == []
    assert empty.json()["meta"] == {"pagination": {"next_cursor": None}}
    assert c.rates.ensure_authenticated_user_allowed.await_count == 3
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_applies_current_organization_order_before_pagination(search_http):
    c = search_http
    settings = c.search_repository.settings
    c.sync.execute(update(settings).where(
        settings.c.tenant_id == c.tenant, settings.c.master_work_type_id == UUID(int=1),
    ).values(display_order=2**31 - 1, preferred=False))
    common = {
        "enabled": True, "row_version": 1, "created_by": c.user,
        "created_at": c.now, "updated_at": c.now,
    }
    c.sync.execute(insert(settings), [
        dict(common, id=uuid4(), tenant_id=c.tenant, master_work_type_id=UUID(int=3),
             display_order=-2**31, preferred=False, label_override="Wall lining"),
        dict(common, id=uuid4(), tenant_id=c.tenant, master_work_type_id=UUID(int=5),
             display_order=50, preferred=True, label_override="Wall finish"),
        dict(common, id=uuid4(), tenant_id=c.foreign, master_work_type_id=UUID(int=3),
             display_order=-2**31, preferred=True, label_override="Foreign wall lining"),
    ])

    cursor = None
    for expected in (51, 32, 11, 61):
        params = {"q": "wall", "limit": 1}
        if cursor is not None:
            params["cursor"] = cursor
        response = await call(c, params)
        assert response.status_code == 200, response.text
        (item,) = response.json()["data"]
        assert item["version_id"] == str(UUID(int=expected))
        assert "display_order" not in item and "preferred_rank" not in item
        cursor = response.json()["meta"]["pagination"]["next_cursor"]
        if expected != 61:
            assert cursor is not None
    assert cursor is None
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_http_rejects_foreign_cursor_context_and_undeclared_selectors(search_http):
    c = search_http
    first = await call(c, {"q": "wall", "limit": 1})
    assert first.status_code == 200, first.text
    token = first.json()["meta"]["pagination"]["next_cursor"]
    c.search_repository.search.reset_mock()
    for params, project in (
        ({"q": "primer", "cursor": token}, None),
        ({"q": "wall", "cursor": token}, uuid4()),
        ({"q": "wall", "cursor": "!" * routes.CURSOR_SIZE}, None),
        ([("q", "wall"), ("q", "repair")], None),
        ({"q": "wall", "tenant_id": str(c.foreign)}, None),
        ({"q": "  "}, None),
    ):
        denied = await call(c, params, project)
        assert denied.status_code == 422, denied.text
    c.actor.language_code = "pl"
    changed_language = await call(c, {"q": "wall", "cursor": token})
    assert changed_language.status_code == 422, changed_language.text
    c.search_repository.search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("gate", "status"), [
    ("auth", 401), ("suite", 403), ("core", 403), ("rate", 429),
    ("permission", 403), ("scope", 403), ("membership", 403),
])
async def test_http_keeps_platform_gates_and_project_scope(search_http, gate, status):
    c = search_http
    project = c.project.id
    if gate == "auth":
        async def unauthorized():
            raise ApiHttpError(status_code=401, code="authentication_required", message="Authentication required.")

        c.app.dependency_overrides[get_current_actor] = unauthorized
    elif gate == "suite":
        c.suite.require_enabled.side_effect = SuiteDisabledError()
    elif gate == "core":
        c.core.require_enabled.side_effect = ModuleDisabledError()
    elif gate == "rate":
        c.rates.ensure_authenticated_user_allowed.side_effect = ApiRequestRateLimitExceededError()
    elif gate == "permission":
        c.grant.role = "OBSERVER"
    elif gate == "scope":
        project = uuid4()
    else:
        c.membership = False
    response = await call(c, {"q": "wall"}, project)
    assert response.status_code == status, response.text
    c.search_repository.search.assert_not_awaited()


@pytest.fixture
def suggestions_http(search_http):
    c = search_http
    repo = c.search_repository
    meta = MetaData()
    repo.context_areas = Table(
        "suggestion_areas", meta, Column("id", Uuid), Column("project_id", Uuid),
        Column("tenant_id", Uuid), Column("area_type", String), Column("deleted_at", DateTime),
    )
    repo.context_elements = Table(
        "suggestion_elements", meta, Column("id", Uuid), Column("project_area_id", Uuid),
        Column("tenant_id", Uuid), Column("element_type", String), Column("deleted_at", DateTime),
    )
    repo.context_versions = Table(
        "suggestion_versions", meta, Column("id", Uuid), Column("tenant_id", Uuid),
        Column("status", String), Column("published_at", DateTime(timezone=True)),
    )
    repo.context_sections = Table(
        "suggestion_sections", meta, Column("id", Uuid), Column("template_version_id", Uuid),
        Column("tenant_id", Uuid), Column("work_phase_code", String), Column("active", Boolean),
    )
    meta.create_all(c.sync.connection())
    area, another, element, other_element, version, section = (uuid4() for _ in range(6))
    c.sync.execute(insert(repo.context_areas), [
        dict(id=area, tenant_id=c.tenant, project_id=c.project.id, area_type="ROOM", deleted_at=None),
        dict(id=another, tenant_id=c.tenant, project_id=uuid4(), area_type="ROOM", deleted_at=None),
    ])
    c.sync.execute(insert(repo.context_elements), [
        dict(id=element, tenant_id=c.tenant, project_area_id=area, element_type="WALL", deleted_at=None),
        dict(id=other_element, tenant_id=c.tenant, project_area_id=another, element_type="WALL", deleted_at=None),
    ])
    c.sync.execute(insert(repo.context_versions).values(
        id=version, tenant_id=c.tenant, status="PUBLISHED", published_at=c.now,
    ))
    c.sync.execute(insert(repo.context_sections).values(
        id=section, tenant_id=c.tenant, template_version_id=version, work_phase_code="PAINT_FINISH", active=True,
    ))
    c.suggestion_params = dict(
        area_id=str(area), element_id=str(element), template_version_id=str(version), section_id=str(section),
    )
    c.another_area, c.other_element = another, other_element
    return c


@pytest.mark.asyncio
async def test_suggestion_http_uses_stored_area_element_and_published_section(suggestions_http):
    c = suggestions_http
    response = await call(c, c.suggestion_params, action="suggestions")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert [item["version_id"] for item in response.json()["data"]] == [
        str(UUID(int=11)), str(UUID(int=32)), str(UUID(int=51)), str(UUID(int=61)),
    ]
    assert "tenant_id" not in response.json()["data"][0]

    for change in (
        {"area_id": str(c.another_area)}, {"element_id": str(c.other_element)},
        {"section_id": str(uuid4())}, {"template_version_id": str(uuid4())},
    ):
        missing = await call(c, c.suggestion_params | change, action="suggestions")
        assert missing.status_code == 404, missing.text
    invalid = await call(c, c.suggestion_params | {"phase_code": "DEMOLITION"}, action="suggestions")
    assert invalid.status_code == 422, invalid.text
    denied = await call(c, c.suggestion_params, uuid4(), action="suggestions")
    assert denied.status_code == 403, denied.text

    c.sync.execute(update(c.search_repository.context_sections).values(active=False))
    hidden = await call(c, c.suggestion_params, action="suggestions")
    assert hidden.status_code == 404, hidden.text
    c.sync.execute(update(c.search_repository.context_sections).values(active=True))
    c.sync.execute(update(c.search_repository.context_versions).values(status="DRAFT", published_at=None))
    draft = await call(c, c.suggestion_params, action="suggestions")
    assert draft.status_code == 404, draft.text
    c.events.create_event.assert_not_awaited()
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_suggestion_http_rechecks_access_after_catalog_read(suggestions_http):
    c = suggestions_http
    original = c.search_repository.list_context_candidates

    async def revoke(**options):
        result = await original(**options)
        c.membership = False
        return result

    c.search_repository.list_context_candidates = revoke
    denied = await call(c, c.suggestion_params, action="suggestions")
    assert denied.status_code == 403, denied.text

# CON_039_T57_PROJECT_SUGGESTIONS_HTTP_V1
