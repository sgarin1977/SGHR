"""Canonical storage for the authorized Platform organization bootstrap.

No commit, usage debit, role-template change or schema mutation.
This path must use a Platform session, never a browser/Construction connection.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import select, text

from database.models import (
    ApiIdempotencyRecord, Language, Tenant, User, UserRoleMapping,
)
from database.repositories.construction import ConstructionAccessRepository


OPERATION = "platform.organization.bootstrap.construction"


@dataclass(frozen=True)
class BootstrapConstructionFreePool:
    id: UUID
    tenant_id: UUID
    module_id: UUID
    created_by_user_id: UUID
    quota_override: int
    status: str
    row_version: int
    created: bool


class PlatformOrganizationBootstrapRepository:
    def __init__(self, session):
        self.session = session

    async def require_runtime(self):
        if (
            self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or self.session.get_bind().dialect.name != "postgresql"
        ):
            raise RuntimeError("Bootstrap requires an outer PostgreSQL transaction.")
        result = await self.session.execute(text(
            "SELECT current_setting('transaction_read_only') AS read_only, "
            "current_setting('transaction_isolation') AS isolation"
        ))
        settings = result.mappings().one()
        if settings["read_only"] != "off" or settings["isolation"] != "read committed":
            raise RuntimeError("Bootstrap requires read-write READ COMMITTED.")

    async def lock_creator(self, *, user_id):
        if not isinstance(user_id, UUID):
            raise ValueError("A canonical creator UUID is required.")
        # All bootstrap requests of this creator serialize here. Under READ
        # COMMITTED the receipt query runs with a fresh snapshot after waiting.
        result = await self.session.execute(
            select(User.id).where(
                User.id == user_id, User.status == "active",
            ).with_for_update()
        )
        return result.scalar_one_or_none()

    async def has_active_creation_identity(self, *, user_id):
        if not isinstance(user_id, UUID):
            raise ValueError("A canonical creator UUID is required.")
        from sqlalchemy import func
        from database.models import UserAccount

        # Authentication and proof verification belong to Platform auth.
        # Here we recheck the current canonical user/account lifecycle.
        # Account presence alone is never accepted as authentication proof.
        account = (
            select(UserAccount.id)
            .where(
                UserAccount.user_id == User.id,
                UserAccount.status == "active",
                func.length(func.trim(UserAccount.platform_user_id)) > 0,
            )
            .correlate(User)
            .exists()
        )
        result = await self.session.execute(
            select(User.id).where(
                User.id == user_id, User.status == "active", account,
            ).execution_options(autoflush=False)
        )
        actual = result.scalar_one_or_none()
        if actual is None:
            return False
        if not isinstance(actual, UUID) or actual != user_id:
            raise RuntimeError("Creator identity projection differs.")
        return True

    async def list_creation_languages(self):
        result = await self.session.execute(
            select(Language.code).where(
                Language.is_active.is_(True),
            ).order_by(Language.code).execution_options(autoflush=False)
        )
        return list(result.scalars().all())

    async def find_receipt(self, *, user_id, key_hash, as_of):
        # Deliberately Platform-only: a new request has no tenant context yet.
        # Identity and this exact bootstrap operation constrain the lookup.
        result = await self.session.execute(
            select(ApiIdempotencyRecord).where(
                ApiIdempotencyRecord.principal_type == "user",
                ApiIdempotencyRecord.principal_id == user_id,
                ApiIdempotencyRecord.operation == OPERATION,
                ApiIdempotencyRecord.key_hash == key_hash,
                ApiIdempotencyRecord.expires_at > as_of,
            ).order_by(ApiIdempotencyRecord.id).limit(2)
            .execution_options(populate_existing=True).with_for_update()
        )
        rows = list(result.scalars().all())
        if len(rows) > 1:
            raise RuntimeError("Bootstrap receipt scope is ambiguous.")
        return rows[0] if rows else None

    async def require_language(self, *, language):
        result = await self.session.execute(
            select(Language.code).where(
                Language.code == language, Language.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none() == language

    async def create_tenant(self, *, tenant_id, name, language, currency, as_of):
        row = Tenant(
            id=tenant_id, name=name, slug="org-" + tenant_id.hex,
            default_language=language, default_currency=currency,
            status="active", extra_metadata={},
            created_at=as_of, updated_at=as_of,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def ensure_creator_membership(self, *, tenant_id, user_id, as_of):
        result = await self.session.execute(
            select(UserRoleMapping.id).where(
                UserRoleMapping.tenant_id == tenant_id,
                UserRoleMapping.user_id == user_id,
                UserRoleMapping.status == "active",
            ).order_by(UserRoleMapping.id).limit(1).with_for_update()
        )
        existing = result.scalar_one_or_none()
        if existing is not None:
            return existing
        access = ConstructionAccessRepository(self.session)
        if await access.has_active_platform_membership(
            tenant_id=tenant_id, user_id=user_id,
        ):
            return None
        row = UserRoleMapping(
            user_id=user_id, tenant_id=tenant_id, role="client",
            status="active", granted_by=user_id,
            granted_at=as_of.replace(tzinfo=None),
        )
        self.session.add(row)
        await self.session.flush()
        return row.id


    # CON_B003_INITIAL_CONSTRUCTION_FREE_POOL_REPOSITORY_V1
    async def ensure_initial_construction_free_pool(
        self, *, tenant_id, user_id, as_of,
    ):
        """Internal storage collaborator; caller owns authorization/audit/commit.

        The bootstrap already authenticated the creator, created membership,
        provisioned Suite/Core and created the first OWNER. This method is not
        a public grant operation. Existing free-pool lifecycle is never reset.
        """
        from database.models import (
            Module, Suite, SuiteModule, PlatformModuleEntitlement,
        )
        if (
            not isinstance(tenant_id, UUID) or not isinstance(user_id, UUID)
            or not isinstance(as_of, datetime)
            or as_of.tzinfo is None or as_of.utcoffset() is None
        ):
            raise ValueError("Canonical free-pool context is required.")
        as_of = as_of.astimezone(timezone.utc)
        await self.require_runtime()

        tenant = (await self.session.execute(
            select(Tenant.id).where(
                Tenant.id == tenant_id, Tenant.status == "active",
            ).with_for_update().execution_options(autoflush=False)
        )).scalar_one_or_none()
        if tenant != tenant_id:
            raise RuntimeError("Free-pool organization is unavailable.")

        module_id = (await self.session.execute(
            select(Module.id)
            .select_from(Suite)
            .join(SuiteModule, SuiteModule.suite_id == Suite.id)
            .join(Module, Module.id == SuiteModule.module_id)
            .where(
                Suite.code == "construction", Suite.status == "active",
                Module.code == "construction.core", Module.status == "active",
            )
            .with_for_update(read=True, of=(Suite, Module, SuiteModule))
            .execution_options(autoflush=False)
        )).scalar_one_or_none()
        if not isinstance(module_id, UUID):
            raise RuntimeError("Construction registry binding is unavailable.")

        rows = list((await self.session.execute(
            select(PlatformModuleEntitlement).where(
                PlatformModuleEntitlement.tenant_id == tenant_id,
                PlatformModuleEntitlement.module_code == "CONSTRUCTION",
                PlatformModuleEntitlement.source_type == "FREE",
            ).order_by(PlatformModuleEntitlement.id).limit(2)
            .with_for_update()
            .execution_options(populate_existing=True, autoflush=False)
        )).scalars().all())
        if len(rows) > 1:
            raise RuntimeError("Initial organization free pool is ambiguous.")

        created = not rows
        if rows:
            row = rows[0]
        else:
            row = PlatformModuleEntitlement(
                id=uuid4(), tenant_id=tenant_id, module_id=module_id,
                module_code="CONSTRUCTION", plan_id=None,
                status="FREE", source_type="FREE",
                valid_from=as_of, valid_until=None, quota_override=10,
                post_expiry_policy="REQUIRE_SUBSCRIPTION",
                created_by_user_id=user_id, reason=None, notes=None,
                row_version=1, created_at=as_of, updated_at=as_of,
            )
            self.session.add(row)
            await self.session.flush()

        if (
            not isinstance(row.id, UUID)
            or row.tenant_id != tenant_id or row.module_id != module_id
            or row.module_code != "CONSTRUCTION" or row.source_type != "FREE"
            or not isinstance(row.created_by_user_id, UUID)
            or type(row.quota_override) is not int or row.quota_override != 10
            or type(row.row_version) is not int
            or not 1 <= row.row_version <= 2**63 - 1
            or row.status not in (
                "FREE", "ACTIVE", "GRACE_PERIOD", "EXPIRED", "SUSPENDED", "CANCELLED",
            )
        ):
            raise RuntimeError("Initial free-pool storage context differs.")
        return BootstrapConstructionFreePool(
            row.id, row.tenant_id, row.module_id, row.created_by_user_id,
            row.quota_override, row.status, row.row_version, created,
        )
