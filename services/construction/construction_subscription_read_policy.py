"""Construction adapter for the shared Platform subscription catalog.

The catalog service must supply fresh Platform identity and membership.
Construction authority is resolved from canonical grants after the explicit
permission query. No JWT permission, shared role template or global role
substitutes for a current tenant assignment.
"""
from datetime import datetime, timezone
from uuid import UUID

from database.repositories.platform_organization_permissions import (
    PlatformOrganizationPermissionRepository,
    SUBSCRIPTION_READ_PERMISSION,
    validate_permission_grant,
)
from services.api_identity import ApiActorContext
from services.construction.construction_permissions import (
    CONSTRUCTION_ROLE_PERMISSIONS,
    ConstructionAccessContext,
    ConstructionGrantContext,
    ConstructionPermissionDeniedError,
    ConstructionScopeDeniedError,
    require_construction_role_scope,
)


def _active_actor(actor):
    return (
        isinstance(actor, ApiActorContext)
        and actor.status == "active"
        and isinstance(actor.user_id, UUID)
        and isinstance(actor.tenant_id, UUID)
    )


def _tenant_roles(actor, context):
    if (
        not _active_actor(actor)
        or not isinstance(context, ConstructionAccessContext)
        or (context.user_id, context.tenant_id) != (actor.user_id, actor.tenant_id)
        or any(not isinstance(value, tuple) for value in (
            context.roles, context.permissions, context.grants,
        ))
    ):
        return None
    roles, tenant_roles = set(), set()
    for grant in context.grants:
        if (
            not isinstance(grant, ConstructionGrantContext)
            or type(grant.role) is not str
            or type(grant.scope_type) is not str
            or not isinstance(grant.scope_id, UUID)
            or grant.scope_type == "tenant" and grant.scope_id != actor.tenant_id
        ):
            return None
        try:
            require_construction_role_scope(
                role=grant.role, scope_type=grant.scope_type,
            )
        except (ConstructionPermissionDeniedError, ConstructionScopeDeniedError):
            return None
        roles.add(grant.role)
        if grant.scope_type == "tenant":
            tenant_roles.add(grant.role)
    expected = tuple(sorted(set().union(*(
        CONSTRUCTION_ROLE_PERMISSIONS[role] for role in roles
    ))))
    if context.roles != tuple(sorted(roles)) or context.permissions != expected:
        return None
    return frozenset(tenant_roles)


def resolve_subscription_read_permissions(
    *, actor, construction_access_context, permission_grants, as_of,
):
    """Pure policy; its caller supplies fresh identity, membership and grants."""
    empty = frozenset()
    tenant_roles = _tenant_roles(actor, construction_access_context)
    if (
        tenant_roles is None
        or not isinstance(permission_grants, tuple)
        or not isinstance(as_of, datetime)
        or as_of.tzinfo is None or as_of.utcoffset() is None
    ):
        return empty
    identifiers = set()
    active_read = 0
    for row in permission_grants:
        try:
            validate_permission_grant(row)
        except ValueError:
            return empty
        if (
            row.tenant_id != actor.tenant_id or row.user_id != actor.user_id
            or row.id in identifiers or row.granted_at > as_of
        ):
            return empty
        identifiers.add(row.id)
        if row.permission_code == SUBSCRIPTION_READ_PERMISSION and row.status == "active":
            active_read += 1
    if active_read > 1:
        return empty
    if "OWNER" in tenant_roles or "ADMIN" in tenant_roles and active_read == 1:
        return frozenset({SUBSCRIPTION_READ_PERMISSION})
    return empty


class ConstructionSubscriptionReadAuthorizer:
    """Server-only adapter; use through the fresh-identity catalog service."""

    def __init__(
        self, *, session, access_resolver, permission_repository, now_provider=None,
    ):
        if (
            session is None
            or getattr(permission_repository, "session", None) is not session
            or getattr(getattr(access_resolver, "repository", None), "session", None) is not session
            or not callable(getattr(access_resolver, "resolve", None))
            or not callable(getattr(permission_repository, "list_for_user_permission", None))
        ):
            raise ValueError("Subscription authorization requires one transaction session.")
        if now_provider is not None and not callable(now_provider):
            raise ValueError("Subscription authorization clock is invalid.")
        self.session = session
        self.access_resolver = access_resolver
        self.permission_repository = permission_repository
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    async def require_catalog_read(self, *, actor, module_code):
        if (
            module_code != "CONSTRUCTION" or not _active_actor(actor)
            or self.session.in_transaction() is not True
        ):
            return False
        with self.session.no_autoflush:
            rows = await self.permission_repository.list_for_user_permission(
                tenant_id=actor.tenant_id,
                user_id=actor.user_id,
                permission_code=SUBSCRIPTION_READ_PERMISSION,
            )
            # The shared resolver checks grant expiration again after its query.
            context = await self.access_resolver.resolve(actor=actor)
            codes = resolve_subscription_read_permissions(
                actor=actor,
                construction_access_context=context,
                permission_grants=rows,
                as_of=self.now_provider(),
            )
        return SUBSCRIPTION_READ_PERMISSION in codes


def build_construction_subscription_plan_catalog(session):
    """Compose internal reads; no HTTP activation or permission issuance."""
    from services.construction.construction_grants import (
        build_construction_access_context_resolver,
    )
    from services.platform_subscription_plans import (
        build_platform_subscription_plan_catalog,
    )
    authorizer = ConstructionSubscriptionReadAuthorizer(
        session=session,
        access_resolver=build_construction_access_context_resolver(session),
        permission_repository=PlatformOrganizationPermissionRepository(session),
    )
    return build_platform_subscription_plan_catalog(session, authorizer=authorizer)


# CON_B002_CONSTRUCTION_ENTITLEMENT_READ_FACTORY_V1
def build_construction_module_entitlement_reader(session):
    from database.repositories.platform_organization_permissions import (
        PlatformOrganizationPermissionRepository,
    )
    from services.construction.construction_grants import (
        build_construction_access_context_resolver,
    )
    from services.platform_module_entitlements import (
        PlatformModuleBinding, build_platform_module_entitlement_reader,
    )
    authorizer = ConstructionSubscriptionReadAuthorizer(
        session=session,
        access_resolver=build_construction_access_context_resolver(session),
        permission_repository=PlatformOrganizationPermissionRepository(session),
    )
    return build_platform_module_entitlement_reader(
        session,
        binding=PlatformModuleBinding(
            module_code="CONSTRUCTION",
            suite_code="construction",
            registry_module_code="construction.core",
        ),
        authorizer=authorizer,
    )
