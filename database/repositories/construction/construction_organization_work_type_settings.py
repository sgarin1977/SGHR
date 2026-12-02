"""Tenant-filtered preferences for the shared master work-type catalog."""
from uuid import UUID

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert

from database.models import ConstructionOrganizationWorkTypeSetting


class ConstructionOrganizationWorkTypeSettingsRepository:
    def __init__(self, session):
        self.session = session
        self.table = ConstructionOrganizationWorkTypeSetting.__table__

    def _insert(self):
        return insert(self.table)

    def _columns(self):
        setting = self.table.c
        return (
            setting.tenant_id, setting.master_work_type_id, setting.enabled,
            setting.display_order, setting.preferred, setting.label_override, setting.row_version,
        )

    async def get_setting(self, *, tenant_id, work_type_id):
        setting = self.table.c
        query = select(setting.id, *self._columns()).where(
            setting.tenant_id == tenant_id, setting.master_work_type_id == work_type_id,
        ).with_for_update()
        row = (await self.session.execute(query.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def create_setting(self, *, tenant_id, work_type_id, setting_id, user_id, fields):
        setting = self.table.c
        query = self._insert().values(
            id=setting_id, tenant_id=tenant_id, master_work_type_id=work_type_id,
            created_by=user_id, **fields,
        ).on_conflict_do_nothing(
            index_elements=[setting.tenant_id, setting.master_work_type_id],
        ).returning(setting.id, *self._columns())
        row = (await self.session.execute(query.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def update_setting(self, *, tenant_id, work_type_id, expected_row_version, fields):
        setting = self.table.c
        now = func.now()
        query = update(self.table).where(
            setting.tenant_id == tenant_id, setting.master_work_type_id == work_type_id,
            setting.row_version == expected_row_version,
        ).values(
            **fields, row_version=setting.row_version + 1,
            updated_at=case((setting.updated_at > now, setting.updated_at), else_=now),
        ).returning(setting.id, *self._columns())
        row = (await self.session.execute(query.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def list_settings(self, *, tenant_id, work_type_ids):
        if (
            not isinstance(tenant_id, UUID) or not isinstance(work_type_ids, tuple)
            or len(work_type_ids) > 100
            or any(not isinstance(value, UUID) for value in work_type_ids)
            or len(set(work_type_ids)) != len(work_type_ids)
        ):
            raise ValueError("Catalog settings require one tenant and a bounded set of exact work-type IDs.")
        if not work_type_ids:
            return ()
        setting = self.table.c
        query = select(*self._columns()).where(
            setting.tenant_id == tenant_id, setting.master_work_type_id.in_(work_type_ids),
        ).order_by(setting.master_work_type_id)
        result = await self.session.execute(query.execution_options(autoflush=False))
        return tuple(dict(row) for row in result.mappings().all())
