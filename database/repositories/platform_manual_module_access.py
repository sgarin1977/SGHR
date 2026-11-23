"""Canonical manual entitlement insertion; caller owns audit and transaction."""
# CON_B007_MANUAL_MODULE_ACCESS_SERVICE_V1
# CON_B009_NON_FREE_WINDOW_GUARD_20261118_V1
from collections.abc import Mapping
from datetime import timedelta
from uuid import UUID

from sqlalchemy import insert, select, or_

from database.models import Tenant, Module, Suite, SuiteModule
from database.repositories.platform_module_entitlements import (
    PlatformModuleEntitlementRepository,
)
from database.repositories.platform_subscription_admin import (
    PlatformSubscriptionAdminRepository,
)
from database.repositories.platform_module_payments import instant


MANUAL_TARGET_STATUSES = ("active", "paused", "suspended")


class EntitlementWindowConflict(Exception):
    """Another non-FREE entitlement occupies the proposed usable window."""


class PlatformManualModuleAccessRepository(PlatformModuleEntitlementRepository):
    def __init__(self, session):
        super().__init__(session)
        self.tenants = Tenant.__table__
        self.modules = Module.__table__
        self.suites = Suite.__table__
        self.suite_modules = SuiteModule.__table__

    async def require_runtime(self):
        return await PlatformSubscriptionAdminRepository(
            self.session,
        ).require_runtime()

    async def lock_target(self, *, tenant_id):
        await self.require_runtime()
        t = self.tenants
        result = await self.session.execute(
            select(t.c.id, t.c.status).where(
                t.c.id == tenant_id,
                t.c.status.in_(MANUAL_TARGET_STATUSES),
            ).with_for_update().execution_options(autoflush=False)
        )
        return result.mappings().one_or_none()

    async def list_targets(self, *, after_id, limit):
        if (
            after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 21
        ):
            raise ValueError("Organization page selectors are invalid.")
        transaction = await self.require_runtime()
        tenants = self.tenants
        statement = select(tenants.c.id, tenants.c.name, tenants.c.status).where(
            tenants.c.status.in_(MANUAL_TARGET_STATUSES),
        )
        if after_id is not None:
            statement = statement.where(tenants.c.id > after_id)
        result = await self.session.execute(
            statement.order_by(tenants.c.id).limit(limit).execution_options(autoflush=False)
        )
        if self.session.get_transaction() is not transaction:
            raise ValueError("Organization page transaction changed.")
        return result.mappings().all()

    async def lock_registration(self):
        await self.require_runtime()
        m, s, link = self.modules, self.suites, self.suite_modules
        result = await self.session.execute(
            select(
                m.c.id.label("module_id"),
                m.c.code.label("registry_module_code"),
                s.c.id.label("suite_id"),
                s.c.code.label("suite_code"),
                link.c.id.label("suite_module_id"),
            ).select_from(
                m.join(link, link.c.module_id == m.c.id)
                 .join(s, s.c.id == link.c.suite_id)
            ).where(
                m.c.code == "construction.core",
                s.c.code == "construction",
            ).with_for_update(read=True, of=(m, s, link))
            .execution_options(autoflush=False)
        )
        return result.mappings().one_or_none()

    async def insert_access(self, *, values):
        await self.require_runtime()
        if not isinstance(values, dict) or set(values) != set(self.table.c.keys()):
            raise ValueError("Complete canonical entitlement values required.")
        result = await self.session.execute(
            insert(self.table).values(**values).returning(*self.table.c)
        )
        return result.mappings().one()

    async def assert_non_free_window_available(
        self, *, tenant_id, module_id, valid_from, valid_until,
        as_of, grace_period_seconds, exclude_id=None,
    ):
        """Lock and inspect a proposed non-FREE usable period.

        The caller must authorize the operation and keep this SAME outer
        transaction through its conditional write, audit and final commit.
        This primitive does not authorize, mutate or commit anything.

        ACTIVE/GRACE_PERIOD rows reserve their remaining current/future
        usable windows, including configured grace. FREE, suspended,
        cancelled and expired rows do not reserve a non-FREE window.

        exclude_id is only a self-exclusion selector for a separately
        authorized versioned update, never authority to replace another row.
        """
        if (
            any(not isinstance(value, UUID) for value in (tenant_id, module_id))
            or exclude_id is not None and not isinstance(exclude_id, UUID)
            or type(grace_period_seconds) is not int
            or grace_period_seconds < 0
        ):
            raise ValueError("Explicit scoped non-FREE window parameters required.")

        start = instant(valid_from)
        end = None if valid_until is None else instant(valid_until)
        now = instant(as_of)
        if end is not None and end <= start:
            raise ValueError("The non-FREE end must follow its start.")

        try:
            duration = timedelta(seconds=grace_period_seconds)
            lower = max(start, now)
            upper = None if end is None else end + duration
            existing_end_floor = lower - duration
        except OverflowError:
            raise ValueError("The non-FREE grace window is not representable.") from None

        transaction = await self.require_runtime()

        def same_transaction():
            actual = self.session.get_transaction()
            if (
                actual is not transaction
                or actual is None or actual.is_active is not True
                or self.session.in_transaction() is not True
                or self.session.get_nested_transaction() is not None
                or any(bool(getattr(self.session, name)) for name in (
                    "new", "dirty", "deleted",
                ))
            ):
                raise ValueError("The non-FREE window transaction changed.")

        same_transaction()
        target = await self.lock_target(tenant_id=tenant_id)
        same_transaction()
        if (
            not isinstance(target, Mapping)
            or set(target) != {"id", "status"}
            or target["id"] != tenant_id
            or target["status"] not in ("active", "paused", "suspended")
        ):
            raise ValueError("The non-FREE target organization is unavailable.")

        # Historical overlap cannot produce two current/future usable rights.
        if upper is not None and upper <= lower:
            return True

        t = self.table
        names = (
            "id", "tenant_id", "module_id", "module_code",
            "source_type", "status", "valid_from", "valid_until",
        )
        statement = select(*(t.c[name] for name in names)).where(
            t.c.tenant_id == tenant_id,
            t.c.module_code == "CONSTRUCTION",
            t.c.source_type != "FREE",
            t.c.status.in_(("ACTIVE", "GRACE_PERIOD")),
            or_(
                t.c.valid_until.is_(None),
                t.c.valid_until > existing_end_floor,
            ),
        )
        if upper is not None:
            statement = statement.where(t.c.valid_from < upper)
        if exclude_id is not None:
            statement = statement.where(t.c.id != exclude_id)

        statement = (
            statement.order_by(t.c.id).limit(1)
            .with_for_update(of=t).execution_options(autoflush=False)
        )
        row = (
            await self.session.execute(statement)
        ).mappings().one_or_none()
        same_transaction()

        if row is None:
            return True
        if (
            not isinstance(row, Mapping) or set(row) != set(names)
            or not isinstance(row["id"], UUID)
            or row["id"] == exclude_id
            or row["tenant_id"] != tenant_id
            or row["module_id"] != module_id
            or row["module_code"] != "CONSTRUCTION"
            or row["source_type"] not in (
                "MANUAL_FREE", "BARTER", "PARTNER", "PROMO",
                "PAID_OFFLINE", "PAID_AUTOMATIC", "INTERNAL",
            )
            or row["status"] not in ("ACTIVE", "GRACE_PERIOD")
        ):
            raise ValueError("The conflicting non-FREE context differs.")

        previous_start = instant(row["valid_from"])
        previous_end = (
            None if row["valid_until"] is None else instant(row["valid_until"])
        )
        if previous_end is not None and previous_end <= previous_start:
            raise ValueError("The existing non-FREE period is invalid.")
        try:
            previous_upper = (
                None if previous_end is None else previous_end + duration
            )
        except OverflowError:
            raise ValueError("The existing grace window is not representable.") from None

        if (
            upper is not None and previous_start >= upper
            or previous_upper is not None and previous_upper <= lower
        ):
            raise ValueError("The returned non-FREE window does not overlap.")

        raise EntitlementWindowConflict(
            "Another non-FREE entitlement occupies the proposed usable window."
        )
