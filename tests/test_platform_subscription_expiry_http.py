"""Local HTTP expiry projection and trusted server configuration."""
# CON_B010_EXPIRY_HTTP_CONFIG_V1
from datetime import timedelta
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from api.settings import ApiConfigurationError, ApiSubscriptionSettings
from api.routes import platform_module_entitlements as routes
from test_platform_module_entitlements import entitlement_case, NOW
from test_platform_module_usage_repository import usage_case
from test_platform_initial_free_usage import counter_case
from test_platform_entitlement_usage import usage_read_case
from test_platform_entitlement_usage_http import usage_http, get


@pytest.mark.parametrize("raw, expected", [
    ("0", 0), ("60", 60), (" 3600 ", 3600),
])
def test_explicit_server_duration(raw, expected):
    settings = ApiSubscriptionSettings.from_env({
        "PLATFORM_SUBSCRIPTION_GRACE_PERIOD_SECONDS": raw,
    })
    assert settings.grace_period_seconds == expected


def test_absent_setting_is_zero_and_explicit_mapping_is_isolated(monkeypatch):
    monkeypatch.setenv("PLATFORM_SUBSCRIPTION_GRACE_PERIOD_SECONDS", "47")
    assert ApiSubscriptionSettings().grace_period_seconds == 0
    assert ApiSubscriptionSettings.from_env({}).grace_period_seconds == 0


@pytest.mark.parametrize("raw", [
    "", " ", "-1", "+1", "0.5", "NaN", "١", None, 60, str(10**30),
])
def test_invalid_environment_duration_is_rejected_without_echo(raw):
    with pytest.raises(ApiConfigurationError) as caught:
        ApiSubscriptionSettings.from_env({
            "PLATFORM_SUBSCRIPTION_GRACE_PERIOD_SECONDS": raw,
        })
    assert str(caught.value) == (
        "Subscription grace duration configuration is invalid."
    )


@pytest.mark.parametrize("value", [True, False, -1, 0.0, None, 10**30])
def test_direct_configuration_is_also_validated(value):
    with pytest.raises(ApiConfigurationError):
        ApiSubscriptionSettings(grace_period_seconds=value)


@pytest.fixture
def expiry_http(usage_http):
    c = usage_http
    c.app.dependency_overrides[routes.get_subscription_settings] = (
        lambda: ApiSubscriptionSettings()
    )
    return c


def configure(c, *, grace=0, offset=0, **fields):
    c.app.dependency_overrides[routes.get_subscription_settings] = (
        lambda: ApiSubscriptionSettings(grace_period_seconds=grace)
    )
    c.counter_reader.now_provider = lambda: NOW + timedelta(seconds=offset)
    if fields:
        c.sync.execute(
            update(c.table).where(c.table.c.id == UUID(int=3)).values(**fields)
        )
        c.sync.commit()
        c.sync.begin()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    "REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS",
])
@pytest.mark.parametrize("grace, offset, within_grace, applies", [
    (0, -1, False, False),
    (0, 0, False, True),
    (60, 0, True, False),
    (60, 59, True, False),
    (60, 60, False, True),
])
async def test_exact_expiry_boundaries_are_read_only(
    expiry_http, policy, grace, offset, within_grace, applies,
):
    c = expiry_http
    configure(
        c, grace=grace, offset=offset,
        valid_until=NOW, post_expiry_policy=policy,
    )
    before_entitlements = c.sync.execute(select(c.table)).all()
    before_usage = c.sync.execute(select(c.usage_table)).all()
    response = await get(c)
    assert response.status_code == 200, response.text
    body = response.json()
    expiry = body["meta"]["expiry"]
    limits = body["meta"]["limits"]
    assert expiry["as_of"] == limits["as_of"]
    assert expiry["valid_until"] == body["data"]["valid_until"]
    assert expiry["grace_period_seconds"] == grace
    assert expiry["within_grace"] is within_grace
    assert expiry["post_expiry_applies"] is applies
    assert expiry["period_started"] is True
    assert expiry["period_ended"] is (offset >= 0)
    assert expiry["post_expiry_policy"] == policy
    assert expiry["post_expiry_action"] == (policy if applies else None)
    from datetime import datetime
    boundary = datetime.fromisoformat(expiry["grace_until"].replace("Z", "+00:00"))
    assert boundary == NOW + timedelta(seconds=grace)
    assert body["data"]["status"] == "ACTIVE"
    assert c.sync.execute(select(c.table)).all() == before_entitlements
    assert c.sync.execute(select(c.usage_table)).all() == before_usage
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_open_ended_right_has_no_expiry_boundary(expiry_http):
    configure(expiry_http, grace=60, valid_until=None)
    response = await get(expiry_http)
    assert response.status_code == 200, response.text
    expiry = response.json()["meta"]["expiry"]
    assert expiry["valid_until"] is None
    assert expiry["grace_until"] is None
    assert expiry["period_ended"] is False
    assert expiry["within_grace"] is False
    assert expiry["post_expiry_action"] is None


@pytest.mark.asyncio
async def test_exhausted_quota_before_expiry_does_not_activate_fallback(expiry_http):
    configure(
        expiry_http, quota_override=0,
        post_expiry_policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
    )
    response = await get(expiry_http)
    assert response.status_code == 200, response.text
    meta = response.json()["meta"]
    assert meta["limits"]["quota_exhausted"] is True
    assert meta["expiry"]["post_expiry_applies"] is False
    assert meta["expiry"]["post_expiry_action"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SUSPENDED", "CANCELLED"])
async def test_grace_projection_does_not_replace_lifecycle_status(expiry_http, status):
    configure(expiry_http, grace=60, valid_until=NOW, status=status)
    response = await get(expiry_http)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"]["status"] == status
    assert body["meta"]["expiry"]["within_grace"] is True
    assert body["meta"]["expiry"]["post_expiry_action"] is None


@pytest.mark.asyncio
async def test_client_cannot_supply_server_grace(expiry_http):
    response = await get(
        expiry_http, params={"grace_period_seconds": "86400"},
    )
    assert response.status_code == 422
    expiry_http.counter_reader.read_usage_for_actor.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_runtime_configuration_is_sanitized(expiry_http, monkeypatch):
    expiry_http.app.dependency_overrides.pop(routes.get_subscription_settings)

    def broken():
        raise ApiConfigurationError("private-configuration-detail")

    monkeypatch.setattr(
        ApiSubscriptionSettings, "from_env", staticmethod(broken),
    )
    response = await get(expiry_http)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "service_unavailable"
    assert "private-configuration-detail" not in response.text
    assert response.headers["cache-control"] == "private, no-store"
    expiry_http.counter_reader.read_usage_for_actor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("within_grace", True),
    ("post_expiry_action", "REQUIRE_SUBSCRIPTION"),
    ("as_of", "2000-01-01T00:00:00Z"),
])
async def test_inconsistent_expiry_projection_is_rejected(expiry_http, field, value):
    response = await get(expiry_http)
    assert response.status_code == 200, response.text
    body = response.json()
    body["meta"]["expiry"][field] = value
    with pytest.raises(ValidationError):
        routes.PlatformEntitlementUsageEnvelope.model_validate(body)


def test_openapi_adds_metadata_without_client_grace_selector(expiry_http):
    schema = expiry_http.app.openapi()
    path = "/api/v1/platform/entitlements/{module_code}/{entitlement_id}"
    operation = schema["paths"][path]["get"]
    assert {p["name"] for p in operation["parameters"]} == {
        "module_code", "entitlement_id",
    }
    meta = schema["components"]["schemas"]["PlatformEntitlementUsageMeta"]
    assert {"limits", "expiry"} <= set(meta["required"])
    expiry = schema["components"]["schemas"]["PlatformEntitlementExpiryData"]
    assert expiry["properties"]["grace_period_seconds"]["minimum"] == 0
    assert operation["x-idempotency-key-required"] is False
