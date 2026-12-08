"""Authorized price-book management for CON-024."""
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from services.construction.construction_audit import ConstructionAuditChange, ConstructionAuditLogger
from services.construction.construction_foundation import (
    ConstructionProjectTerminalError, ConstructionRowVersionConflictError, require_expected_row_version,
)
from services.construction.construction_grants import ConstructionAccessContextResolver
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)

MAX_VERSION = 2**63 - 1
READ = "construction.pricing.read"
EDIT = "construction.pricing.edit"
COST_EDIT = "construction.costs.edit"


class PriceBookValidationError(ValueError):
    pass


class PriceBookNotFoundError(LookupError):
    pass


class PriceBookOperationError(RuntimeError):
    pass


class PriceBookDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    country_id: UUID | None = None
    region_name: str | None = None
    city_id: UUID | None = None
    valid_from: date
    valid_until: date
    active: bool

    @field_validator("name", "region_name")
    @classmethod
    def explicit_text(cls, value):
        if value is not None and (not value.strip() or "\x00" in value):
            raise ValueError("Use a nonempty name.")
        return value

    @model_validator(mode="after")
    def scope_and_dates(self):
        if not (
            (self.country_id is not None and self.city_id is None)
            or (self.city_id is not None and self.country_id is None and self.region_name is None)
        ):
            raise ValueError("Use a country, a region within a country, or a city.")
        if self.valid_until < self.valid_from:
            raise ValueError("Validity end precedes its start.")
        return self


class PriceBookGeography(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    country_id: UUID
    country_name: str = Field(min_length=1)
    city_id: UUID | None = None
    city_name: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def coherent(self):
        if (self.city_id is None) != (self.city_name is None):
            raise ValueError("City identity and name must be paired.")
        if not self.country_name.strip() or self.city_name is not None and not self.city_name.strip():
            raise ValueError("Place names must be nonempty.")
        return self

    def matches(self, book):
        if book.city_id is not None:
            return self.city_id == book.city_id
        return self.city_id is None and self.country_id == book.country_id


class PriceBookPlaceOption(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: UUID
    name: str = Field(min_length=1)

    @model_validator(mode="after")
    def coherent(self):
        if not self.id.int or not self.name.strip():
            raise ValueError("Invalid price book place option.")
        return self


class PriceBookState(PriceBookDefinition):
    id: UUID
    tenant_id: UUID
    row_version: int = Field(ge=1, le=MAX_VERSION)
    created_by: UUID
    created_at: AwareDatetime
    updated_at: AwareDatetime


FIELDS = tuple(PriceBookDefinition.model_fields)


@dataclass(frozen=True)
class PriceBookChange:
    book: PriceBookState
    changed: bool


@dataclass(frozen=True)
class PriceBookPage:
    items: tuple[PriceBookState, ...]
    next_after_id: UUID | None


def _definition(fields):
    try:
        return PriceBookDefinition.model_validate(fields)
    except ValidationError:
        raise PriceBookValidationError("Price book fields are invalid.") from None


def _state(row, tenant_id, book_id):
    if row is None:
        raise PriceBookNotFoundError("Price book is unavailable.")
    try:
        state = PriceBookState.model_validate(row)
    except ValidationError:
        raise PriceBookOperationError("Stored price book is invalid.") from None
    if (state.tenant_id, state.id) != (tenant_id, book_id) or state.updated_at < state.created_at:
        raise PriceBookOperationError("Stored price book context differs.")
    return state


class ConstructionPriceBookAccess:
    def __init__(self, *, session, repository, access_repository, event_repository,
                 serialization, now_provider=None):
        if session is None or any(
            getattr(dep, "session", None) is not session
            for dep in (repository, access_repository, event_repository, serialization)
        ):
            raise ValueError("Price book operations require a shared Construction session.")
        self.session = session
        self.repository = repository
        self.access = access_repository
        self.serialization = serialization
        self.audit = ConstructionAuditLogger(event_repository=event_repository)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.resolver = ConstructionAccessContextResolver(repository=access_repository, now_provider=self._now)

    def _now(self):
        value = self.now_provider()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise PriceBookOperationError("Price book clock is invalid.")
        return value

    def _same_transaction(self, transaction):
        if (self.session.get_transaction() is not transaction
                or self.session.in_transaction() is not True
                or self.session.get_nested_transaction() is not None):
            raise PriceBookOperationError("Price book transaction changed.")

    async def _authorize(self, actor, permission, transaction, *, project_id=None):
        self._same_transaction(transaction)
        self.session.expire_all()
        if await self.access.has_active_platform_membership(
            tenant_id=actor.tenant_id, user_id=actor.user_id,
        ) is not True:
            raise ConstructionPermissionDeniedError("Price book membership is unavailable.")
        context = await self.resolver.resolve(actor=actor)
        require_construction_access(actor=actor, access_context=context, permission_code=permission, project_id=project_id)
        self._same_transaction(transaction)

    @asynccontextmanager
    async def _operation(self, actor, permission, *, project_id=None):
        if (getattr(actor, "status", None) != "active"
                or not isinstance(getattr(actor, "tenant_id", None), UUID)
                or not isinstance(getattr(actor, "user_id", None), UUID)):
            raise ConstructionPermissionDeniedError("Price book identity is unavailable.")
        transaction = self.session.get_transaction()
        if transaction is None or any(bool(getattr(self.session, key, ())) for key in ("new", "dirty", "deleted")):
            raise PriceBookOperationError("A clean active outer transaction is required.")
        self._same_transaction(transaction)
        try:
            with self.session.no_autoflush:
                if permission in (EDIT, COST_EDIT):
                    await self.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
                await self._authorize(actor, permission, transaction, project_id=project_id)
                yield transaction
        except BaseException as error:
            if self.session.in_transaction():
                try:
                    await self.session.rollback()
                except Exception:
                    if not isinstance(error, Exception):
                        raise error
                    raise PriceBookOperationError("Price book rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                PriceBookValidationError, PriceBookNotFoundError, PriceBookOperationError,
                ConstructionProjectTerminalError, ConstructionRowVersionConflictError,
                ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
            )):
                raise
            raise PriceBookOperationError("Price book operation failed.") from None


class ConstructionPriceBookService(ConstructionPriceBookAccess):
    def __init__(self, *, session, repository, references, access_repository, event_repository,
                 serialization, now_provider=None):
        if getattr(references, "session", None) is None or references.session is session:
            raise ValueError("Price books require scoped Construction and separate Platform sessions.")
        super().__init__(
            session=session, repository=repository, access_repository=access_repository,
            event_repository=event_repository, serialization=serialization, now_provider=now_provider,
        )
        self.references = references

    async def get_book(self, *, actor, book_id):
        book, _ = await self._get_book(actor=actor, book_id=book_id, include_geography=False)
        return book

    async def get_book_with_geography(self, *, actor, book_id):
        return await self._get_book(actor=actor, book_id=book_id, include_geography=True)

    async def _get_book(self, *, actor, book_id, include_geography):
        if not isinstance(book_id, UUID):
            raise PriceBookValidationError("A price book UUID is required.")
        async with self._operation(actor, READ) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=book_id)
            await self._authorize(actor, READ, transaction)
            book = _state(row, actor.tenant_id, book_id)
            geography = None
            if include_geography:
                reference = await self.references.read_geography(
                    country_id=book.country_id, city_id=book.city_id,
                    language=getattr(actor, "language_code", None),
                )
                await self._authorize(actor, READ, transaction)
                if reference is not None:
                    geography = PriceBookGeography.model_validate(reference)
                    if not geography.matches(book):
                        raise PriceBookOperationError("Stored price book geography differs.")
            return book, geography

    async def list_books(self, *, actor, limit=50, after_id=None):
        if (type(limit) is not int or not 1 <= limit <= 100
                or after_id is not None and not isinstance(after_id, UUID)):
            raise PriceBookValidationError("Price book page is invalid.")
        async with self._operation(actor, READ) as transaction:
            rows = await self.repository.list_items(tenant_id=actor.tenant_id, limit=limit + 1, after_id=after_id)
            await self._authorize(actor, READ, transaction)
            items = tuple(_state(row, actor.tenant_id, row["id"]) for row in rows)
            ids = tuple(item.id for item in items)
            if len(ids) > limit + 1 or ids != tuple(sorted(set(ids))) or (after_id and ids and ids[0] <= after_id):
                raise PriceBookOperationError("Stored price book page is invalid.")
            return PriceBookPage(items[:limit], ids[limit - 1] if len(ids) > limit else None)

    async def list_book_places(self, *, actor, country_id, query, page, limit):
        if (
            country_id is not None and (not isinstance(country_id, UUID) or not country_id.int)
            or type(limit) is not int or not 1 <= limit <= 100
            or type(page) is not int or not 0 <= page < MAX_VERSION // limit
            or query is not None and (
                not isinstance(query, str) or not 1 <= len(query.strip()) <= 80
                or any(ord(char) < 32 or ord(char) == 127 for char in query)
            )
        ):
            raise PriceBookValidationError("Price book place options are invalid.")
        async with self._operation(actor, READ) as transaction:
            rows = await self.references.list_places(
                country_id=country_id, query=query.strip() if query else None,
                offset=page * limit, limit=limit + 1, language=getattr(actor, "language_code", None),
            )
            await self._authorize(actor, READ, transaction)
            if len(rows) > limit + 1:
                raise PriceBookOperationError("Price book place page differs.")
            options = tuple(PriceBookPlaceOption.model_validate(row) for row in rows)
            if len({item.id for item in options}) != len(options):
                raise PriceBookOperationError("Duplicate price book places.")
            return options[:limit], page + 1 if len(options) > limit else None

    async def _verify_references(self, actor, definition, transaction):
        if await self.references.are_active(
            currency=definition.currency, country_id=definition.country_id, city_id=definition.city_id,
        ) is not True:
            raise PriceBookValidationError("Choose active Platform currency and geography.")
        await self._authorize(actor, EDIT, transaction)

    async def create_book(self, *, actor, fields, trace_id=None, manage_transaction=True):
        if type(manage_transaction) is not bool:
            raise PriceBookValidationError("Price book transaction mode is invalid.")
        definition = _definition(fields)
        async with self._operation(actor, EDIT) as transaction:
            await self._verify_references(actor, definition, transaction)
            book_id = uuid4()
            row = await self.repository.create_item(
                tenant_id=actor.tenant_id, item_id=book_id, created_by=actor.user_id, fields=definition.model_dump(),
            )
            current = _state(row, actor.tenant_id, book_id)
            if (current.row_version != 1 or current.created_by != actor.user_id
                    or current.model_dump(include=set(FIELDS)) != definition.model_dump()):
                raise PriceBookOperationError("Created price book differs.")
            await self._audit(actor, current, None, FIELDS, trace_id, transaction)
            if manage_transaction:
                await self.session.commit()
            return PriceBookChange(current, True)

    async def update_book(self, *, actor, book_id, expected_row_version, fields,
                          trace_id=None, manage_transaction=True):
        if (not isinstance(book_id, UUID) or type(manage_transaction) is not bool
                or type(expected_row_version) is not int or not 1 <= expected_row_version <= MAX_VERSION
                or not isinstance(fields, Mapping) or not set(fields).issubset(FIELDS)):
            raise PriceBookValidationError("Price book update is invalid.")
        async with self._operation(actor, EDIT) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=book_id, for_update=True)
            await self._authorize(actor, EDIT, transaction)
            before = _state(row, actor.tenant_id, book_id)
            require_expected_row_version(
                actual_row_version=before.row_version, expected_row_version=expected_row_version,
            )
            original = before.model_dump(include=set(FIELDS))
            definition = _definition(original | dict(fields))
            values = definition.model_dump()
            changes = {key: values[key] for key in FIELDS if values[key] != original[key]}
            if not changes:
                if manage_transaction:
                    await self.session.commit()
                return PriceBookChange(before, False)
            if before.row_version == MAX_VERSION:
                raise PriceBookValidationError("Price book version is exhausted.")
            if {"currency", "country_id", "city_id"}.intersection(changes) or changes.get("active") is True:
                await self._verify_references(actor, definition, transaction)
            row = await self.repository.update_item(
                tenant_id=actor.tenant_id, item_id=book_id, expected_row_version=expected_row_version,
                fields=changes, as_of=max(self._now(), before.updated_at),
            )
            if row is None:
                raise ConstructionRowVersionConflictError()
            current = _state(row, actor.tenant_id, book_id)
            if (current.row_version != before.row_version + 1 or current.created_by != before.created_by
                    or current.created_at != before.created_at or current.updated_at < before.updated_at
                    or current.model_dump(include=set(FIELDS)) != values):
                raise PriceBookOperationError("Updated price book differs.")
            await self._audit(actor, current, before, changes, trace_id, transaction)
            if manage_transaction:
                await self.session.commit()
            return PriceBookChange(current, True)

    async def _audit(self, actor, current, before, fields, trace_id, transaction):
        self._same_transaction(transaction)
        old = {} if before is None else before.model_dump(mode="json")
        new = current.model_dump(mode="json")
        await self.audit.record_operation(
            actor=actor, entity_type="construction_price_book", entity_id=current.id,
            event_type="construction_price_book_created" if before is None else "construction_price_book_updated",
            operation="create" if before is None else "update", trace_id=trace_id,
            changes=tuple(ConstructionAuditChange(key, old.get(key), new[key]) for key in fields),
            details={"row_version": current.row_version,
                     "previous_row_version": None if before is None else before.row_version},
        )
        await self._authorize(actor, EDIT, transaction)


def build_construction_price_book_service(*, session, platform_session, now_provider=None):
    from database.repositories.construction import ConstructionAccessRepository
    from database.repositories.construction.construction_price_books import (
        ConstructionPriceBookRepository, PriceBookReferenceRepository,
    )
    from database.repositories.event import EventRepository
    from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository

    return ConstructionPriceBookService(
        session=session, repository=ConstructionPriceBookRepository(session),
        references=PriceBookReferenceRepository(platform_session),
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), now_provider=now_provider,
    )
