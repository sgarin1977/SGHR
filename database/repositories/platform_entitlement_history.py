"""Scoped read-only entitlement history from existing event_logs."""
# CON_B018_ENTITLEMENT_HISTORY_READ_V1
from uuid import UUID

from sqlalchemy import and_, or_, select

from database.models import EventLog
from database.repositories.platform_manual_module_access import (
    PlatformManualModuleAccessRepository,
)

EVENT_TYPES = (
    "platform_module_access_granted",
    "platform_module_access_activated",
    "platform_module_access_suspended",
    "platform_module_access_resumed",
    "platform_module_access_revoked",
    "platform_module_access_extended",
    "platform_module_access_shortened",
    "platform_module_access_grace_period_started",
    "platform_module_access_expired",
)
BOOTSTRAP_EVENT = "platform_organization_bootstrapped"


class PlatformEntitlementHistoryRepository(PlatformManualModuleAccessRepository):
    def __init__(self, session):
        super().__init__(session)
        self.audits = EventLog.__table__

    async def history_target(self, *, tenant_id):
        if not isinstance(tenant_id, UUID):
            raise ValueError("A canonical organization identifier is required.")
        transaction = await self.require_runtime()
        t = self.tenants
        row = (await self.session.execute(
            select(t.c.id, t.c.status).where(t.c.id == tenant_id)
            .with_for_update(read=True, of=t)
            .execution_options(autoflush=False)
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("History transaction changed.")
        return row

    def _scope(self, *, tenant_id, module_id, entitlement_id):
        if (
            not isinstance(tenant_id, UUID)
            or not isinstance(module_id, UUID)
            or entitlement_id is not None and not isinstance(entitlement_id, UUID)
        ):
            raise ValueError("Canonical history selectors are required.")
        a = self.audits
        p = a.c.payload
        ordinary = and_(
            a.c.entity_type == "module_entitlement",
            a.c.event_type.in_(EVENT_TYPES),
            p["module_code"].as_string() == "CONSTRUCTION",
            p["module_id"].as_string() == str(module_id),
        )
        bootstrap = and_(
            a.c.event_type == BOOTSTRAP_EVENT,
            a.c.entity_type == "tenant",
            a.c.entity_id == tenant_id,
            p["operation"].as_string() == "construction_onboarding",
            p["suite_code"].as_string() == "construction",
            p["initial_free_pool_id"].as_string().is_not(None),
        )
        if entitlement_id is not None:
            ordinary = and_(ordinary, a.c.entity_id == entitlement_id)
            bootstrap = and_(
                bootstrap,
                p["initial_free_pool_id"].as_string() == str(entitlement_id),
            )
        return and_(a.c.tenant_id == tenant_id, or_(ordinary, bootstrap))

    def _columns(self):
        a = self.audits
        return (
            a.c.id, a.c.tenant_id, a.c.user_id,
            a.c.event_type, a.c.entity_type, a.c.entity_id,
            a.c.payload, a.c.platform, a.c.trace_id, a.c.created_at,
        )

    async def history_anchor(
        self, *, tenant_id, module_id, entitlement_id, after_id,
    ):
        if not isinstance(after_id, UUID):
            raise ValueError("A canonical history continuation is required.")
        scope = self._scope(
            tenant_id=tenant_id, module_id=module_id, entitlement_id=entitlement_id,
        )
        transaction = await self.require_runtime()
        row = (await self.session.execute(
            select(*self._columns()).where(scope, self.audits.c.id == after_id)
            .execution_options(autoflush=False)
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("History transaction changed.")
        return row

    def history_statement(
        self, *, tenant_id, module_id, entitlement_id=None,
        after_id=None, limit=21,
    ):
        if (
            type(limit) is not int or not 1 <= limit <= 101
            or after_id is not None and not isinstance(after_id, UUID)
        ):
            raise ValueError("History pagination is invalid.")
        a = self.audits
        scope = self._scope(
            tenant_id=tenant_id, module_id=module_id, entitlement_id=entitlement_id,
        )
        statement = select(*self._columns()).where(scope)
        if after_id is not None:
            # Compare stored timestamps to stored timestamps. The continuation
            # carries no caller-supplied timestamp or timezone assumption.
            anchor_time = (
                select(a.c.created_at)
                .where(scope, a.c.id == after_id)
                .correlate(None).scalar_subquery()
            )
            statement = statement.where(or_(
                a.c.created_at < anchor_time,
                and_(a.c.created_at == anchor_time, a.c.id < after_id),
            ))
        return statement.order_by(
            a.c.created_at.desc(), a.c.id.desc(),
        ).limit(limit).execution_options(autoflush=False)

    async def list_history(self, **values):
        statement = self.history_statement(**values)
        transaction = await self.require_runtime()
        rows = (await self.session.execute(statement)).mappings().all()
        if self.session.get_transaction() is not transaction:
            raise ValueError("History transaction changed.")
        return rows
