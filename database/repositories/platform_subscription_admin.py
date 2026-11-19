"""Canonical Platform administrator locks; no access assignment or commit."""
# CON_B007_PLATFORM_SUBSCRIPTION_ADMIN_POLICY_V1
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select, text

from database.models import User, UserRoleMapping


class SubscriptionAdminStorageError(Exception):
    pass


@dataclass(frozen=True)
class PlatformSubscriptionAdminLock:
    user_id: UUID
    session_tenant_id: UUID
    role_ids: tuple[UUID, ...]
    transaction: object = field(repr=False, compare=False)


class PlatformSubscriptionAdminRepository:
    def __init__(self, session):
        self.session = session
        self.users = User.__table__
        self.roles = UserRoleMapping.__table__

    def _transaction(self):
        transaction = self.session.get_transaction()
        if (
            transaction is None or transaction.is_active is not True
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
        ):
            raise SubscriptionAdminStorageError(
                "An active outer administrator transaction is required."
            )
        return transaction

    async def require_runtime(self):
        transaction = self._transaction()
        if self.session.get_bind().dialect.name != "postgresql":
            raise SubscriptionAdminStorageError(
                "Administrator serialization requires PostgreSQL."
            )
        result = await self.session.execute(text(
            "SELECT current_setting('transaction_read_only') AS read_only, "
            "current_setting('transaction_isolation') AS isolation"
        ))
        settings = result.mappings().one()
        if (
            settings["read_only"] != "off"
            or settings["isolation"] != "read committed"
            or self._transaction() is not transaction
        ):
            raise SubscriptionAdminStorageError(
                "Administrator serialization requires read-write READ COMMITTED."
            )
        return transaction

    async def lock_administrator(self, *, user_id, session_tenant_id):
        if any(not isinstance(value, UUID) for value in (
            user_id, session_tenant_id,
        )):
            raise ValueError("Canonical administrator context is required.")
        transaction = await self.require_runtime()
        u, r = self.users, self.roles
        result = await self.session.execute(
            select(u.c.id).where(
                u.c.id == user_id,
                u.c.status == "active",
            ).with_for_update(read=True)
            .execution_options(autoflush=False)
        )
        if self._transaction() is not transaction:
            raise SubscriptionAdminStorageError("Administrator transaction changed.")
        if result.scalar_one_or_none() != user_id:
            return None

        result = await self.session.execute(
            select(r.c.id).where(
                r.c.user_id == user_id,
                r.c.tenant_id == session_tenant_id,
                r.c.role == "super_admin",
                r.c.status == "active",
            ).order_by(r.c.id).with_for_update(read=True)
            .execution_options(autoflush=False)
        )
        if self._transaction() is not transaction:
            raise SubscriptionAdminStorageError("Administrator transaction changed.")
        identifiers = tuple(result.scalars().all())
        if not identifiers:
            return None
        if (
            any(not isinstance(value, UUID) for value in identifiers)
            or len(set(identifiers)) != len(identifiers)
        ):
            raise SubscriptionAdminStorageError("Administrator role evidence differs.")
        return PlatformSubscriptionAdminLock(
            user_id, session_tenant_id, identifiers, transaction,
        )
