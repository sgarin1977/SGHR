"""Conditional end-date changes in existing module_entitlements."""
# CON_B017_ENTITLEMENT_PERIOD_V1
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import update

from database.repositories.platform_entitlement_lifecycle import (
    PlatformEntitlementLifecycleRepository,
)
from database.repositories.platform_module_payments import instant

MAX_VERSION = 2**63 - 1


class PlatformEntitlementPeriodRepository(PlatformEntitlementLifecycleRepository):
    async def change_period(self, *, before, valid_until, status, as_of):
        if (
            not isinstance(before, Mapping)
            or set(before) != set(self.table.c.keys())
            or any(not isinstance(before[name], UUID) for name in (
                "id", "tenant_id", "module_id",
            ))
            or before["module_code"] != "CONSTRUCTION"
            or before["status"] not in (
                "FREE", "ACTIVE", "GRACE_PERIOD", "SUSPENDED", "EXPIRED",
            )
            or type(before["row_version"]) is not int
            or not 1 <= before["row_version"] < MAX_VERSION
            or type(status) is not str
            or status not in (
                "FREE", "ACTIVE", "GRACE_PERIOD", "SUSPENDED", "EXPIRED",
            )
            or (before["status"] == "SUSPENDED") != (status == "SUSPENDED")
            or status == "FREE" and before["source_type"] != "FREE"
            or status == "ACTIVE" and before["source_type"] == "FREE"
        ):
            raise ValueError("An exact editable entitlement snapshot is required.")
        end = None if valid_until is None else instant(valid_until)
        start = instant(before["valid_from"])
        if end is not None and end <= start:
            raise ValueError("The end must follow the existing start.")
        if end == before["valid_until"]:
            raise ValueError("A changed end date is required.")
        as_of = instant(as_of)
        transaction = await self.require_runtime()
        t = self.table
        previous_end = (
            t.c.valid_until.is_(None) if before["valid_until"] is None
            else t.c.valid_until == before["valid_until"]
        )
        row = (await self.session.execute(
            update(t).where(
                t.c.id == before["id"],
                t.c.tenant_id == before["tenant_id"],
                t.c.module_id == before["module_id"],
                t.c.module_code == "CONSTRUCTION",
                t.c.status == before["status"],
                t.c.source_type == before["source_type"],
                t.c.row_version == before["row_version"],
                t.c.valid_from == before["valid_from"],
                previous_end,
            ).values(
                valid_until=end,
                status=status,
                row_version=t.c.row_version + 1,
                updated_at=as_of,
            ).returning(*t.c).execution_options(
                autoflush=False, synchronize_session=False,
            )
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Entitlement period transaction changed.")
        return row
