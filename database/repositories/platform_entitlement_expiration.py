"""Internal Platform expiration storage; caller owns the transaction."""
# CON_B011_ENTITLEMENT_EXPIRATION_BATCH_V1
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, false, or_, select, text, update

from database.models import Module, Suite, SuiteModule
from database.repositories.platform_module_entitlements import (
    PlatformModuleEntitlementRepository,
)


class EntitlementExpirationStorageError(Exception):
    pass


def instant(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None or value.utcoffset() is None
    ):
        raise ValueError("A timezone-aware expiration clock is required.")
    return value.astimezone(timezone.utc)


class PlatformEntitlementExpirationRepository(PlatformModuleEntitlementRepository):
    def __init__(self, session):
        super().__init__(session)
        self.modules = Module.__table__
        self.suites = Suite.__table__
        self.links = SuiteModule.__table__

    def _transaction(self):
        transaction = self.session.get_transaction()
        if (
            transaction is None or transaction.is_active is not True
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
        ):
            raise EntitlementExpirationStorageError(
                "An active outer expiration transaction is required."
            )
        return transaction

    async def require_runtime(self):
        transaction = self._transaction()
        if self.session.get_bind().dialect.name != "postgresql":
            raise EntitlementExpirationStorageError(
                "Expiration serialization requires PostgreSQL."
            )
        settings = (await self.session.execute(text(
            "SELECT current_user AS role_name, "
            "current_setting('transaction_read_only') AS read_only, "
            "current_setting('transaction_isolation') AS isolation"
        ))).mappings().one()
        if (
            self._transaction() is not transaction
            or settings["read_only"] != "off"
            or settings["isolation"] != "read committed"
            or type(settings["role_name"]) is not str
            or not settings["role_name"]
            or settings["role_name"] in (
                "anon", "authenticated", "service_role", "construction_api",
            )
        ):
            raise EntitlementExpirationStorageError(
                "An internal writable READ COMMITTED Platform connection is required."
            )
        return transaction

    def due_statement(self, *, as_of, grace_period_seconds, limit):
        as_of = instant(as_of)
        if (
            type(limit) is not int or not 1 <= limit <= 100
            or type(grace_period_seconds) is not int or grace_period_seconds < 0
        ):
            raise ValueError("Invalid expiration batch parameters.")
        duration = timedelta(seconds=grace_period_seconds)
        try:
            cutoff = as_of - duration
        except OverflowError:
            # No representable existing date can have completed this duration.
            cutoff = None

        t, m, s, link = self.table, self.modules, self.suites, self.links
        registered = select(m.c.id).select_from(
            m.join(link, link.c.module_id == m.c.id)
             .join(s, s.c.id == link.c.suite_id)
        ).where(
            m.c.id == t.c.module_id,
            m.c.code == "construction.core",
            s.c.code == "construction",
        ).correlate(t).exists()

        grace_due = false() if cutoff is None else and_(
            t.c.status == "GRACE_PERIOD",
            t.c.valid_until <= cutoff,
        )
        return select(*t.c).where(
            t.c.module_code == "CONSTRUCTION",
            registered,
            t.c.valid_until.is_not(None),
            t.c.valid_until <= as_of,
            or_(t.c.status.in_(("FREE", "ACTIVE")), grace_due),
        ).order_by(t.c.valid_until, t.c.id).limit(limit).with_for_update(
            of=t, skip_locked=True,
        ).execution_options(autoflush=False)

    async def claim_due(self, *, as_of, grace_period_seconds, limit):
        statement = self.due_statement(
            as_of=as_of, grace_period_seconds=grace_period_seconds, limit=limit,
        )
        transaction = await self.require_runtime()
        rows = (await self.session.execute(statement)).mappings().all()
        if self._transaction() is not transaction:
            raise EntitlementExpirationStorageError("Expiration transaction changed.")
        return rows

    async def transition(self, *, before, status, as_of):
        if status not in ("GRACE_PERIOD", "EXPIRED"):
            raise ValueError("Invalid expiration target status.")
        as_of = instant(as_of)
        transaction = await self.require_runtime()
        t = self.table
        result = await self.session.execute(
            update(t).where(
                t.c.id == before.id,
                t.c.tenant_id == before.tenant_id,
                t.c.module_id == before.module_id,
                t.c.module_code == "CONSTRUCTION",
                t.c.status == before.status,
                t.c.row_version == before.row_version,
                t.c.valid_until == before.valid_until,
                t.c.valid_until <= as_of,
            ).values(
                status=status,
                row_version=t.c.row_version + 1,
                updated_at=as_of,
            ).returning(*t.c).execution_options(
                autoflush=False, synchronize_session=False,
            )
        )
        if self._transaction() is not transaction:
            raise EntitlementExpirationStorageError("Expiration transaction changed.")
        return result.mappings().one_or_none()
