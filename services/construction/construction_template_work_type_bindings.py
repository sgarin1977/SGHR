"""Verify explicit work-type identities before publishing a template."""
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, tuple_

from database.models import (
    ConstructionMasterWorkType, ConstructionMasterWorkTypeVersion,
    ConstructionOrganizationWorkType, ConstructionOrganizationWorkTypeSetting,
    ConstructionOrganizationWorkTypeVersion,
)
from services.construction.construction_organization_template_definitions import ValidatedOrganizationTemplateDefinition
from services.construction.construction_starter_template_definitions import ValidatedStarterDefinition


class ConstructionTemplateWorkTypeBindingValidator:
    def __init__(self, *, session, now_provider=None):
        self.session = session
        self.now = now_provider or (lambda: datetime.now(timezone.utc))
        self.master = (ConstructionMasterWorkType.__table__, ConstructionMasterWorkTypeVersion.__table__)
        self.master_settings = ConstructionOrganizationWorkTypeSetting.__table__
        self.organization = (
            ConstructionOrganizationWorkType.__table__, ConstructionOrganizationWorkTypeVersion.__table__,
        )

    async def _matches(self, *, source, tenant_id, links, as_of, require_available):
        if source == "MASTER":
            root, version = self.master
            joined = root.join(version, version.c.master_work_type_id == root.c.id)
            scope = ()
        else:
            root, version = self.organization
            joined = root.join(
                version, (version.c.organization_work_type_id == root.c.id)
                & (version.c.tenant_id == root.c.tenant_id),
            )
            scope = (root.c.tenant_id == tenant_id,)

        available = ()
        if require_available:
            available = (root.c.active.is_(True),)
            if source == "MASTER":
                setting = self.master_settings.c
                disabled = select(setting.master_work_type_id).where(
                    setting.tenant_id == tenant_id,
                    setting.master_work_type_id == root.c.id,
                    setting.enabled.is_(False),
                ).correlate(root).exists()
                available += (~disabled,)
        published = (*scope, *available, version.c.status == "PUBLISHED", version.c.published_at <= as_of)
        current = {work_id for work_id, pinned in links if pinned is None}
        if current:
            query = select(root.c.id).select_from(joined).where(
                *published, root.c.id.in_(current),
            ).distinct()
            rows = await self.session.execute(query)
            if set(rows.scalars()) != current:
                return False

        pinned = {(work_id, version_id) for work_id, version_id in links if version_id is not None}
        if pinned:
            query = select(root.c.id, version.c.id).select_from(joined).where(
                *published, tuple_(root.c.id, version.c.id).in_(pinned),
            )
            rows = await self.session.execute(query)
            if {tuple(row) for row in rows} != pinned:
                return False
        return True

    async def validate_template_bindings(self, *, actor, definition):
        tenant_id = getattr(actor, "tenant_id", None)
        if not isinstance(tenant_id, UUID) or not isinstance(
            definition, (ValidatedOrganizationTemplateDefinition, ValidatedStarterDefinition),
        ):
            raise ValueError("Validated template and tenant context are required.")
        as_of = self.now()
        if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
            raise ValueError("An aware work-type lookup time is required.")

        bindings = {"MASTER": {}, "ORGANIZATION": {}}
        for section in definition.payload()["sections"]:
            for question in section["questions"]:
                source = question["work_type_source"]
                if source is None:
                    continue
                pinned = question["pinned_work_type_version_id"]
                key = (UUID(question["work_type_id"]), None if pinned is None else UUID(pinned))
                is_active = section["active"] and question["active"]
                bindings[source][key] = is_active or bindings[source].get(key, False)

        # Dormant questions preserve an exact reference. Active questions must
        # also point to work that is available for a new survey.
        for source, links in bindings.items():
            for require_available in (True, False):
                batch = {key for key, active in links.items() if active == require_available}
                if batch and not await self._matches(
                    source=source, tenant_id=tenant_id, links=batch, as_of=as_of,
                    require_available=require_available,
                ):
                    return False
        return True

# CON_039J_BINDING_AVAILABILITY_PARITY_V1
