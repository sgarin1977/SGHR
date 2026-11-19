"""Paid-access insertion and exact payment-audit provenance lookup."""
# CON_B014_PAID_MODULE_ACTIVATION_SERVICE_V1
from uuid import UUID

from sqlalchemy import select

from database.models import EventLog
from database.repositories.platform_manual_module_access import (
    PlatformManualModuleAccessRepository,
)


class PlatformPaidModuleAccessRepository(PlatformManualModuleAccessRepository):
    def __init__(self, session):
        super().__init__(session)
        self.audits = EventLog.__table__

    async def lock_payment_audit(
        self, *, tenant_id, user_id, payment_id, audit_id,
    ):
        if any(not isinstance(value, UUID) for value in (
            tenant_id, user_id, payment_id, audit_id,
        )):
            raise ValueError("Exact payment audit identifiers are required.")
        transaction = await self.require_runtime()
        a = self.audits
        result = await self.session.execute(
            select(
                a.c.id, a.c.tenant_id, a.c.user_id,
                a.c.event_type, a.c.entity_type, a.c.entity_id,
                a.c.payload, a.c.platform, a.c.trace_id,
            ).where(
                a.c.id == audit_id,
                a.c.tenant_id == tenant_id,
                a.c.user_id == user_id,
                a.c.event_type == "platform_module_payment_recorded",
                a.c.entity_type == "payment",
                a.c.entity_id == payment_id,
            ).with_for_update(read=True, of=a)
            .execution_options(autoflush=False)
        )
        if self.session.get_transaction() is not transaction:
            raise ValueError("Payment provenance transaction changed.")
        return result.mappings().one_or_none()
