"""Exact active plan serialization for an internal payment command."""
# CON_B013_AUTHORIZED_BANK_TRANSFER_V1
from uuid import UUID

from sqlalchemy import select

from database.repositories.platform_subscription_plans import (
    PlatformSubscriptionPlanRepository,
)
from database.repositories.platform_subscription_admin import (
    PlatformSubscriptionAdminRepository,
)


class PlatformModulePaymentPlanRepository(PlatformSubscriptionPlanRepository):
    async def require_runtime(self):
        return await PlatformSubscriptionAdminRepository(
            self.session,
        ).require_runtime()

    async def lock_active(self, *, plan_id):
        if not isinstance(plan_id, UUID):
            raise ValueError("An exact plan identifier is required.")
        transaction = await self.require_runtime()
        c = self.table.c
        result = await self.session.execute(
            select(*c).where(
                c.id == plan_id,
                c.module_code == "CONSTRUCTION",
                c.status == "active",
            ).with_for_update(read=True)
            .execution_options(autoflush=False)
        )
        if self.session.get_transaction() is not transaction:
            raise ValueError("Payment plan transaction changed.")
        return result.mappings().one_or_none()
