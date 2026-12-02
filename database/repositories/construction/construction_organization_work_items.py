"""Tenant-scoped persistence for the organization work catalog."""
from sqlalchemy import insert, select, update

from database.models import ConstructionOrganizationWorkItem


class ConstructionTenantCatalogRepository:
    def __init__(self, session, *, table):
        self.session = session
        self.table = table

    def _item(self, tenant_id, item_id):
        return self.table.c.tenant_id == tenant_id, self.table.c.id == item_id

    async def get_item(self, *, tenant_id, item_id, for_update=False):
        statement = select(self.table).where(*self._item(tenant_id, item_id))
        if for_update:
            statement = statement.with_for_update()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def list_items(self, *, tenant_id, limit, after_id, for_update=False):
        statement = select(self.table).where(self.table.c.tenant_id == tenant_id)
        if after_id is not None:
            statement = statement.where(self.table.c.id > after_id)
        statement = statement.order_by(self.table.c.id).limit(limit)
        if for_update:
            statement = statement.with_for_update()
        rows = (await self.session.execute(statement)).mappings().all()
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


class ConstructionOrganizationWorkItemRepository(ConstructionTenantCatalogRepository):
    def __init__(self, session):
        super().__init__(session, table=ConstructionOrganizationWorkItem.__table__)
