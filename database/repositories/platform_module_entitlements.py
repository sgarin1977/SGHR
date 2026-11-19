"""Exact tenant/module entitlement reads. No activation, debit or commit."""
from datetime import datetime, timedelta
import re
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select

from database.models import (
    Module, Suite, SuiteModule, PlatformModuleEntitlement, PlatformSubscriptionPlan,
    PlatformModuleUsage,
)
from database.repositories.platform_subscription_plans import (
    module_code as require_module_code,
)


def effective_non_free_window(table, *, as_of, grace_floor):
    return and_(
        table.c.valid_from <= as_of,
        table.c.status.in_(("ACTIVE", "GRACE_PERIOD")),
        or_(table.c.valid_until.is_(None), table.c.valid_until > grace_floor),
    )


class PlatformModuleEntitlementRepository:
    def __init__(self, session):
        self.session = session
        self.table = PlatformModuleEntitlement.__table__
        self.plan_table = PlatformSubscriptionPlan.__table__
        self.usage_table = PlatformModuleUsage.__table__

    async def registration(self, *, suite_code, registry_module_code):
        for value in (suite_code, registry_module_code):
            if type(value) is not str or re.fullmatch(
                r"[a-z][a-z0-9_]*([.][a-z][a-z0-9_]*)*", value,
            ) is None:
                raise ValueError("Exact registry code required.")
        m, s, link = Module.__table__, Suite.__table__, SuiteModule.__table__
        statement = select(
            m.c.id.label("module_id"),
            m.c.code.label("registry_module_code"),
            s.c.id.label("suite_id"),
            s.c.code.label("suite_code"),
            link.c.id.label("suite_module_id"),
        ).select_from(
            m.join(link, link.c.module_id == m.c.id)
             .join(s, s.c.id == link.c.suite_id)
        ).where(
            m.c.code == registry_module_code,
            s.c.code == suite_code,
        )
        result = await self.session.execute(
            statement.execution_options(autoflush=False),
        )
        return result.mappings().one_or_none()

    async def list_for_module(
        self, *, tenant_id, module_code, after_id=None, limit=21,
    ):
        require_module_code(module_code)
        if (
            not isinstance(tenant_id, UUID)
            or after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 101
        ):
            raise ValueError("Invalid entitlement page context.")
        t, p = self.table, self.plan_table
        statement = select(
            *t.c, p.c.module_code.label("plan_module_code"),
        ).select_from(
            t.outerjoin(p, p.c.id == t.c.plan_id),
        ).where(
            t.c.tenant_id == tenant_id,
            t.c.module_code == module_code,
        )
        if after_id is not None:
            statement = statement.where(t.c.id > after_id)
        result = await self.session.execute(
            statement.order_by(t.c.id).limit(limit)
            .execution_options(autoflush=False),
        )
        return result.mappings().all()


    # CON_B005_INITIAL_FREE_USAGE_QUERY_V1
    async def lookup_initial_free_usage(self, *, tenant_id, module_code):
        """One SQL snapshot of the pool and its organization-wide ledger sum."""
        require_module_code(module_code)
        if not isinstance(tenant_id, UUID):
            raise ValueError("Canonical tenant UUID required.")
        t, p, u = self.table, self.plan_table, self.usage_table
        used = select(
            func.coalesce(func.sum(u.c.quantity), 0),
        ).where(
            u.c.tenant_id == t.c.tenant_id,
            u.c.module_code == t.c.module_code,
            u.c.entitlement_id == t.c.id,
        ).correlate(t).scalar_subquery()
        result = await self.session.execute(
            select(
                *t.c,
                p.c.module_code.label("plan_module_code"),
                used.label("used_quantity"),
            ).select_from(
                t.outerjoin(p, p.c.id == t.c.plan_id),
            ).where(
                t.c.tenant_id == tenant_id,
                t.c.module_code == module_code,
                t.c.source_type == "FREE",
            ).order_by(t.c.id).limit(2)
            .execution_options(autoflush=False)
        )
        return result.mappings().all()

    # CON_B009_ENTITLEMENT_USAGE_READ_V1
    async def lookup_entitlement_usage(
        self, *, tenant_id, module_code, entitlement_id,
    ):
        """One SQL snapshot of one tenant-bound entitlement and its ledger sum."""
        require_module_code(module_code)
        if any(not isinstance(value, UUID) for value in (tenant_id, entitlement_id)):
            raise ValueError("Canonical tenant and entitlement UUIDs required.")
        t = self.table
        statement = self._usage_statement().where(
            t.c.tenant_id == tenant_id,
            t.c.module_code == module_code,
            t.c.id == entitlement_id,
        )
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.mappings().one_or_none()

    async def lookup_effective_usage_candidates(
        self, *, tenant_id, module_code, as_of, grace_period_seconds,
    ):
        """Read bounded FREE and non-FREE candidates with their ledger sums."""
        if (
            not isinstance(tenant_id, UUID) or module_code != "CONSTRUCTION"
            or not isinstance(as_of, datetime)
            or as_of.tzinfo is None or as_of.utcoffset() is None
            or type(grace_period_seconds) is not int or grace_period_seconds < 0
        ):
            raise ValueError("Canonical Construction usage context required.")
        floor = as_of - timedelta(seconds=grace_period_seconds)
        t = self.table
        scope = (t.c.tenant_id == tenant_id, t.c.module_code == module_code)
        is_free = t.c.source_type == "FREE"
        started = t.c.valid_from <= as_of
        priority = case(
            (is_free, 0),
            (effective_non_free_window(t, as_of=as_of, grace_floor=floor), 1),
            (started, 2),
            else_=3,
        ).label("billing_priority")
        order = (
            priority,
            case((started, t.c.valid_from)).desc(),
            case((~started, t.c.valid_from)).asc(),
            t.c.id,
        )
        scoped_ids = select(t.c.id).where(*scope)
        free = scoped_ids.where(is_free).order_by(t.c.id).limit(2).cte("free_candidates")
        non_free = scoped_ids.where(~is_free).order_by(*order).limit(2).cte("non_free_candidates")
        statement = self._usage_statement().add_columns(priority).where(
            *scope,
            or_(t.c.id.in_(select(free.c.id)), t.c.id.in_(select(non_free.c.id))),
        ).order_by(*order)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.mappings().all()

    def _usage_statement(self):
        t, p, u = self.table, self.plan_table, self.usage_table
        used = select(func.coalesce(func.sum(u.c.quantity), 0)).where(
            u.c.tenant_id == t.c.tenant_id,
            u.c.module_code == t.c.module_code,
            u.c.entitlement_id == t.c.id,
        ).correlate(t).scalar_subquery()
        return select(
            *t.c,
            p.c.module_code.label("plan_module_code"),
            p.c.quota_mode.label("plan_quota_mode"),
            p.c.quota_limit.label("plan_quota_limit"),
            used.label("used_quantity"),
        ).select_from(t.outerjoin(p, p.c.id == t.c.plan_id))
