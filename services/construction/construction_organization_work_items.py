"""Authorized reads and atomic audited writes for CON-022."""
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

from services.construction.construction_audit import ConstructionAuditChange, ConstructionAuditLogger
from services.construction.construction_foundation import (
    ConstructionRowVersionConflictError, require_expected_row_version,
)
from services.construction.construction_grants import ConstructionAccessContextResolver
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)
from services.construction.construction_starter_template_definitions import PHASES
from services.construction.construction_units import require_construction_unit

MAX_VERSION = 2**63 - 1
READ = "construction.pricing.read"
EDIT = "construction.pricing.edit"


class ConstructionWorkItemValidationError(ValueError):
    pass


class ConstructionWorkItemNotFoundError(LookupError):
    pass


class ConstructionWorkItemOperationError(RuntimeError):
    pass


class WorkItemDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str
    unit_code: str
    work_phase_code: str
    source_language: str = Field(max_length=10, pattern=r"^[a-z]{2,3}([-_][A-Za-z0-9]{2,6})?$")
    active: bool

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("An explicit work name is required.")
        return value

    @field_validator("unit_code")
    @classmethod
    def valid_unit(cls, value):
        return require_construction_unit(value).code.value

    @field_validator("work_phase_code")
    @classmethod
    def valid_phase(cls, value):
        if value not in PHASES:
            raise ValueError("An existing work phase is required.")
        return value


class WorkItemState(WorkItemDefinition):
    id: UUID
    tenant_id: UUID
    row_version: int = Field(ge=1, le=MAX_VERSION)
    created_by: UUID
    created_at: AwareDatetime
    updated_at: AwareDatetime


FIELDS = tuple(WorkItemDefinition.model_fields)


@dataclass(frozen=True)
class WorkItemChange:
    item: WorkItemState
    changed: bool


@dataclass(frozen=True)
class WorkItemPage:
    items: tuple[WorkItemState, ...]
    next_after_id: UUID | None


def _definition(fields):
    try:
        return WorkItemDefinition.model_validate(fields).model_dump()
    except ValidationError:
        raise ConstructionWorkItemValidationError("Work item fields are invalid.") from None


def _state(row, tenant_id, item_id):
    if row is None:
        raise ConstructionWorkItemNotFoundError("Work item is unavailable.")
    try:
        item = WorkItemState.model_validate(row)
    except ValidationError:
        raise ConstructionWorkItemOperationError("Stored work item is invalid.") from None
    if (item.tenant_id, item.id) != (tenant_id, item_id) or item.updated_at < item.created_at:
        raise ConstructionWorkItemOperationError("Stored work item context differs.")
    return item


class ConstructionOrganizationWorkItemService:
    def __init__(
        self, *, session, repository, access_repository, event_repository, serialization, now_provider=None,
    ):
        if session is None or any(
            getattr(dependency, "session", None) is not session
            for dependency in (repository, access_repository, event_repository, serialization)
        ):
            raise ValueError("Work items require one Construction transaction session.")
        self.session = session
        self.repository = repository
        self.access = access_repository
        self.serialization = serialization
        self.audit = ConstructionAuditLogger(event_repository=event_repository)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.resolver = ConstructionAccessContextResolver(repository=access_repository, now_provider=self._now)

    def _now(self):
        now = self.now_provider()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ConstructionWorkItemOperationError("Work item clock is invalid.")
        return now

    def _same_transaction(self, transaction):
        if (self.session.get_transaction() is not transaction
                or self.session.in_transaction() is not True
                or self.session.get_nested_transaction() is not None):
            raise ConstructionWorkItemOperationError("Work item transaction changed.")

    async def _authorize(self, actor, permission, transaction):
        self._same_transaction(transaction)
        self.session.expire_all()
        if await self.access.has_active_platform_membership(
            tenant_id=actor.tenant_id, user_id=actor.user_id,
        ) is not True:
            raise ConstructionPermissionDeniedError("Work item membership is unavailable.")
        context = await self.resolver.resolve(actor=actor)
        require_construction_access(actor=actor, access_context=context, permission_code=permission)
        self._same_transaction(transaction)

    @asynccontextmanager
    async def _operation(self, actor, permission):
        if (getattr(actor, "status", None) != "active"
                or not isinstance(getattr(actor, "tenant_id", None), UUID)
                or not isinstance(getattr(actor, "user_id", None), UUID)):
            raise ConstructionPermissionDeniedError("Work item identity is unavailable.")
        transaction = self.session.get_transaction()
        if transaction is None or any(bool(getattr(self.session, key, ())) for key in ("new", "dirty", "deleted")):
            raise ConstructionWorkItemOperationError("A clean active outer transaction is required.")
        self._same_transaction(transaction)
        try:
            with self.session.no_autoflush:
                if permission == EDIT:
                    await self.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
                await self._authorize(actor, permission, transaction)
                yield transaction
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ConstructionWorkItemOperationError("Work item rollback failed.") from None
            if isinstance(error, (
                ConstructionWorkItemValidationError, ConstructionWorkItemNotFoundError,
                ConstructionWorkItemOperationError, ConstructionRowVersionConflictError,
                ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
            )) or not isinstance(error, Exception):
                raise
            raise ConstructionWorkItemOperationError("Work item operation failed.") from None

    async def get_item(self, *, actor, item_id):
        if not isinstance(item_id, UUID):
            raise ConstructionWorkItemValidationError("A work item UUID is required.")
        async with self._operation(actor, READ) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=item_id)
            await self._authorize(actor, READ, transaction)
            return _state(row, actor.tenant_id, item_id)

    async def list_items(self, *, actor, limit=50, after_id=None):
        if type(limit) is not int or not 1 <= limit <= 100 or (
            after_id is not None and not isinstance(after_id, UUID)
        ):
            raise ConstructionWorkItemValidationError("Work item page is invalid.")
        async with self._operation(actor, READ) as transaction:
            rows = await self.repository.list_items(tenant_id=actor.tenant_id, limit=limit + 1, after_id=after_id)
            await self._authorize(actor, READ, transaction)
            items = tuple(_state(row, actor.tenant_id, row["id"]) for row in rows)
            ids = tuple(item.id for item in items)
            if len(ids) > limit + 1 or ids != tuple(sorted(set(ids))) or (
                after_id is not None and ids and ids[0] <= after_id
            ):
                raise ConstructionWorkItemOperationError("Stored work item page is invalid.")
            return WorkItemPage(items[:limit], ids[limit - 1] if len(ids) > limit else None)

    async def create_item(self, *, actor, fields, trace_id=None, manage_transaction=True):
        if type(manage_transaction) is not bool:
            raise ConstructionWorkItemValidationError("Work item transaction mode is invalid.")
        values = _definition(fields)
        async with self._operation(actor, EDIT) as transaction:
            item_id = uuid4()
            row = await self.repository.create_item(
                tenant_id=actor.tenant_id, item_id=item_id, created_by=actor.user_id, fields=values,
            )
            current = _state(row, actor.tenant_id, item_id)
            if (current.row_version != 1 or current.created_by != actor.user_id
                    or current.model_dump(include=set(FIELDS)) != values):
                raise ConstructionWorkItemOperationError("Created work item differs.")
            await self._audit(actor, current, before=None, fields=values, trace_id=trace_id, transaction=transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkItemChange(current, True)

    async def update_item(self, *, actor, item_id, expected_row_version, fields,
                          trace_id=None, manage_transaction=True):
        if (not isinstance(item_id, UUID) or type(manage_transaction) is not bool
                or type(expected_row_version) is not int or not 1 <= expected_row_version <= MAX_VERSION
                or not isinstance(fields, Mapping) or not set(fields).issubset(FIELDS)):
            raise ConstructionWorkItemValidationError("Work item update is invalid.")
        async with self._operation(actor, EDIT) as transaction:
            row = await self.repository.get_item(tenant_id=actor.tenant_id, item_id=item_id, for_update=True)
            await self._authorize(actor, EDIT, transaction)
            before = _state(row, actor.tenant_id, item_id)
            require_expected_row_version(actual_row_version=before.row_version, expected_row_version=expected_row_version)
            original = before.model_dump(include=set(FIELDS))
            values = _definition({**original, **fields})
            changes = {key: values[key] for key in FIELDS if values[key] != original[key]}
            if not changes:
                if manage_transaction:
                    await self.session.commit()
                return WorkItemChange(before, False)
            if before.row_version == MAX_VERSION:
                raise ConstructionWorkItemValidationError("Work item version is exhausted.")
            row = await self.repository.update_item(
                tenant_id=actor.tenant_id, item_id=item_id, expected_row_version=expected_row_version,
                fields=changes, as_of=max(self._now(), before.updated_at),
            )
            if row is None:
                raise ConstructionRowVersionConflictError()
            current = _state(row, actor.tenant_id, item_id)
            if (current.row_version != before.row_version + 1 or current.created_by != before.created_by
                    or current.created_at != before.created_at or current.updated_at < before.updated_at
                    or current.model_dump(include=set(FIELDS)) != values):
                raise ConstructionWorkItemOperationError("Updated work item differs.")
            await self._audit(actor, current, before=before, fields=changes, trace_id=trace_id, transaction=transaction)
            if manage_transaction:
                await self.session.commit()
            return WorkItemChange(current, True)

    async def _audit(self, actor, current, *, before, fields, trace_id, transaction):
        self._same_transaction(transaction)
        await self.audit.record_operation(
            actor=actor, entity_type="construction_work_item", entity_id=current.id,
            event_type="construction_work_item_created" if before is None else "construction_work_item_updated",
            operation="create" if before is None else "update", trace_id=trace_id,
            changes=tuple(
                ConstructionAuditChange(key, None if before is None else getattr(before, key), fields[key])
                for key in FIELDS if key in fields
            ),
            details={"row_version": current.row_version,
                     "previous_row_version": None if before is None else before.row_version},
        )
        await self._authorize(actor, EDIT, transaction)


def build_construction_organization_work_item_service(*, session, now_provider=None):
    from database.repositories.construction import ConstructionAccessRepository
    from database.repositories.construction.construction_organization_work_items import (
        ConstructionOrganizationWorkItemRepository,
    )
    from database.repositories.event import EventRepository
    from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository

    return ConstructionOrganizationWorkItemService(
        session=session, repository=ConstructionOrganizationWorkItemRepository(session),
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), now_provider=now_provider,
    )
