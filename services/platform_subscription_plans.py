"""Authorized Platform plan reads. No issuance, quota debit or public route."""
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re
from uuid import UUID

from services.api_identity import ApiActorContext, ApiIdentityAccessError
from services.platform_currency_catalog import require_platform_currency

MAX_VERSION = 2**63 - 1
PERIODS = frozenset(("month", "quarter", "year", "one_time"))


class PlanCatalogValidationError(ValueError):
    pass


class PlanCatalogDenied(Exception):
    pass


class PlanCatalogNotFound(Exception):
    pass


class PlanCatalogOperationError(Exception):
    pass


def _code(value):
    if type(value) is not str or re.fullmatch(
        r"[A-Z][A-Z0-9_]{0,63}", value,
    ) is None:
        raise PlanCatalogValidationError("An exact catalog code is required.")
    return value


@dataclass(frozen=True)
class SubscriptionPlanView:
    id: UUID
    module_code: str
    code: str
    name: str
    description: str | None
    price: Decimal
    currency: str
    billing_period: str
    quota_mode: str
    quota_limit: int | None
    row_version: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class SubscriptionPlanPage:
    tenant_id: UUID
    user_id: UUID
    module_code: str
    items: tuple[SubscriptionPlanView, ...]
    next_after_id: UUID | None


def _state(row, module_code):
    fields = SubscriptionPlanView.__dataclass_fields__
    if (
        not isinstance(row, Mapping)
        or set(row) != set(fields) | {"status", "created_by_user_id"}
    ):
        raise PlanCatalogOperationError("Plan record shape differs.")
    quota = row["quota_limit"]
    if (
        not isinstance(row["id"], UUID)
        or not isinstance(row["created_by_user_id"], UUID)
        or row["module_code"] != module_code
        or type(row["code"]) is not str
        or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", row["code"]) is None
        or type(row["name"]) is not str
        or not 1 <= len(row["name"]) <= 255 or not row["name"].strip()
        or row["description"] is not None and (
            type(row["description"]) is not str
            or len(row["description"]) > 4000
        )
        or row["status"] != "active"
        or not isinstance(row["price"], Decimal)
        or not row["price"].is_finite() or row["price"] < 0
        or type(row["billing_period"]) is not str
        or row["billing_period"] not in PERIODS
        or not (
            row["quota_mode"] == "LIMITED"
            and type(quota) is int and 0 <= quota <= MAX_VERSION
            or row["quota_mode"] == "UNLIMITED" and quota is None
        )
        or type(row["row_version"]) is not int
        or not 1 <= row["row_version"] <= MAX_VERSION
    ):
        raise PlanCatalogOperationError("Plan record is invalid.")
    for name in ("created_at", "updated_at"):
        value = row[name]
        if (
            not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None
        ):
            raise PlanCatalogOperationError("Plan timestamp is invalid.")
    if row["updated_at"] < row["created_at"]:
        raise PlanCatalogOperationError("Plan timestamps disagree.")
    try:
        require_platform_currency(row["currency"])
    except ValueError:
        raise PlanCatalogOperationError("Plan currency is invalid.") from None
    values = {name: row[name] for name in fields}
    for name in ("created_at", "updated_at"):
        values[name] = values[name].astimezone(timezone.utc)
    return SubscriptionPlanView(**values)


class PlatformSubscriptionPlanCatalog:
    """A server-supplied authorizer is mandatory; no role or permission default."""

    def __init__(self, *, session, repository, identity, authorizer):
        if (
            session is None
            or any(
                getattr(value, "session", None) is not session
                for value in (repository, identity, authorizer)
            )
            or not callable(getattr(authorizer, "require_catalog_read", None))
        ):
            raise ValueError("A shared-session Platform authorizer is required.")
        self.session, self.repository = session, repository
        self.identity, self.authorizer = identity, authorizer

    def _same(self, transaction):
        if (
            self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or any(
                bool(getattr(self.session, name))
                for name in ("new", "dirty", "deleted")
            )
        ):
            raise PlanCatalogOperationError("Catalog read transaction changed.")

    async def _authorize(self, actor, module_code):
        self.session.expire_all()
        current = await self.identity.require_actor(
            user_id=actor.user_id, tenant_id=actor.tenant_id,
        )
        if (
            not isinstance(current, ApiActorContext)
            or current.status != "active"
            or current.user_id != actor.user_id
            or current.tenant_id != actor.tenant_id
        ):
            raise PlanCatalogDenied("Plan catalog is unavailable.")
        allowed = await self.authorizer.require_catalog_read(
            actor=current, module_code=module_code,
        )
        if allowed is not True:
            raise PlanCatalogDenied("Plan catalog permission is required.")

    @asynccontextmanager
    async def _read(self, actor, module_code):
        if (
            not isinstance(actor, ApiActorContext) or actor.status != "active"
            or not isinstance(actor.user_id, UUID)
            or not isinstance(actor.tenant_id, UUID)
        ):
            raise PlanCatalogDenied("Plan catalog is unavailable.")
        transaction = self.session.get_transaction()
        if transaction is None:
            raise PlanCatalogOperationError("An active outer read transaction is required.")
        self._same(transaction)
        try:
            with self.session.no_autoflush:
                await self._authorize(actor, module_code)
                self._same(transaction)
                yield transaction
                self._same(transaction)
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise PlanCatalogOperationError("Catalog read rollback failed.") from None
            if isinstance(error, ApiIdentityAccessError):
                raise PlanCatalogDenied("Plan catalog is unavailable.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                PlanCatalogDenied, PlanCatalogNotFound, PlanCatalogOperationError,
            )):
                raise
            raise PlanCatalogOperationError("Plan catalog read failed.") from None

    async def list_for_actor(
        self, *, actor, module_code, after_id=None, limit=20,
    ):
        module_code = _code(module_code)
        if (
            after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 100
        ):
            raise PlanCatalogValidationError("Invalid catalog page.")
        async with self._read(actor, module_code) as transaction:
            rows = await self.repository.list_active(
                module_code=module_code, after_id=after_id, limit=limit + 1,
            )
            self._same(transaction)
            if not isinstance(rows, (list, tuple)) or len(rows) > limit + 1:
                raise PlanCatalogOperationError("Catalog page differs.")
            items = tuple(_state(row, module_code) for row in rows)
            ids = [item.id for item in items]
            if (
                ids != sorted(set(ids))
                or len({item.code for item in items}) != len(items)
                or after_id is not None and any(uid <= after_id for uid in ids)
            ):
                raise PlanCatalogOperationError("Catalog page order differs.")
            await self._authorize(actor, module_code)
            self._same(transaction)
            visible = items[:limit]
            return SubscriptionPlanPage(
                actor.tenant_id, actor.user_id, module_code, visible,
                visible[-1].id if len(items) > limit else None,
            )

    async def get_for_actor(self, *, actor, module_code, plan_id):
        module_code = _code(module_code)
        if not isinstance(plan_id, UUID):
            raise PlanCatalogValidationError("An exact plan UUID is required.")
        async with self._read(actor, module_code) as transaction:
            row = await self.repository.get_active(
                module_code=module_code, plan_id=plan_id,
            )
            self._same(transaction)
            await self._authorize(actor, module_code)
            self._same(transaction)
            if row is None:
                raise PlanCatalogNotFound("Plan is unavailable.")
            item = _state(row, module_code)
            if item.id != plan_id:
                raise PlanCatalogOperationError("Plan identity differs.")
            return item


def build_platform_subscription_plan_catalog(session, *, authorizer):
    from database.repositories.platform_subscription_plans import (
        PlatformSubscriptionPlanRepository,
    )
    from services.api_identity import ApiIdentityService
    return PlatformSubscriptionPlanCatalog(
        session=session,
        repository=PlatformSubscriptionPlanRepository(session),
        identity=ApiIdentityService(session),
        authorizer=authorizer,
    )
