"""Read all fixed-price calculation sources from one scoped SQL statement."""
from dataclasses import dataclass

from sqlalchemy import select

from database.models import (
    ConstructionPriceBook, ConstructionPricingProfile, ConstructionProject, ConstructionProjectPricingAdjustment,
    ConstructionWorkPrice,
)


@dataclass(frozen=True)
class ProjectFixedWorkSources:
    book: dict
    price: dict
    profile: dict
    adjustments: tuple[dict, ...]


def _values(row, table):
    return {column.key: row[column] for column in table.c}


class ConstructionProjectWorkPricingRepository:
    def __init__(self, session):
        self.session = session
        self.projects = ConstructionProject.__table__
        self.books = ConstructionPriceBook.__table__
        self.prices = ConstructionWorkPrice.__table__
        self.profiles = ConstructionPricingProfile.__table__
        self.adjustments = ConstructionProjectPricingAdjustment.__table__

    async def get_fixed_sources(self, *, tenant_id, project_id, work_item_id, profile_id, as_of):
        project, book, price = self.projects.c, self.books.c, self.prices.c
        profile, adjustment = self.profiles.c, self.adjustments.c
        statement = select(self.books, self.prices, self.profiles, self.adjustments).select_from(
            self.projects,
        ).join(
            self.books,
            (book.tenant_id == project.tenant_id) & (book.id == project.price_book_id),
        ).join(
            self.prices,
            (price.tenant_id == book.tenant_id) & (price.price_book_id == book.id)
            & (price.organization_work_item_id == work_item_id),
        ).join(
            self.profiles,
            (profile.tenant_id == project.tenant_id) & (profile.id == profile_id),
        ).outerjoin(
            self.adjustments,
            (adjustment.tenant_id == project.tenant_id) & (adjustment.project_id == project.id),
        ).where(
            project.tenant_id == tenant_id, project.id == project_id, project.deleted_at.is_(None),
            book.active.is_(True), book.valid_from <= as_of, book.valid_until >= as_of,
            book.currency == project.currency,
        ).order_by(adjustment.id)
        rows = (await self.session.execute(statement)).mappings().all()
        if not rows:
            return None

        first = rows[0]
        return ProjectFixedWorkSources(
            book=_values(first, self.books),
            price=_values(first, self.prices),
            profile=_values(first, self.profiles),
            adjustments=tuple(_values(row, self.adjustments) for row in rows if row[adjustment.id] is not None),
        )
