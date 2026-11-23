"""Fresh existing Platform super-admin policy for subscription administration."""
# CON_B007_PLATFORM_SUBSCRIPTION_ADMIN_POLICY_V1
from dataclasses import dataclass, field
from uuid import UUID

from database.repositories.platform_subscription_admin import (
    PlatformSubscriptionAdminRepository, PlatformSubscriptionAdminLock,
)
from services.api_identity import ApiActorContext, ApiIdentityAccessError


class SubscriptionAdminDenied(Exception):
    pass


class SubscriptionAdminOperationError(Exception):
    pass


@dataclass(frozen=True)
class PlatformSubscriptionAdminAuthority:
    user_id: UUID
    session_tenant_id: UUID
    role_ids: tuple[UUID, ...]
    transaction: object = field(repr=False, compare=False)


class PlatformSubscriptionAdminPolicy:
    def __init__(self, *, session, repository, identity):
        if (
            session is None
            or any(getattr(port, "session", None) is not session
                   for port in (repository, identity))
            or not callable(getattr(repository, "lock_administrator", None))
            or not callable(getattr(identity, "require_actor", None))
        ):
            raise ValueError("Shared-session Platform administrator collaborators required.")
        self.session, self.repository, self.identity = session, repository, identity

    def _same(self, transaction):
        if (
            transaction is None or transaction.is_active is not True
            or self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or any(bool(getattr(self.session, name)) for name in (
                "new", "dirty", "deleted",
            ))
        ):
            raise SubscriptionAdminOperationError(
                "An unchanged, flushed outer transaction is required."
            )

    async def _fresh(self, actor, transaction):
        self.session.expire_all()
        fresh = await self.identity.require_actor(
            user_id=actor.user_id, tenant_id=actor.tenant_id,
        )
        self._same(transaction)
        if (
            not isinstance(fresh, ApiActorContext) or fresh.status != "active"
            or (fresh.user_id, fresh.tenant_id) != (actor.user_id, actor.tenant_id)
            or not isinstance(fresh.roles, tuple)
            or "super_admin" not in fresh.roles
        ):
            raise SubscriptionAdminDenied(
                "Current Platform administrator authority is required."
            )
        return fresh

    async def require_actor(self, *, actor):
        """Session tenant selects existing role evidence, not the managed tenant.

        The caller keeps this same transaction until its final commit/rollback.
        A returned authority is not reusable in another transaction.
        """
        transaction = self.session.get_transaction()
        self._same(transaction)
        try:
            if (
                not isinstance(actor, ApiActorContext) or actor.status != "active"
                or any(not isinstance(value, UUID) for value in (
                    actor.user_id, actor.tenant_id,
                ))
            ):
                raise SubscriptionAdminDenied("Platform administrator is unavailable.")
            with self.session.no_autoflush:
                fresh = await self._fresh(actor, transaction)
                locked = await self.repository.lock_administrator(
                    user_id=fresh.user_id,
                    session_tenant_id=fresh.tenant_id,
                )
                self._same(transaction)
                if locked is None:
                    raise SubscriptionAdminDenied(
                        "Current Platform administrator authority is required."
                    )
                if (
                    not isinstance(locked, PlatformSubscriptionAdminLock)
                    or (locked.user_id, locked.session_tenant_id) != (
                        actor.user_id, actor.tenant_id,
                    )
                    or locked.transaction is not transaction
                    or not isinstance(locked.role_ids, tuple)
                    or not locked.role_ids
                    or any(not isinstance(value, UUID) for value in locked.role_ids)
                    or len(set(locked.role_ids)) != len(locked.role_ids)
                ):
                    raise SubscriptionAdminOperationError(
                        "Administrator serialization context differs."
                    )
                await self._fresh(actor, transaction)
                self._same(transaction)
                return PlatformSubscriptionAdminAuthority(
                    locked.user_id, locked.session_tenant_id,
                    locked.role_ids, transaction,
                )
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise SubscriptionAdminOperationError(
                    "Administrator transaction rollback failed."
                ) from None
            if isinstance(error, ApiIdentityAccessError):
                raise SubscriptionAdminDenied(
                    "Current Platform administrator identity is unavailable."
                ) from None
            if not isinstance(error, Exception) or isinstance(error, (
                SubscriptionAdminDenied, SubscriptionAdminOperationError,
            )):
                raise
            raise SubscriptionAdminOperationError(
                "Platform administrator verification failed."
            ) from None


def build_platform_subscription_admin_policy(session):
    from services.api_identity import ApiIdentityService
    return PlatformSubscriptionAdminPolicy(
        session=session,
        repository=PlatformSubscriptionAdminRepository(session),
        identity=ApiIdentityService(session),
    )



class BankTransferPlanAuthorizer:
    """Authorize reads of the shared plan catalog for bank-transfer confirmation."""

    def __init__(self, policy):
        self.policy = policy
        self.session = policy.session

    async def require_catalog_read(self, *, actor, module_code):
        if module_code != "CONSTRUCTION":
            return False
        try:
            await self.policy.require_actor(actor=actor)
        except SubscriptionAdminDenied:
            return False
        return True


def build_bank_transfer_plan_catalog(session):
    from services.platform_subscription_plans import build_platform_subscription_plan_catalog

    return build_platform_subscription_plan_catalog(
        session,
        authorizer=BankTransferPlanAuthorizer(build_platform_subscription_admin_policy(session)),
    )
