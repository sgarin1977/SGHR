"""Project price book selection and tenant-scoped conditional writes."""
from sqlalchemy import case, func, select, update

from database.models import ConstructionPriceBook, ConstructionProject

PROJECT_FIELDS = ("id", "tenant_id", "client_id", "status", "currency", "price_book_id", "row_version", "updated_at")


class ConstructionProjectPriceBookRepository:
    def __init__(self, session):
        self.session = session
        self.projects = ConstructionProject.__table__
        self.books = ConstructionPriceBook.__table__

    def _project_scope(self, tenant_id, project_id):
        project = self.projects.c
        return project.tenant_id == tenant_id, project.id == project_id, project.deleted_at.is_(None)

    def _project_fields(self):
        return tuple(self.projects.c[name] for name in PROJECT_FIELDS)

    async def get_project(self, *, tenant_id, project_id, lock=False):
        statement = select(*self._project_fields()).where(*self._project_scope(tenant_id, project_id))
        if lock:
            statement = statement.with_for_update()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def get_project_geography(self, *, tenant_id, project_id):
        project = self.projects.c
        statement = select(
            project.id, project.tenant_id, project.row_version, project.currency,
            project.country_code, project.region, project.city,
        ).where(*self._project_scope(tenant_id, project_id))
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def list_geographic_books(self, *, tenant_id, country_id, region, city_id, currency, as_of, limit):
        book = self.books.c
        country = (book.country_id == country_id) & book.city_id.is_(None)
        region_matches = book.region_name.is_(None)
        if region is not None:
            region_matches |= func.lower(func.trim(book.region_name)) == region
        location = country & region_matches
        if city_id is not None:
            location |= (book.city_id == city_id) & book.country_id.is_(None)
        rank = case((book.city_id.is_not(None), 0), (book.region_name.is_not(None), 1), else_=2)
        statement = select(
            book.id, book.name, book.currency, book.valid_from, book.valid_until, rank.label("rank"),
        ).where(
            book.tenant_id == tenant_id, book.active.is_(True), book.currency == currency,
            book.valid_from <= as_of, book.valid_until >= as_of, location,
        ).order_by(rank, book.id).limit(limit)
        return tuple(dict(row) for row in (await self.session.execute(statement)).mappings())

    async def get_book_for_selection(self, *, tenant_id, book_id):
        book = self.books.c
        statement = select(book.id, book.tenant_id, book.currency, book.active).where(
            book.tenant_id == tenant_id, book.id == book_id,
        ).with_for_update(read=True)
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def set_price_book(self, *, tenant_id, project_id, book_id, expected_row_version, as_of):
        statement = update(self.projects).where(
            *self._project_scope(tenant_id, project_id), self.projects.c.row_version == expected_row_version,
        ).values(
            price_book_id=book_id, row_version=self.projects.c.row_version + 1, updated_at=as_of,
        ).returning(*self._project_fields())
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None
