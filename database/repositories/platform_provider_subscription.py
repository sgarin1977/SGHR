"""Provider activation audit provenance in existing Platform tables."""
# CON_B016_PROVIDER_ACTIVATION_SERVICE_V1
from uuid import UUID

from sqlalchemy import select

from database.repositories.platform_paid_module_access import (
    PlatformPaidModuleAccessRepository,
)


class PlatformProviderSubscriptionRepository(PlatformPaidModuleAccessRepository):
    async def lock_notification_audit(self, *, tenant_id, audit_id):
        if any(not isinstance(value, UUID) for value in (tenant_id, audit_id)):
            raise ValueError("Canonical audit identifiers are required.")
        transaction = self.session.get_transaction()
        await self.require_runtime()
        a = self.audits
        row = (await self.session.execute(
            select(
                a.c.id, a.c.tenant_id, a.c.user_id,
                a.c.event_type, a.c.entity_type, a.c.entity_id,
                a.c.payload, a.c.platform, a.c.trace_id,
            ).where(
                a.c.id == audit_id,
                a.c.tenant_id == tenant_id,
            ).with_for_update(read=True, of=a)
            .execution_options(autoflush=False)
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Notification audit transaction changed.")
        return row
