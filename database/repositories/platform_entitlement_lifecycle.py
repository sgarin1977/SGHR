"""Existing entitlement row locks and conditional suspension."""
# CON_B017_ENTITLEMENT_SUSPEND_V1
# CON_B017_ENTITLEMENT_RESUME_V1
# CON_B017_ENTITLEMENT_REVOKE_V1
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import select, update

from database.repositories.platform_manual_module_access import (
    PlatformManualModuleAccessRepository,
)
from database.repositories.platform_module_payments import instant

MAX_VERSION = 2**63 - 1


class PlatformEntitlementLifecycleRepository(PlatformManualModuleAccessRepository):
    async def list_for_management(self, *, tenant_id, module_id, after_id, limit):
        if (
            any(not isinstance(value, UUID) for value in (tenant_id, module_id))
            or after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 21
        ):
            raise ValueError("Canonical entitlement page selectors are required.")
        transaction = await self.require_runtime()
        table = self.table
        statement = select(*table.c).where(
            table.c.tenant_id == tenant_id, table.c.module_id == module_id,
            table.c.module_code == "CONSTRUCTION",
        )
        if after_id is not None:
            statement = statement.where(table.c.id > after_id)
        result = await self.session.execute(
            statement.order_by(table.c.id).limit(limit).execution_options(autoflush=False)
        )
        if self.session.get_transaction() is not transaction:
            raise ValueError("Entitlement read transaction changed.")
        return result.mappings().all()

    def entitlement_for_update_statement(
        self, *, tenant_id, entitlement_id, module_id,
    ):
        if any(not isinstance(value, UUID) for value in (
            tenant_id, entitlement_id, module_id,
        )):
            raise ValueError("Canonical entitlement selectors are required.")
        t = self.table
        return select(*t.c).where(
            t.c.tenant_id == tenant_id,
            t.c.id == entitlement_id,
            t.c.module_id == module_id,
            t.c.module_code == "CONSTRUCTION",
        ).with_for_update(of=t).execution_options(autoflush=False)

    async def get_for_update(self, *, tenant_id, entitlement_id, module_id):
        statement = self.entitlement_for_update_statement(
            tenant_id=tenant_id, entitlement_id=entitlement_id,
            module_id=module_id,
        )
        transaction = await self.require_runtime()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Entitlement transaction changed.")
        return row

    async def suspend(self, *, before, as_of):
        if (
            not isinstance(before, Mapping)
            or set(before) != set(self.table.c.keys())
            or any(not isinstance(before[name], UUID) for name in (
                "id", "tenant_id", "module_id",
            ))
            or before["module_code"] != "CONSTRUCTION"
            or before["status"] not in ("FREE", "ACTIVE", "GRACE_PERIOD")
            or type(before["row_version"]) is not int
            or not 1 <= before["row_version"] < MAX_VERSION
        ):
            raise ValueError("An exact suspendable entitlement snapshot is required.")
        as_of = instant(as_of)
        transaction = await self.require_runtime()
        t = self.table
        row = (await self.session.execute(
            update(t).where(
                t.c.id == before["id"],
                t.c.tenant_id == before["tenant_id"],
                t.c.module_id == before["module_id"],
                t.c.module_code == "CONSTRUCTION",
                t.c.status == before["status"],
                t.c.source_type == before["source_type"],
                t.c.row_version == before["row_version"],
            ).values(
                status="SUSPENDED",
                row_version=t.c.row_version + 1,
                updated_at=as_of,
            ).returning(*t.c).execution_options(
                autoflush=False, synchronize_session=False,
            )
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Entitlement transaction changed.")
        return row


    async def resume(self, *, before, status, as_of):
        if (
            not isinstance(before, Mapping)
            or set(before) != set(self.table.c.keys())
            or any(not isinstance(before[name], UUID) for name in (
                "id", "tenant_id", "module_id",
            ))
            or before["module_code"] != "CONSTRUCTION"
            or before["status"] != "SUSPENDED"
            or type(before["row_version"]) is not int
            or not 1 <= before["row_version"] < MAX_VERSION
            or type(status) is not str
            or status not in ("FREE", "ACTIVE", "GRACE_PERIOD")
            or status == "FREE" and before["source_type"] != "FREE"
            or status == "ACTIVE" and before["source_type"] == "FREE"
        ):
            raise ValueError("An exact suspended entitlement and server target are required.")
        as_of = instant(as_of)
        transaction = await self.require_runtime()
        t = self.table
        row = (await self.session.execute(
            update(t).where(
                t.c.id == before["id"],
                t.c.tenant_id == before["tenant_id"],
                t.c.module_id == before["module_id"],
                t.c.module_code == "CONSTRUCTION",
                t.c.status == "SUSPENDED",
                t.c.source_type == before["source_type"],
                t.c.row_version == before["row_version"],
            ).values(
                status=status,
                row_version=t.c.row_version + 1,
                updated_at=as_of,
            ).returning(*t.c).execution_options(
                autoflush=False, synchronize_session=False,
            )
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Entitlement transaction changed.")
        return row


    async def revoke(self, *, before, as_of):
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
        ):
            raise ValueError("An exact revocable entitlement snapshot is required.")
        as_of = instant(as_of)
        transaction = await self.require_runtime()
        t = self.table
        row = (await self.session.execute(
            update(t).where(
                t.c.id == before["id"],
                t.c.tenant_id == before["tenant_id"],
                t.c.module_id == before["module_id"],
                t.c.module_code == "CONSTRUCTION",
                t.c.status == before["status"],
                t.c.source_type == before["source_type"],
                t.c.row_version == before["row_version"],
            ).values(
                status="CANCELLED",
                row_version=t.c.row_version + 1,
                updated_at=as_of,
            ).returning(*t.c).execution_options(
                autoflush=False, synchronize_session=False,
            )
        )).mappings().one_or_none()
        if self.session.get_transaction() is not transaction:
            raise ValueError("Entitlement transaction changed.")
        return row
