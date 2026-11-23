"""Read the organization subscription through the existing Platform HTTP API."""
import re
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from services.construction.construction_api_client import (
    ConstructionApiClientError, PlatformApiClientSession,
)


class FreeUsage(BaseModel):
    entitlement_id: UUID
    used: StrictInt = Field(ge=0, le=10)
    limit: Literal[10]
    remaining: StrictInt = Field(ge=0, le=10)
    exhausted: StrictBool

    @model_validator(mode="after")
    def consistent(self):
        if self.used + self.remaining != self.limit or self.exhausted != (self.remaining == 0):
            raise ValueError("Invalid free usage.")
        return self


class EffectiveUsage(BaseModel):
    as_of: AwareDatetime
    state: Literal["FREE", "ACTIVE", "GRACE_PERIOD", "BLOCKED"]
    reason: str
    entitlement_id: UUID | None
    plan_id: UUID | None
    valid_until: AwareDatetime | None
    quota_mode: Literal["LIMITED", "UNLIMITED"] | None
    used: StrictInt | None = Field(ge=0)
    limit: StrictInt | None = Field(ge=0)
    remaining: StrictInt | None = Field(ge=0)

    @model_validator(mode="after")
    def consistent(self):
        if self.state == "BLOCKED":
            if any(value is not None for value in (
                self.entitlement_id, self.plan_id, self.valid_until,
                self.quota_mode, self.used, self.limit, self.remaining,
            )):
                raise ValueError("Invalid blocked access.")
        elif self.entitlement_id is None or self.used is None:
            raise ValueError("Missing effective access.")
        elif self.quota_mode == "LIMITED":
            if (
                self.limit is None or self.remaining is None or self.remaining < 1
                or self.used + self.remaining != self.limit
            ):
                raise ValueError("Invalid limited access.")
        elif self.quota_mode != "UNLIMITED" or self.limit is not None or self.remaining is not None:
            raise ValueError("Invalid unlimited access.")
        return self


class ModuleContext(BaseModel):
    tenant_id: UUID
    module_code: Literal["CONSTRUCTION"]
    module_enabled: StrictBool
    observed_at: AwareDatetime


class AccessOverview(BaseModel):
    module: ModuleContext
    initial_free_usage: FreeUsage | None
    effective_usage: EffectiveUsage

    @model_validator(mode="after")
    def consistent(self):
        usage, free = self.effective_usage, self.initial_free_usage
        disabled = usage.state == "BLOCKED" and usage.reason == "MODULE_DISABLED"
        if usage.as_of != self.module.observed_at or disabled == self.module.module_enabled:
            raise ValueError("Module access context differs.")
        if usage.state == "FREE" and (
            free is None or free.exhausted or usage.plan_id is not None
            or (usage.entitlement_id, usage.used, usage.limit, usage.remaining)
            != (free.entitlement_id, free.used, free.limit, free.remaining)
        ):
            raise ValueError("Effective free access differs.")
        if usage.state == "BLOCKED" and usage.reason == "FREE_QUOTA_EXHAUSTED" and (
            free is None or not free.exhausted
        ):
            raise ValueError("Missing exhausted free pool.")
        return self


def invalid_response():
    return ConstructionApiClientError(status_code=502, code="invalid_api_response")


async def subscription_context(entry, *, telegram_user_id, tenant_id):
    identity = entry._identity(telegram_user_id)
    session = await entry.sessions.get(api=entry.api, context=entry.context, tenant_id=tenant_id)
    if not isinstance(session, PlatformApiClientSession) or session.tenant_id != tenant_id:
        raise invalid_response()
    api = entry.api.construction
    me = await api.me(session=session)
    language = me.data.get("language_code") or identity.language_code or "ru"
    return api, session, language


async def read_access(entry, *, telegram_user_id, tenant_id):
    api, session, language = await subscription_context(
        entry, telegram_user_id=telegram_user_id, tenant_id=tenant_id,
    )
    result = await api._request(
        "GET", "platform/entitlements/CONSTRUCTION", session=session, params={"limit": 1},
    )
    try:
        overview = AccessOverview.model_validate(result.meta)
        if not isinstance(result.data, list) or overview.module.tenant_id != session.tenant_id:
            raise ValueError("Organization differs.")
    except (TypeError, ValueError):
        raise invalid_response() from None

    plan_name = None
    plan_id = overview.effective_usage.plan_id
    if plan_id is not None:
        try:
            plan = await api._request("GET", f"platform/modules/CONSTRUCTION/plans/{plan_id}", session=session)
        except ConstructionApiClientError as error:
            if error.status_code != 404:
                raise
        else:
            data = plan.data
            if (
                not isinstance(data, dict) or data.get("id") != str(plan_id)
                or data.get("module_code") != "CONSTRUCTION"
                or not isinstance(data.get("name"), str) or not 1 <= len(data["name"].strip()) <= 255
            ):
                raise invalid_response()
            plan_name = " ".join(data["name"].split())
    return overview, plan_name, language


CATALOG_PAGE_SIZE = 5


class CatalogPlan(BaseModel):
    id: UUID
    module_code: Literal["CONSTRUCTION"]
    name: StrictStr = Field(min_length=1, max_length=255)
    price: StrictStr
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    billing_period: Literal["month", "quarter", "year", "one_time"]
    quota_mode: Literal["LIMITED", "UNLIMITED"]
    quota_limit: StrictInt | None = Field(ge=0, le=2**63 - 1)

    @model_validator(mode="after")
    def consistent(self):
        if (
            not self.name.strip()
            or re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?", self.price) is None
            or (self.quota_mode == "LIMITED") != (self.quota_limit is not None)
        ):
            raise ValueError("Invalid catalog plan.")
        if self.price.startswith("-") and Decimal(self.price) != 0:
            raise ValueError("Invalid plan price.")
        return self


class PlanPagination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: StrictStr | None = Field(
        min_length=1, max_length=512, pattern=r"^[A-Za-z0-9_-]+$",
    )


async def read_plans(entry, *, telegram_user_id, tenant_id, cursor=None):
    api, session, language = await subscription_context(
        entry, telegram_user_id=telegram_user_id, tenant_id=tenant_id,
    )
    plans, next_cursor = await read_catalog_page(
        api, session=session, path="platform/modules/CONSTRUCTION/plans", cursor=cursor,
    )
    return plans, next_cursor, language


async def read_catalog_page(api, *, session, path, cursor=None):
    params = {"limit": CATALOG_PAGE_SIZE}
    if cursor is not None:
        params["cursor"] = cursor
    result = await api._request(
        "GET", path, session=session, params=params,
    )
    try:
        if not isinstance(result.data, list) or len(result.data) > CATALOG_PAGE_SIZE:
            raise ValueError("Invalid catalog page.")
        plans = [CatalogPlan.model_validate(value) for value in result.data]
        pagination = PlanPagination.model_validate(result.meta["pagination"])
        ids = [plan.id for plan in plans]
        if ids != sorted(set(ids)) or pagination.next_cursor is not None and (
            pagination.next_cursor == cursor or len(plans) != CATALOG_PAGE_SIZE
        ):
            raise ValueError("Invalid catalog continuation.")
        return plans, pagination.next_cursor
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise invalid_response() from None
