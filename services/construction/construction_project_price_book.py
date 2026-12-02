"""Explicit CON-030A selection using the project's pricing authority."""
from dataclasses import dataclass
from datetime import date, datetime
import re
from uuid import UUID

from database.repositories.construction import ConstructionAccessRepository
from database.repositories.construction.construction_project_price_book import ConstructionProjectPriceBookRepository
from database.repositories.construction.construction_price_books import PriceBookReferenceRepository
from database.repositories.event import EventRepository
from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository
from services.construction.construction_audit import ConstructionAuditChange
from services.construction.construction_audit_client_correlation import construction_audit_client_details
from services.construction.construction_foundation import (
    ConstructionRowVersionConflictError, require_construction_project_mutable, require_expected_row_version,
)
from services.construction.construction_price_books import (
    EDIT, READ, ConstructionPriceBookAccess, PriceBookNotFoundError, PriceBookOperationError, PriceBookValidationError,
)
from services.construction.construction_projects import CONSTRUCTION_PROJECT_STATUS_TRANSITIONS

MAX_PROJECT_VERSION = 2**31 - 1


@dataclass(frozen=True)
class ProjectPriceBookSelection:
    id: UUID
    tenant_id: UUID
    client_id: UUID | None
    status: str
    currency: str | None
    price_book_id: UUID | None
    row_version: int
    updated_at: datetime


@dataclass(frozen=True)
class ProjectPriceBookChange:
    project: ProjectPriceBookSelection
    changed: bool


@dataclass(frozen=True)
class RecommendedPriceBook:
    id: UUID
    name: str
    currency: str
    valid_from: date
    valid_until: date
    geographic_match: str


@dataclass(frozen=True)
class ProjectPriceBookRecommendations:
    project_id: UUID
    row_version: int
    as_of: date
    items: tuple[RecommendedPriceBook, ...]


def _address_part(value):
    if not isinstance(value, str):
        return None
    return value.strip().lower() or None


def _selection(row, *, tenant_id, project_id):
    if row is None:
        raise PriceBookNotFoundError("Project is unavailable.")
    state = ProjectPriceBookSelection(**row)
    if (
        (state.id, state.tenant_id) != (project_id, tenant_id)
        or state.status not in CONSTRUCTION_PROJECT_STATUS_TRANSITIONS
        or any(value is not None and not isinstance(value, UUID) for value in (state.client_id, state.price_book_id))
        or type(state.row_version) is not int or not 1 <= state.row_version <= MAX_PROJECT_VERSION
        or not isinstance(state.updated_at, datetime) or state.updated_at.utcoffset() is None
    ):
        raise PriceBookOperationError("Stored project price book selection is invalid.")
    return state


class ConstructionProjectPriceBookService(ConstructionPriceBookAccess):
    def __init__(self, *, references=None, **options):
        super().__init__(**options)
        if references is not None and (
            getattr(references, "session", None) is None or references.session is self.session
        ):
            raise ValueError("Geographic references require a separate Platform session.")
        self.references = references

    async def recommend(self, *, actor, project_id, as_of, limit=20):
        if (
            not isinstance(project_id, UUID) or type(as_of) is not date
            or type(limit) is not int or not 1 <= limit <= 100
        ):
            raise PriceBookValidationError("Project price book recommendation request is invalid.")
        if self.references is None:
            raise PriceBookOperationError("Project price book reference reader is unavailable.")

        async with self._operation(actor, READ, project_id=project_id) as transaction:
            scope = dict(tenant_id=actor.tenant_id, project_id=project_id)
            location = await self.repository.get_project_geography(**scope)
            await self._authorize(actor, READ, transaction, project_id=project_id)
            if location is None:
                raise PriceBookNotFoundError("Project is unavailable.")
            version = location["row_version"]
            if (
                (location["id"], location["tenant_id"]) != (project_id, actor.tenant_id)
                or type(version) is not int or not 1 <= version <= MAX_PROJECT_VERSION
            ):
                raise PriceBookOperationError("Stored project location is invalid.")

            country = _address_part(location["country_code"])
            currency = location["currency"]
            if country is None or re.fullmatch(r"[a-z]{2}", country) is None or currency is None:
                return ProjectPriceBookRecommendations(project_id, version, as_of, ())

            country_id, city_id = await self.references.resolve_project_geography(
                country_code=country.upper(), city_name=_address_part(location["city"]),
            )
            await self._authorize(actor, READ, transaction, project_id=project_id)
            rows = ()
            if country_id is not None:
                rows = await self.repository.list_geographic_books(
                    tenant_id=actor.tenant_id, country_id=country_id, city_id=city_id,
                    region=_address_part(location["region"]), currency=currency, as_of=as_of, limit=limit,
                )
            if await self.repository.get_project_geography(**scope) != location:
                raise ConstructionRowVersionConflictError()
            await self._authorize(actor, READ, transaction, project_id=project_id)
            labels = ("CITY", "REGION", "COUNTRY")
            items = tuple(RecommendedPriceBook(
                id=row["id"], name=row["name"], currency=row["currency"],
                valid_from=row["valid_from"], valid_until=row["valid_until"], geographic_match=labels[row["rank"]],
            ) for row in rows)
            return ProjectPriceBookRecommendations(project_id, version, as_of, items)

    async def get_selection(self, *, actor, project_id):
        if not isinstance(project_id, UUID):
            raise PriceBookValidationError("Project UUID is required.")
        async with self._operation(actor, READ, project_id=project_id) as transaction:
            row = await self.repository.get_project(tenant_id=actor.tenant_id, project_id=project_id)
            await self._authorize(actor, READ, transaction, project_id=project_id)
            return _selection(row, tenant_id=actor.tenant_id, project_id=project_id)

    async def select_price_book(
        self, *, actor, project_id, price_book_id, expected_row_version, trace_id=None, manage_transaction=True,
    ):
        if (
            not isinstance(project_id, UUID) or not isinstance(price_book_id, UUID)
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= MAX_PROJECT_VERSION
            or type(manage_transaction) is not bool
        ):
            raise PriceBookValidationError("Project price book selection is invalid.")
        async with self._operation(actor, EDIT, project_id=project_id) as transaction:
            scope = dict(tenant_id=actor.tenant_id, project_id=project_id)
            row = await self.repository.get_project(**scope, lock=True)
            await self._authorize(actor, EDIT, transaction, project_id=project_id)
            current = _selection(row, **scope)
            require_construction_project_mutable(project_status=current.status)
            require_expected_row_version(actual_row_version=current.row_version, expected_row_version=expected_row_version)

            if current.price_book_id == price_book_id:
                if manage_transaction:
                    await self.session.commit()
                return ProjectPriceBookChange(current, False)
            if current.row_version == MAX_PROJECT_VERSION:
                raise PriceBookValidationError("Project row version is exhausted.")

            book = await self.repository.get_book_for_selection(tenant_id=actor.tenant_id, book_id=price_book_id)
            await self._authorize(actor, EDIT, transaction, project_id=project_id)
            if book is None or (book["id"], book["tenant_id"]) != (price_book_id, actor.tenant_id):
                raise PriceBookNotFoundError("Price book is unavailable.")
            if book["active"] is not True:
                raise PriceBookValidationError("An active price book is required.")
            if current.currency is not None and book["currency"] != current.currency:
                raise PriceBookValidationError("Price book currency differs from the project currency.")

            row = await self.repository.set_price_book(
                **scope, book_id=price_book_id, expected_row_version=expected_row_version,
                as_of=max(self._now(), current.updated_at),
            )
            if row is None:
                raise ConstructionRowVersionConflictError()
            state = _selection(row, **scope)
            if state.price_book_id != price_book_id or state.row_version != current.row_version + 1:
                raise PriceBookOperationError("Saved project price book selection differs.")

            await self.audit.record_operation(
                actor=actor, event_type="construction_project_updated", entity_type="construction_project",
                entity_id=project_id, operation="update", trace_id=trace_id,
                changes=(ConstructionAuditChange(
                    "price_book_id", str(current.price_book_id) if current.price_book_id is not None else None,
                    str(price_book_id),
                ),),
                details=construction_audit_client_details(
                    tenant_id=actor.tenant_id, entity_type="construction_project", entity=state,
                ),
            )
            await self._authorize(actor, EDIT, transaction, project_id=project_id)
            if manage_transaction:
                await self.session.commit()
            return ProjectPriceBookChange(state, True)


def build_project_price_book_service(*, session, platform_session=None, now_provider=None):
    return ConstructionProjectPriceBookService(
        session=session, repository=ConstructionProjectPriceBookRepository(session),
        references=PriceBookReferenceRepository(platform_session) if platform_session is not None else None,
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), now_provider=now_provider,
    )
