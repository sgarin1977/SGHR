"""Persistence for one sales price per book and organization work item."""
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from database.models import ConstructionOrganizationWorkItem, ConstructionPriceBook, ConstructionWorkPrice
from database.repositories.construction.construction_organization_work_items import ConstructionTenantCatalogRepository


class ConstructionWorkPriceRepository(ConstructionTenantCatalogRepository):
    def __init__(self, session):
        super().__init__(session, table=ConstructionWorkPrice.__table__)
        self.books = ConstructionPriceBook.__table__
        self.work_items = ConstructionOrganizationWorkItem.__table__

    async def get_import_book(self, *, tenant_id, book_id, lock=False):
        books = self.books.c
        statement = select(self.books).where(books.tenant_id == tenant_id, books.id == book_id)
        if lock:
            statement = statement.with_for_update(read=True)
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def load_import_batch(self, *, tenant_id, book_id, work_item_ids, lock=False):
        items = self.work_items.c
        item_statement = select(self.work_items).where(
            items.tenant_id == tenant_id, items.id.in_(work_item_ids),
        ).order_by(items.id)
        prices = self.table.c
        price_statement = select(self.table).where(
            prices.tenant_id == tenant_id, prices.price_book_id == book_id,
            prices.organization_work_item_id.in_(work_item_ids),
        ).order_by(prices.organization_work_item_id)
        if lock:
            item_statement = item_statement.with_for_update(read=True)
            price_statement = price_statement.with_for_update()
        item_rows = (await self.session.execute(item_statement)).mappings().all()
        price_rows = (await self.session.execute(price_statement)).mappings().all()
        return tuple(dict(row) for row in item_rows), tuple(dict(row) for row in price_rows)

    async def book_currency(self, *, tenant_id, book_id, lock=False):
        books = self.books.c
        statement = select(books.currency).where(books.tenant_id == tenant_id, books.id == book_id)
        if lock:
            statement = statement.with_for_update(read=True)
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def has_work_item(self, *, tenant_id, work_item_id):
        items = self.work_items.c
        statement = select(items.id).where(items.tenant_id == tenant_id, items.id == work_item_id)
        return (await self.session.execute(statement)).scalar_one_or_none() == work_item_id

    async def list_prices(self, *, tenant_id, book_id, limit, after_id):
        prices = self.table.c
        statement = select(self.table).where(prices.tenant_id == tenant_id, prices.price_book_id == book_id)
        if after_id is not None:
            statement = statement.where(prices.id > after_id)
        rows = (await self.session.execute(statement.order_by(prices.id).limit(limit))).mappings().all()
        return tuple(dict(row) for row in rows)

    def _insert(self):
        return insert(self.table)

    async def create_price(self, *, tenant_id, price_id, book_id, work_item_id, amount, created_by, cost_fields=None):
        prices = self.table.c
        statement = self._insert().values(
            id=price_id, tenant_id=tenant_id, price_book_id=book_id, organization_work_item_id=work_item_id,
            base_sell_price=amount, created_by=created_by, **(cost_fields or {}),
        ).on_conflict_do_nothing(
            index_elements=[prices.tenant_id, prices.price_book_id, prices.organization_work_item_id],
        ).returning(*prices)
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None
