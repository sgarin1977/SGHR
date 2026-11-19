"""Lifecycle completion audit lookup; caller owns authorization and commit."""
# CON_B017_LIFECYCLE_WORKFLOW_V1
from uuid import UUID

from sqlalchemy import select

from database.models import EventLog
from database.repositories.platform_entitlement_period import (
    PlatformEntitlementPeriodRepository,
)


class PlatformEntitlementWorkflowRepository(PlatformEntitlementPeriodRepository):
    def __init__(self, session):
        super().__init__(session)
        self.audits = EventLog.__table__

    async def lock_lifecycle_audit(
        self, *, tenant_id, user_id, entitlement_id, audit_id,
    ):
        if any(not isinstance(value, UUID) for value in (
            tenant_id, user_id, entitlement_id, audit_id,
        )):
            raise ValueError("Canonical lifecycle audit selectors are required.")
        transaction = await self.require_runtime()
        a = self.audits
        row = (await self.session.execute(
            select(
                a.c.id, a.c.tenant_id, a.c.user_id,
                a.c.event_type, a.c.entity_type, a.c.entity_id,
                a.c.payload, a.c.platform, a.c.trace_id,
            ).where(
                a.c.id == audit_id,
                a.c.tenant_id == tenant_id,
                a.c.user_id == user_id,
                a.c.entity_type == "module_entitlement",
                a.c.entity_id == entitlement_id,
                a.c.platform == "api",
            ).with_for_update(read=True, of=a)
            .execution_options(autoflush=False)
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Lifecycle completion transaction changed.")
        return row
