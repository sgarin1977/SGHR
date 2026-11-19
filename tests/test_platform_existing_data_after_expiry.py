"""CON-B012 regressions for existing reads and counted-unit admission.

Uses local SQLite billing storage and the existing project HTTP fixture.
The domain adapter is test-only; no estimate file generator is claimed.
"""
# CON_B012_EXISTING_DATA_AFTER_EXPIRY_V1
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, update

from database.repositories.white_label import WhiteLabelRepository
from services.module_access import TenantModuleAccessService, TenantSuiteAccessService
from services.platform_module_usage import (
    UsageAuthorizationDenied, UsageModuleDisabled, UsagePoolUnavailable, UsageResource,
)
from services.construction.construction_permissions import (
    ConstructionAccessContext, ConstructionGrantContext,
)
from test_platform_module_entitlements import entitlement_case, NOW, record
from test_platform_module_usage_repository import usage_case, rows
from test_platform_module_usage_service import (
    admission_case, admit, perform, action_count, audit_count,
)
from test_platform_initial_free_usage import ledger_row
from test_construction_01_project_read_http import (
    project_http, get as get_project, no_write,
)


@pytest.fixture
def expired_case(admission_case):
    c = admission_case
    # Explicit expired paid entitlement for replay coverage.
    c.sync.execute(insert(c.table).values(**record(c, 3, plan_id=None, quota_override=5)))
    c.clock_now = NOW + timedelta(seconds=60)
    c.sync.execute(
        update(c.table).where(
            c.table.c.tenant_id == c.actor.tenant_id,
        ).values(
            status="EXPIRED",
            valid_until=NOW + timedelta(seconds=1),
            row_version=2,
            updated_at=c.clock_now,
        )
    )
    c.sync.commit()
    c.sync.begin()
    return c


def seed_counted(c, *, entitlement_id=UUID(int=1), quantity=1):
    values = []
    for index in range(quantity):
        values.append({
            **ledger_row(c, entitlement_id=entitlement_id),
            "unit_id": c.unit if index == 0 else uuid4(),
        })
    c.sync.execute(insert(c.usage_table), values)
    c.sync.commit()
    c.sync.begin()


@pytest.mark.asyncio
@pytest.mark.parametrize("entitlement_id", [UUID(int=1), UUID(int=3)])
async def test_counted_root_can_be_exported_after_original_right_expires(
    expired_case, entitlement_id,
):
    c = expired_case
    seed_counted(c, entitlement_id=entitlement_id)
    before = list(rows(c))
    previous_audits = audit_count(c)

    async with admit(c, trigger="CLIENT_EXPORT") as admission:
        assert admission.already_counted
        assert not admission.requires_record
        assert admission.usage.entitlement_id == entitlement_id
        await perform(c, admission, trigger="CLIENT_EXPORT")

    assert list(rows(c)) == before
    assert action_count(c) == 1
    assert audit_count(c) == previous_audits + 1


@pytest.mark.asyncio
async def test_another_version_of_counted_root_does_not_require_new_quota(expired_case):
    c = expired_case
    seed_counted(c)
    another = UsageResource("ESTIMATE_VERSION", uuid4())
    c.sync.execute(insert(c.documents).values(
        id=another.id,
        tenant_id=c.actor.tenant_id,
        unit_type="ROOT_ESTIMATE",
        unit_id=c.unit,
        actions=0,
    ))
    c.sync.commit()
    c.sync.begin()
    before = list(rows(c))

    async with admit(c, resource=another, trigger="CLIENT_EXPORT") as admission:
        assert admission.already_counted and not admission.requires_record
        await perform(c, admission, resource=another, trigger="CLIENT_EXPORT")

    assert list(rows(c)) == before
    assert action_count(c) == 1


@pytest.mark.asyncio
async def test_exhausted_expired_pool_does_not_block_an_already_counted_root(expired_case):
    c = expired_case
    seed_counted(c, quantity=10)
    before = list(rows(c))

    async with admit(c, trigger="CLIENT_EXPORT") as admission:
        assert admission.already_counted and not admission.requires_record

    assert list(rows(c)) == before
    assert len(rows(c)) == 10
    assert action_count(c) == 0


@pytest.mark.asyncio
async def test_first_export_of_an_unaccounted_root_is_blocked_before_domain_write(
    expired_case,
):
    c = expired_case
    seed_counted(c)
    another = UsageResource("ESTIMATE_VERSION", uuid4())
    c.sync.execute(insert(c.documents).values(
        id=another.id,
        tenant_id=c.actor.tenant_id,
        unit_type="ROOT_ESTIMATE",
        unit_id=uuid4(),
        actions=0,
    ))
    c.sync.commit()
    c.sync.begin()
    before = list(rows(c))
    previous_audits = audit_count(c)

    with pytest.raises(UsagePoolUnavailable):
        async with admit(c, resource=another, trigger="CLIENT_EXPORT"):
            pytest.fail("An unaccounted root must not reach the domain action.")

    assert list(rows(c)) == before
    assert action_count(c) == 0
    assert audit_count(c) == previous_audits


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission", "scope", "module"])
async def test_counted_export_still_requires_current_authority(expired_case, failure):
    c = expired_case
    seed_counted(c)
    before = list(rows(c))
    previous_audits = audit_count(c)

    if failure == "membership":
        c.member = False
    elif failure == "permission":
        c.allowed = False
    elif failure == "scope":
        c.sync.execute(update(c.documents).values(tenant_id=c.foreign_tenant))
        c.sync.commit()
        c.sync.begin()
    else:
        c.sync.execute(update(c.tenant_modules).values(is_enabled=False))
        c.sync.commit()
        c.sync.begin()

    expected = UsageModuleDisabled if failure == "module" else UsageAuthorizationDenied
    with pytest.raises(expected):
        async with admit(c, trigger="CLIENT_EXPORT"):
            pytest.fail("Unavailable authority must block the domain action.")

    assert list(rows(c)) == before
    assert action_count(c) == 0
    assert audit_count(c) == previous_audits


@pytest.mark.asyncio
async def test_late_permission_loss_rolls_back_repeat_action_without_touching_usage(
    expired_case,
):
    c = expired_case
    seed_counted(c)
    before = list(rows(c))
    previous_audits = audit_count(c)

    with pytest.raises(UsageAuthorizationDenied):
        async with admit(c, trigger="CLIENT_EXPORT") as admission:
            await perform(c, admission, trigger="CLIENT_EXPORT")
            c.allowed = False

    assert list(rows(c)) == before
    assert action_count(c) == 0
    assert audit_count(c) == previous_audits


@pytest.fixture
def expired_project_http(expired_case, project_http):
    c, p = expired_case, project_http

    class ClockedRegistry(WhiteLabelRepository):
        async def is_suite_enabled(self, *, tenant_id, suite_code, now=None):
            return await super().is_suite_enabled(
                tenant_id=tenant_id, suite_code=suite_code, now=c.clock_now,
            )

        async def is_module_enabled(self, *, tenant_id, module_code, now=None):
            return await super().is_module_enabled(
                tenant_id=tenant_id, module_code=module_code, now=c.clock_now,
            )

    registry = ClockedRegistry(c.session)
    p.actor = c.actor
    p.tenant = c.actor.tenant_id
    p.user = c.actor.user_id
    p.project.tenant_id = p.tenant
    p.project.created_by = p.user
    p.context = ConstructionAccessContext(
        p.user, p.tenant, ("OWNER",), ("construction.projects.read",),
        (ConstructionGrantContext("OWNER", "tenant", p.tenant),),
    )
    p.suite = TenantSuiteAccessService(repository=registry)
    p.module = TenantModuleAccessService(repository=registry)
    c.project_http = p
    return c


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
async def test_existing_project_http_remains_readable_with_expired_rights(
    expired_project_http, policy,
):
    c = expired_project_http
    c.sync.execute(
        update(c.table).where(
            c.table.c.tenant_id == c.actor.tenant_id,
        ).values(post_expiry_policy=policy)
    )
    c.sync.commit()
    c.sync.begin()
    seed_counted(c, quantity=10)
    before = list(rows(c))
    previous_audits = audit_count(c)

    response = await get_project(c.project_http)

    assert response.status_code == 200, response.text
    assert response.json()["data"]["id"] == str(c.project_http.project_id)
    assert response.json()["data"]["tenant_id"] == str(c.actor.tenant_id)
    c.project_http.repo.get_active_project.assert_awaited_once_with(
        tenant_id=c.actor.tenant_id, project_id=c.project_http.project_id,
    )
    assert list(rows(c)) == before
    assert audit_count(c) == previous_audits
    no_write(c.project_http)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "permission", "foreign_context", "blocked_user", "suite", "module",
])
async def test_existing_project_read_keeps_nonbilling_access_gates(
    expired_project_http, failure,
):
    c = expired_project_http
    p = c.project_http

    if failure == "permission":
        p.context = ConstructionAccessContext(
            p.user, p.tenant, ("OWNER",), (),
            (ConstructionGrantContext("OWNER", "tenant", p.tenant),),
        )
    elif failure == "foreign_context":
        p.context = ConstructionAccessContext(
            p.user, c.foreign_tenant, ("OWNER",), ("construction.projects.read",),
            (ConstructionGrantContext("OWNER", "tenant", c.foreign_tenant),),
        )
    elif failure == "blocked_user":
        p.actor = replace(c.actor, status="blocked")
    elif failure == "suite":
        c.sync.execute(update(c.tenant_suites).values(status="disabled"))
        c.sync.commit()
        c.sync.begin()
    else:
        c.sync.execute(update(c.tenant_modules).values(is_enabled=False))
        c.sync.commit()
        c.sync.begin()

    response = await get_project(p)

    assert response.status_code == 403, response.text
    p.repo.get_active_project.assert_not_awaited()
    assert rows(c) == []
    no_write(p)
