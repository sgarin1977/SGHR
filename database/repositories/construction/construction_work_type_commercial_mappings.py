"""Read active commercial mapping candidates for an exact work-type version."""
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import insert, or_, select, update

from database.models import (
    ConstructionMasterWorkTypeVersion,
    ConstructionOrganizationWorkItem,
    ConstructionOrganizationWorkTypeVersion,
    ConstructionWorkTypeCommercialMapping,
)


class ConstructionWorkTypeCommercialMappingRepository:
    def __init__(self, session):
        self.session = session
        self.table = ConstructionWorkTypeCommercialMapping.__table__
        self.work_items = ConstructionOrganizationWorkItem.__table__
        self.master_versions = ConstructionMasterWorkTypeVersion.__table__
        self.organization_versions = ConstructionOrganizationWorkTypeVersion.__table__

    def _published_version(self, *, tenant_id, work_type_source, work_type_version_id, as_of):
        if work_type_source == "MASTER":
            version = self.master_versions.c
            scope = ()
        else:
            version = self.organization_versions.c
            scope = (version.tenant_id == tenant_id,)
        return select(version.id).where(
            *scope, version.id == work_type_version_id,
            version.status == "PUBLISHED", version.published_at <= as_of,
        ).exists()

    def _columns(self):
        mapping = self.table.c
        return (
            mapping.id, mapping.tenant_id, mapping.work_type_source, mapping.work_type_version_id,
            mapping.technology_card_version_id, mapping.organization_work_item_id,
            mapping.valid_from, mapping.valid_until, mapping.active, mapping.row_version,
        )

    async def base_references_available(
        self, *, tenant_id, work_type_source, work_type_version_id, organization_work_item_id, as_of,
    ):
        published = self._published_version(
            tenant_id=tenant_id, work_type_source=work_type_source,
            work_type_version_id=work_type_version_id, as_of=as_of,
        )
        item = self.work_items.c
        active_item = select(item.id).where(
            item.tenant_id == tenant_id, item.id == organization_work_item_id, item.active.is_(True),
        ).exists()
        return (await self.session.execute(
            select(published & active_item).execution_options(autoflush=False),
        )).scalar_one()

    async def has_overlapping_base(
        self, *, tenant_id, work_type_source, work_type_version_id, valid_from, valid_until, exclude_id=None,
    ):
        mapping = self.table.c
        candidate = select(mapping.id).where(
            mapping.tenant_id == tenant_id, mapping.work_type_source == work_type_source,
            mapping.work_type_version_id == work_type_version_id,
            mapping.technology_card_version_id.is_(None), mapping.active.is_(True),
        )
        if exclude_id is not None:
            candidate = candidate.where(mapping.id != exclude_id)
        if valid_from is not None:
            candidate = candidate.where(or_(mapping.valid_until.is_(None), mapping.valid_until > valid_from))
        if valid_until is not None:
            candidate = candidate.where(or_(mapping.valid_from.is_(None), mapping.valid_from < valid_until))
        return (await self.session.execute(
            select(candidate.exists()).execution_options(autoflush=False),
        )).scalar_one()

    def _base(self, tenant_id, mapping_id):
        mapping = self.table.c
        return (
            mapping.tenant_id == tenant_id, mapping.id == mapping_id,
            mapping.technology_card_version_id.is_(None),
        )

    async def list_base(self, *, tenant_id, work_type_source, work_type_version_id, after_id, limit):
        mapping = self.table.c
        statement = select(*self._columns()).where(
            mapping.tenant_id == tenant_id, mapping.technology_card_version_id.is_(None),
        )
        if work_type_source is not None:
            statement = statement.where(
                mapping.work_type_source == work_type_source, mapping.work_type_version_id == work_type_version_id,
            )
        if after_id is not None:
            statement = statement.where(mapping.id > after_id)
        rows = (await self.session.execute(
            statement.order_by(mapping.id).limit(limit).execution_options(autoflush=False),
        )).mappings().all()
        return tuple(dict(row) for row in rows)

    async def get_base(self, *, tenant_id, mapping_id):
        statement = select(*self._columns()).where(*self._base(tenant_id, mapping_id))
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def get_base_for_update(self, *, tenant_id, mapping_id):
        statement = select(*self._columns()).where(*self._base(tenant_id, mapping_id)).with_for_update()
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def update_base(self, *, tenant_id, mapping_id, expected_row_version, fields):
        mapping = self.table.c
        statement = update(self.table).where(
            *self._base(tenant_id, mapping_id), mapping.row_version == expected_row_version,
        ).values(**fields, row_version=mapping.row_version + 1).returning(*self._columns())
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def create_base(self, *, tenant_id, mapping_id, definition):
        statement = insert(self.table).values(
            tenant_id=tenant_id, id=mapping_id, technology_card_version_id=None, row_version=1, **definition,
        ).returning(*self._columns())
        return dict((await self.session.execute(statement.execution_options(autoflush=False))).mappings().one())

    async def list_resolution_candidates(
        self, *, tenant_id, work_type_source, work_type_version_id,
        technology_card_version_id, as_of,
    ):
        if (
            not isinstance(tenant_id, UUID) or not isinstance(work_type_version_id, UUID)
            or work_type_source not in ("MASTER", "ORGANIZATION")
            or technology_card_version_id is not None and not isinstance(technology_card_version_id, UUID)
            or not isinstance(as_of, datetime) or as_of.utcoffset() is None
        ):
            raise ValueError("An exact tenant, version and aware observation time are required.")
        instant = as_of.astimezone(timezone.utc)

        mapping, item = self.table.c, self.work_items.c
        published = self._published_version(
            tenant_id=tenant_id, work_type_source=work_type_source,
            work_type_version_id=work_type_version_id, as_of=instant,
        )

        technology = mapping.technology_card_version_id.is_(None)
        if technology_card_version_id is not None:
            technology = or_(technology, mapping.technology_card_version_id == technology_card_version_id)
        statement = select(*self._columns()).select_from(self.table.join(
            self.work_items,
            (item.id == mapping.organization_work_item_id) & (item.tenant_id == mapping.tenant_id),
        )).where(
            published, mapping.tenant_id == tenant_id,
            mapping.work_type_source == work_type_source, mapping.work_type_version_id == work_type_version_id,
            mapping.active.is_(True), item.active.is_(True), technology,
            or_(mapping.valid_from.is_(None), mapping.valid_from <= instant),
            or_(mapping.valid_until.is_(None), mapping.valid_until > instant),
        ).order_by(mapping.technology_card_version_id.is_not(None).desc(), mapping.id).limit(2)
        rows = await self.session.execute(statement.execution_options(autoflush=False))
        return tuple(dict(row) for row in rows.mappings())

# CON_039H_BASE_MAPPING_ADMIN_READ_V1
