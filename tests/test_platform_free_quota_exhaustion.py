"""Local quota exhaustion behavior; no production document/native claims."""
# CON_B006_FREE_QUOTA_EXHAUSTION_V1
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import update

from api.app import create_app
from api.auth import get_current_actor
from database.repositories.platform_module_usage import ModuleUsageQuotaExceeded
from services.platform_module_usage import (
    UsageAuthorizationDenied, UsageModuleDisabled, UsageQuotaExhausted,
)
from test_platform_module_entitlements import entitlement_case, seed
from test_platform_module_usage_repository import usage_case, acquire, append, rows
from test_platform_module_usage_service import (
    admission_case, admit, perform, action_count, audit_count, set_non_free,
)
from test_platform_module_entitlement_http import entitlement_http, get
from test_platform_initial_free_usage_http import pool, add_usage


TRIGGERS = (
    "ESTIMATE_SUBMIT", "OFFER_CREATE", "OFFER_PUBLISH", "CLIENT_EXPORT",
)


async def fill_pool(c, count):
    _, locked = await acquire(c)
    for _ in range(count):
        await append(c, locked, unit_id=uuid4())
    c.sync.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", TRIGGERS)
@pytest.mark.parametrize("unit_type", ["ROOT_ESTIMATE", "CHANGE_ORDER"])
async def test_full_pool_blocks_new_units_before_domain_writes(
    admission_case, trigger, unit_type,
):
    c = admission_case
    c.sync.execute(update(c.documents).values(unit_type=unit_type))
    c.sync.commit()
    await fill_pool(c, 10)
    before_audits = audit_count(c)
    with pytest.raises(UsageQuotaExhausted):
        async with admit(c, trigger=trigger):
            pytest.fail("A new billable domain action must not run at 10/10.")
    assert len(rows(c)) == 10
    assert action_count(c) == 0
    assert audit_count(c) == before_audits


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", TRIGGERS)
async def test_full_pool_keeps_counted_root_actions_without_another_debit(
    admission_case, trigger,
):
    c = admission_case
    async with admit(c) as first:
        await perform(c, first)
    c.sync.commit()
    await fill_pool(c, 9)
    before_audits = audit_count(c)
    async with admit(c, trigger=trigger) as existing:
        assert existing.already_counted
        assert not existing.requires_record
        await perform(c, existing, trigger=trigger)
    assert existing.usage.id == first.usage.id
    assert len(rows(c)) == 10
    assert action_count(c) == 2
    assert audit_count(c) == before_audits + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission", "module"])
async def test_exhaustion_does_not_replace_existing_access_checks(
    admission_case, failure,
):
    c = admission_case
    await fill_pool(c, 10)
    if failure == "membership":
        c.member = False
    elif failure == "permission":
        c.allowed = False
    else:
        c.sync.execute(update(c.tenant_suites).values(status="disabled"))
        c.sync.commit()
    with pytest.raises(UsageAuthorizationDenied) as caught:
        async with admit(c):
            pytest.fail("Denied domain actions must not run.")
    assert not isinstance(caught.value, UsageQuotaExhausted)
    if failure == "module":
        assert isinstance(caught.value, UsageModuleDisabled)
    assert len(rows(c)) == 10 and action_count(c) == 0


@pytest.mark.asyncio
async def test_repository_quota_error_rolls_back_domain_and_audit(admission_case):
    c = admission_case
    before_audits = audit_count(c)
    c.usage_repo.append = AsyncMock(
        side_effect=ModuleUsageQuotaExceeded("private storage detail"),
    )
    with pytest.raises(UsageQuotaExhausted):
        async with admit(c) as admission:
            await perform(c, admission)
    assert action_count(c) == 0
    assert audit_count(c) == before_audits
    assert rows(c) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "code", "message"), [
    ("free", "FREE_QUOTA_EXHAUSTED", "The initial free estimate quota is exhausted."),
    ("limited", "SUBSCRIPTION_QUOTA_EXHAUSTED", "The subscription estimate quota is exhausted."),
    ("expired", "SUBSCRIPTION_EXPIRED", "The subscription has expired."),
    ("suspended", "SUBSCRIPTION_REQUIRED", "An active subscription is required."),
    ("disabled", "MODULE_DISABLED", "Construction module is unavailable."),
    ("membership", "forbidden", "Construction access is not permitted."),
    ("permission", "forbidden", "Construction access is not permitted."),
    ("missing_pool", "internal_error", "Internal server error."),
])
async def test_real_admission_error_uses_registered_http_contract(
    admission_case, scenario, code, message,
):
    c = admission_case
    if scenario == "free":
        await fill_pool(c, 10)
    elif scenario == "disabled":
        c.sync.execute(update(c.tenant_suites).values(status="disabled"))
        c.sync.commit()
    elif scenario == "membership":
        c.member = False
    elif scenario == "permission":
        c.allowed = False
    elif scenario == "missing_pool":
        c.sync.execute(c.table.delete().where(c.table.c.id == UUID(int=1)))
        c.sync.commit()
    else:
        period = {}
        if scenario == "expired":
            period = {"status": "EXPIRED", "valid_until": c.clock_now - timedelta(seconds=1)}
        elif scenario == "suspended":
            period = {"status": "SUSPENDED"}
        set_non_free(c, quota=0, policy="REQUIRE_SUBSCRIPTION", **period)

    before_usage = len(rows(c))
    before_audits = audit_count(c)
    application = create_app()
    application.dependency_overrides[get_current_actor] = lambda: c.actor

    # Only this local test app receives a probe route.
    @application.post("/api/v1/test-free-quota", include_in_schema=False)
    async def probe(actor=Depends(get_current_actor)):
        if not c.sync.in_transaction():
            c.sync.begin()
        async with c.service.admit(
            actor=actor, resource=c.resource, trigger_code="ESTIMATE_SUBMIT",
        ) as admission:
            await perform(c, admission)
        return {"unexpected": "domain action ran"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=application, raise_app_exceptions=False,
        ),
        base_url="https://testserver",
    ) as client:
        response = await client.post(
            "/api/v1/test-free-quota",
            headers={"X-Request-ID": "free-quota-exhausted-http"},
        )
    expected_status = 500 if scenario == "missing_pool" else 403
    assert response.status_code == expected_status, response.text
    assert response.json() == {
        "error": {
            "code": code,
            "message": message,
            "request_id": "free-quota-exhausted-http",
        },
    }
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["x-request-id"] == "free-quota-exhausted-http"
    assert len(rows(c)) == before_usage and action_count(c) == 0
    assert audit_count(c) == before_audits


@pytest.mark.asyncio
@pytest.mark.parametrize("used", [9, 10])
async def test_counter_read_remains_available_at_exhaustion(entitlement_http, used):
    c = entitlement_http
    seed(c, pool(c))
    add_usage(c, UUID(int=1), used)
    response = await get(c)
    assert response.status_code == 200, response.text
    counter = response.json()["meta"]["initial_free_usage"]
    assert counter["used"] == used
    assert counter["remaining"] == 10 - used
    assert counter["exhausted"] is (used == 10)
