"""Tenant-scoped persistence for the organization work catalog."""
from sqlalchemy import insert, select, update

from database.models import ConstructionOrganizationWorkItem


class ConstructionOrganizationWorkItemRepository:
    def __init__(self, session):
        self.session = session
        self.table = ConstructionOrganizationWorkItem.__table__

    def _item(self, tenant_id, item_id):
        return self.table.c.tenant_id == tenant_id, self.table.c.id == item_id

    async def get_item(self, *, tenant_id, item_id, for_update=False):
        statement = select(self.table).where(*self._item(tenant_id, item_id))
        if for_update:
            statement = statement.with_for_update()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def list_items(self, *, tenant_id, limit, after_id):
        statement = select(self.table).where(self.table.c.tenant_id == tenant_id)
        if after_id is not None:
            statement = statement.where(self.table.c.id > after_id)
        rows = (await self.session.execute(
            statement.order_by(self.table.c.id).limit(limit)
        )).mappings().all()
        return tuple(dict(row) for row in rows)

    async def create_item(self, *, tenant_id, item_id, created_by, fields):
        row = (await self.session.execute(insert(self.table).values(
            id=item_id, tenant_id=tenant_id, created_by=created_by, **fields,
        ).returning(*self.table.c))).mappings().one()
        return dict(row)

    async def update_item(self, *, tenant_id, item_id, expected_row_version, fields, as_of):
        row = (await self.session.execute(update(self.table).where(
            *self._item(tenant_id, item_id),
            self.table.c.row_version == expected_row_version,
        ).values(
            **fields, row_version=self.table.c.row_version + 1, updated_at=as_of,
        ).returning(*self.table.c))).mappings().one_or_none()
        return dict(row) if row is not None else None
