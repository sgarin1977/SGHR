"""Bank-transfer plan selection uses the existing Platform super-admin boundary."""
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from api.app import create_app
from api.auth import get_current_actor
from api.dependencies import get_api_request_rate_limit_service, get_api_session
from api.routes import platform_paid_module_activation as route
from services.construction.construction_api_client import ConstructionApiClient, PlatformApiClientSession
from services.platform_subscription_admin import BankTransferPlanAuthorizer, SubscriptionAdminDenied
from services.platform_subscription_admin_bot_api import read_bank_transfer_plans
from services.platform_subscription_plans import PlatformSubscriptionPlanCatalog
from test_platform_subscription_plans import case, record, seed

PATH = "/api/v1/platform/entitlements/CONSTRUCTION/bank-transfer/plans"


@pytest.mark.asyncio
async def test_telegram_reads_admin_catalog_and_rechecks_authority(case, monkeypatch):
    c = case
    seed(c, *(record(i) for i in range(1, 7)), record(7, status="inactive"),
         record(8, module_code="OTHER"))
    reader = AsyncMock(wraps=c.repo.list_active)
    c.repo.list_active = reader
    c.actor = replace(c.actor, roles=("super_admin",), active_role="super_admin")
    c.identity.require_actor.return_value = c.actor
    policy = NS(session=c.session, require_actor=AsyncMock())
    catalog = PlatformSubscriptionPlanCatalog(
        session=c.session, repository=c.repo, identity=c.identity,
        authorizer=BankTransferPlanAuthorizer(policy),
    )
    monkeypatch.setattr(route, "build_bank_transfer_plan_catalog", lambda session: catalog)

    async def local_session():
        if not c.sync.in_transaction():
            c.sync.begin()
        yield c.session

    app = create_app()
    rates = NS(ensure_admin_api_allowed=AsyncMock())
    app.dependency_overrides[get_current_actor] = lambda: c.actor
    app.dependency_overrides[get_api_session] = local_session
    app.dependency_overrides[get_api_request_rate_limit_service] = lambda: rates

    session = PlatformApiClientSession(c.actor.user_id, c.actor.tenant_id, SecretStr("test-token"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://testserver",
    ) as http:
        entry = NS(
            _identity=Mock(), context=object(),
            api=NS(construction=ConstructionApiClient(http=http)),
            sessions=NS(get=AsyncMock(return_value=session)),
        )
        identity = {
            "telegram_user_id": 123, "user_id": session.user_id, "session_tenant_id": session.tenant_id,
        }
        plans, cursor = await read_bank_transfer_plans(entry, **identity)
        assert [plan.id for plan in plans] == [UUID(int=i) for i in range(1, 6)]
        assert isinstance(plans[0].price, str) and Decimal(plans[0].price) == record(1)["price"]
        assert cursor and policy.require_actor.await_count == 2
        rates.ensure_admin_api_allowed.assert_awaited_once_with(
            tenant_id=c.actor.tenant_id, actor_user_id=c.actor.user_id,
        )

        plans, next_cursor = await read_bank_transfer_plans(entry, **identity, cursor=cursor)
        assert [plan.id for plan in plans] == [UUID(int=6)] and next_cursor is None

        policy.require_actor.side_effect = [None, SubscriptionAdminDenied()]
        denied_after_query = await http.get(PATH)
        assert denied_after_query.status_code == 403, denied_after_query.text
        assert "data" not in denied_after_query.json()
        assert reader.await_count == 3

        c.actor = replace(c.actor, roles=("admin",), active_role="admin")
        denied_route = await http.get(PATH)
        assert denied_route.status_code == 403, denied_route.text
        assert denied_route.json()["error"]["code"] == "super_admin_role_required"
        assert reader.await_count == 3
