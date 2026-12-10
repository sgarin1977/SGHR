"""Authorized resolution of a commercial work for an exact survey work version."""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from services.construction.construction_audit import ConstructionAuditChange, ConstructionAuditLogger
from services.construction.construction_foundation import ConstructionRowVersionConflictError, require_expected_row_version
from services.construction.construction_grants import ConstructionAccessContextResolver
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)
from services.construction.construction_project_read import ConstructionProjectReadService
from services.construction.construction_projects import ConstructionProjectNotFoundError
from services.construction.construction_settings_keyed_workflow import (
    ConstructionSettingsIdempotencyKeyReusedError, ConstructionSettingsOperationInProgressError,
)


WORK_MAPPING_REQUIRED = "WORK_MAPPING_REQUIRED"
MAX_ROW_VERSION = 2**63 - 1
BASE_EDIT_FIELDS = frozenset({"organization_work_item_id", "valid_from", "valid_until", "active"})


class CommercialMappingValidationError(ValueError):
    pass


class CommercialMappingOperationError(Exception):
    pass


class CommercialMappingConflictError(CommercialMappingOperationError):
    pass


class CommercialMappingReferenceUnavailable(CommercialMappingOperationError):
    pass


class CommercialMappingBaseDefinition(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    work_type_source: Literal["MASTER", "ORGANIZATION"]
    work_type_version_id: UUID
    organization_work_item_id: UUID
    valid_from: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None
    active: bool

    @field_validator("valid_from", "valid_until")
    @classmethod
    def utc(cls, value):
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def validity(self):
        if self.valid_from is not None and self.valid_until is not None and self.valid_from >= self.valid_until:
            raise ValueError("The end of a mapping window must follow its start.")
        return self


class CommercialMappingMatch(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    id: UUID
    tenant_id: UUID
    work_type_source: Literal["MASTER", "ORGANIZATION"]
    work_type_version_id: UUID
    technology_card_version_id: UUID | None
    organization_work_item_id: UUID
    valid_from: AwareDatetime | None
    valid_until: AwareDatetime | None
    active: bool
    row_version: int = Field(ge=1, le=2**63 - 1)


@dataclass(frozen=True)
class CommercialMappingUpdate:
    mapping: CommercialMappingMatch
    changed: bool


@dataclass(frozen=True)
class CommercialMappingResolution:
    mapping: CommercialMappingMatch | None
    issue_code: Literal["WORK_MAPPING_REQUIRED"] | None


@dataclass(frozen=True)
class CommercialMappingPage:
    items: tuple[CommercialMappingMatch, ...]
    next_after_id: UUID | None


class ConstructionWorkTypeCommercialMappingService:
    def __init__(
        self, *, session, repository, access_repository, project_repository,
        serialization=None, event_repository=None, now_provider=None,
    ):
        if session is None or any(
            getattr(dependency, "session", None) is not session
            for dependency in (repository, access_repository, project_repository)
        ):
            raise ValueError("Commercial mapping reads require shared-session repositories.")
        if (serialization is None) != (event_repository is None) or (
            serialization is not None
            and (serialization.session is not session or event_repository.session is not session)
        ):
            raise ValueError("Commercial mapping writes require shared-session locking and audit.")
        self.session = session
        self.repository = repository
        self.serialization = serialization
        self.audit = ConstructionAuditLogger(event_repository=event_repository) if event_repository is not None else None
        self.access = access_repository
        self.projects = ConstructionProjectReadService(repository=project_repository)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.resolver = ConstructionAccessContextResolver(repository=access_repository, now_provider=self._now)

    def _now(self):
        now = self.now_provider()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise CommercialMappingOperationError("Commercial mapping clock must be aware.")
        return now.astimezone(timezone.utc)

    def _same_transaction(self, transaction):
        if (
            transaction is None or self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True or self.session.get_nested_transaction() is not None
        ):
            raise CommercialMappingOperationError("Commercial mapping requires an active outer transaction.")

    async def _authorize(self, actor, project_id, transaction, *, permission="construction.pricing.read"):
        self._same_transaction(transaction)
        if await self.access.has_active_platform_membership(
            tenant_id=actor.tenant_id, user_id=actor.user_id,
        ) is not True:
            raise ConstructionPermissionDeniedError("Commercial mapping membership is unavailable.")
        context = await self.resolver.resolve(actor=actor)
        require_construction_access(
            actor=actor, access_context=context, permission_code=permission, project_id=project_id,
        )
        if project_id is not None:
            await self.projects.get_project(actor=actor, access_context=context, project_id=project_id)
        self._same_transaction(transaction)

    @staticmethod
    def _select(rows, *, tenant_id, work_type_source, work_type_version_id, technology_card_version_id, as_of):
        if not isinstance(rows, (tuple, list)) or len(rows) > 2:
            raise CommercialMappingOperationError("Commercial mapping candidates differ.")
        matches = tuple(CommercialMappingMatch.model_validate(row) for row in rows)
        if len({match.id for match in matches}) != len(matches):
            raise CommercialMappingOperationError("Duplicate commercial mapping candidate.")
        for match in matches:
            if (
                (match.tenant_id, match.work_type_source, match.work_type_version_id)
                != (tenant_id, work_type_source, work_type_version_id)
                or match.technology_card_version_id not in (None, technology_card_version_id)
                or not match.active
                or match.valid_from is not None and match.valid_from > as_of
                or match.valid_until is not None and match.valid_until <= as_of
            ):
                raise CommercialMappingOperationError("Commercial mapping candidate context differs.")

        exact = tuple(match for match in matches if match.technology_card_version_id is not None)
        chosen = exact or matches
        if len(chosen) > 1:
            raise CommercialMappingConflictError("More than one commercial mapping is applicable at the same priority.")
        if not chosen:
            return CommercialMappingResolution(None, WORK_MAPPING_REQUIRED)
        return CommercialMappingResolution(chosen[0], None)

    @staticmethod
    def _require_actor(actor):
        if (
            getattr(actor, "status", None) != "active"
            or not isinstance(getattr(actor, "tenant_id", None), UUID)
            or not isinstance(getattr(actor, "user_id", None), UUID)
        ):
            raise ConstructionPermissionDeniedError("Commercial mapping identity is unavailable.")

    async def resolve(
        self, *, actor, project_id, work_type_source, work_type_version_id,
        technology_card_version_id=None,
    ):
        self._require_actor(actor)
        if (
            not isinstance(project_id, UUID) or not isinstance(work_type_version_id, UUID)
            or work_type_source not in ("MASTER", "ORGANIZATION")
            or technology_card_version_id is not None and not isinstance(technology_card_version_id, UUID)
        ):
            raise CommercialMappingValidationError("An exact project and work-type version are required.")

        try:
            transaction = self.session.get_transaction()
            with self.session.no_autoflush:
                await self._authorize(actor, project_id, transaction)
                lookup = {
                    "tenant_id": actor.tenant_id, "work_type_source": work_type_source,
                    "work_type_version_id": work_type_version_id,
                    "technology_card_version_id": technology_card_version_id, "as_of": self._now(),
                }
                rows = await self.repository.list_resolution_candidates(**lookup)
                await self._authorize(actor, project_id, transaction)
                return self._select(rows, **lookup)
        except (
            CommercialMappingOperationError, ConstructionPermissionDeniedError,
            ConstructionScopeDeniedError, ConstructionProjectNotFoundError,
        ):
            raise
        except Exception:
            raise CommercialMappingOperationError("Commercial mapping resolution failed.") from None


    @asynccontextmanager
    async def _settings_read(self, actor):
        self._require_actor(actor)
        transaction = self.session.get_transaction()
        try:
            with self.session.no_autoflush:
                await self._authorize(actor, None, transaction, permission="construction.pricing.edit")
                yield
                await self._authorize(actor, None, transaction, permission="construction.pricing.edit")
        except (CommercialMappingOperationError, ConstructionPermissionDeniedError, ConstructionScopeDeniedError):
            raise
        except Exception:
            raise CommercialMappingOperationError("Commercial mapping read failed.") from None

    @staticmethod
    def _base_match(row, tenant_id):
        item = CommercialMappingMatch.model_validate(row)
        if item.tenant_id != tenant_id or item.technology_card_version_id is not None:
            raise CommercialMappingOperationError("Stored base commercial mapping context differs.")
        return item

    async def list_base(
        self, *, actor, work_type_source=None, work_type_version_id=None, after_id=None, limit=20,
    ):
        if (
            type(limit) is not int or not 1 <= limit <= 100
            or (after_id is not None and not isinstance(after_id, UUID))
            or (work_type_source is None) != (work_type_version_id is None)
            or (work_type_source is not None and (
                work_type_source not in ("MASTER", "ORGANIZATION") or not isinstance(work_type_version_id, UUID)
            ))
        ):
            raise CommercialMappingValidationError("Invalid commercial mapping list selectors.")

        async with self._settings_read(actor):
            rows = await self.repository.list_base(
                tenant_id=actor.tenant_id, work_type_source=work_type_source,
                work_type_version_id=work_type_version_id, after_id=after_id, limit=limit + 1,
            )
            if not isinstance(rows, (tuple, list)) or len(rows) > limit + 1:
                raise CommercialMappingOperationError("Stored base commercial mapping page differs.")
            items = tuple(self._base_match(row, actor.tenant_id) for row in rows)
            ids = [item.id for item in items]
            if (
                ids != sorted(set(ids))
                or (after_id is not None and ids and ids[0] <= after_id)
                or (work_type_source is not None and any(
                    (item.work_type_source, item.work_type_version_id) != (work_type_source, work_type_version_id)
                    for item in items
                ))
            ):
                raise CommercialMappingOperationError("Stored base commercial mapping page differs.")
            return CommercialMappingPage(items[:limit], ids[limit - 1] if len(items) > limit else None)

    async def get_base(self, *, actor, mapping_id):
        if not isinstance(mapping_id, UUID):
            raise CommercialMappingValidationError("Exact commercial mapping UUID is required.")
        async with self._settings_read(actor):
            row = await self.repository.get_base(tenant_id=actor.tenant_id, mapping_id=mapping_id)
            if row is not None:
                item = self._base_match(row, actor.tenant_id)
                if item.id != mapping_id:
                    raise CommercialMappingOperationError("Stored base commercial mapping identity differs.")
                return item
        raise CommercialMappingReferenceUnavailable("Base commercial mapping is unavailable.")

    async def create_base(self, *, actor, definition, trace_id=None, manage_transaction=True):
        self._require_actor(actor)
        if type(manage_transaction) is not bool:
            raise CommercialMappingValidationError("Commercial mapping transaction mode is invalid.")
        try:
            definition = CommercialMappingBaseDefinition.model_validate(definition)
        except (ValueError, TypeError):
            raise CommercialMappingValidationError("Invalid base commercial mapping.") from None
        async with self._write_operation(actor) as transaction:
            saved = await self._insert_base(actor=actor, definition=definition, trace_id=trace_id, transaction=transaction)
            if manage_transaction:
                await self.session.commit()
            return saved

    @asynccontextmanager
    async def _write_operation(self, actor):
        self._require_actor(actor)
        transaction = self.session.get_transaction()
        self._same_transaction(transaction)
        if self.audit is None or any(
            bool(getattr(self.session, name, ())) for name in ("new", "dirty", "deleted")
        ):
            raise CommercialMappingOperationError("Commercial mapping write requires a clean authorized transaction.")

        permission = "construction.pricing.edit"
        try:
            with self.session.no_autoflush:
                await self._authorize(actor, None, transaction, permission=permission)
                await self.serialization.lock_member(tenant_id=actor.tenant_id, user_id=actor.user_id)
                await self._authorize(actor, None, transaction, permission=permission)
                yield transaction
        except BaseException as error:
            if self.session.in_transaction() and self.session.get_transaction() is transaction:
                try:
                    await self.session.rollback()
                except Exception:
                    if not isinstance(error, Exception):
                        raise error
                    raise CommercialMappingOperationError("Commercial mapping rollback failed.") from None
            if not isinstance(error, Exception) or isinstance(error, (
                CommercialMappingOperationError, ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
                ConstructionSettingsIdempotencyKeyReusedError, ConstructionSettingsOperationInProgressError,
                CommercialMappingValidationError, ConstructionRowVersionConflictError,
            )):
                raise
            raise CommercialMappingOperationError("Commercial mapping write failed.") from None

    async def _check_base_definition(self, *, actor, definition, exclude_id=None, require_references=True):
        version = {
            "tenant_id": actor.tenant_id,
            "work_type_source": definition.work_type_source,
            "work_type_version_id": definition.work_type_version_id,
        }
        if require_references and await self.repository.base_references_available(
            **version, organization_work_item_id=definition.organization_work_item_id, as_of=self._now(),
        ) is not True:
            raise CommercialMappingReferenceUnavailable("Published work version or active commercial work is unavailable.")
        if definition.active and await self.repository.has_overlapping_base(
            **version, valid_from=definition.valid_from, valid_until=definition.valid_until, exclude_id=exclude_id,
        ):
            raise CommercialMappingConflictError("An active base mapping overlaps the requested period.")

    async def _insert_base(self, *, actor, definition, trace_id, transaction):
        self._same_transaction(transaction)
        await self._check_base_definition(actor=actor, definition=definition)
        self._same_transaction(transaction)
        mapping_id = uuid4()
        values = definition.model_dump()
        row = await self.repository.create_base(
            tenant_id=actor.tenant_id, mapping_id=mapping_id, definition=values,
        )
        saved = CommercialMappingMatch.model_validate(row)
        if (
            (saved.id, saved.tenant_id, saved.row_version) != (mapping_id, actor.tenant_id, 1)
            or saved.technology_card_version_id is not None
            or saved.model_dump(include=set(values)) != values
        ):
            raise CommercialMappingOperationError("Saved commercial mapping differs.")

        await self._audit_base(actor, saved, None, values, trace_id, transaction)
        return saved

    async def update_base(
        self, *, actor, mapping_id, expected_row_version, fields, trace_id=None, manage_transaction=True,
    ):
        if (
            not isinstance(mapping_id, UUID) or type(expected_row_version) is not int
            or not 1 <= expected_row_version <= MAX_ROW_VERSION or type(manage_transaction) is not bool
            or not isinstance(fields, dict) or not fields or not set(fields) <= BASE_EDIT_FIELDS
        ):
            raise CommercialMappingValidationError("Invalid base commercial mapping patch.")
        async with self._write_operation(actor) as transaction:
            outcome = await self._update_base(
                actor=actor, mapping_id=mapping_id, expected_row_version=expected_row_version,
                fields=fields, trace_id=trace_id, transaction=transaction,
            )
            if manage_transaction:
                await self.session.commit()
            return outcome

    async def _update_base(self, *, actor, mapping_id, expected_row_version, fields, trace_id, transaction):
        self._same_transaction(transaction)
        row = await self.repository.get_base_for_update(tenant_id=actor.tenant_id, mapping_id=mapping_id)
        if row is None:
            raise CommercialMappingReferenceUnavailable("Base commercial mapping is unavailable.")
        before = CommercialMappingMatch.model_validate(row)
        if (before.tenant_id, before.id, before.technology_card_version_id) != (actor.tenant_id, mapping_id, None):
            raise CommercialMappingOperationError("Locked commercial mapping identity differs.")
        require_expected_row_version(actual_row_version=before.row_version, expected_row_version=expected_row_version)

        original = before.model_dump(include=set(CommercialMappingBaseDefinition.model_fields))
        try:
            definition = CommercialMappingBaseDefinition.model_validate(original | fields)
        except (ValueError, TypeError):
            raise CommercialMappingValidationError("Invalid base commercial mapping patch.") from None
        values = definition.model_dump()
        changes = {field: values[field] for field in fields if original[field] != values[field]}
        if not changes:
            await self._authorize(actor, None, transaction, permission="construction.pricing.edit")
            return CommercialMappingUpdate(before, False)
        if before.row_version == MAX_ROW_VERSION:
            raise CommercialMappingOperationError("Commercial mapping row version is exhausted.")

        await self._check_base_definition(
            actor=actor, definition=definition, exclude_id=mapping_id,
            require_references=definition.active or "organization_work_item_id" in changes,
        )
        self._same_transaction(transaction)
        row = await self.repository.update_base(
            tenant_id=actor.tenant_id, mapping_id=mapping_id, expected_row_version=expected_row_version, fields=changes,
        )
        if row is None:
            raise ConstructionRowVersionConflictError()
        after = CommercialMappingMatch.model_validate(row)
        if after.model_dump() != before.model_dump() | changes | {"row_version": before.row_version + 1}:
            raise CommercialMappingOperationError("Updated commercial mapping differs.")
        await self._audit_base(actor, after, before, changes, trace_id, transaction)
        return CommercialMappingUpdate(after, True)

    async def _audit_base(self, actor, current, previous, fields, trace_id, transaction):
        permission = "construction.pricing.edit"
        await self._authorize(actor, None, transaction, permission=permission)
        after = current.model_dump(mode="json")
        before = {} if previous is None else previous.model_dump(mode="json")
        details = {"row_version": current.row_version}
        if previous is not None:
            details["previous_row_version"] = previous.row_version
        await self.audit.record_operation(
            actor=actor, entity_type="work_type_commercial_mapping", entity_id=current.id,
            event_type=(
                "construction_work_type_commercial_mapping_created" if previous is None
                else "construction_work_type_commercial_mapping_updated"
            ),
            operation="create" if previous is None else "update", trace_id=trace_id,
            changes=tuple(ConstructionAuditChange(field, before.get(field), after[field]) for field in fields),
            details=details,
        )
        await self._authorize(actor, None, transaction, permission=permission)


def build_construction_work_type_commercial_mapping_service(session):
    from database.repositories.construction import ConstructionAccessRepository, ConstructionProjectRepository
    from database.repositories.construction.construction_work_type_commercial_mappings import (
        ConstructionWorkTypeCommercialMappingRepository,
    )

    from database.repositories.event import EventRepository
    from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository

    return ConstructionWorkTypeCommercialMappingService(
        session=session, repository=ConstructionWorkTypeCommercialMappingRepository(session),
        access_repository=ConstructionAccessRepository(session), project_repository=ConstructionProjectRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), event_repository=EventRepository(session),
    )

# CON_039H_BASE_MAPPING_ADMIN_READ_V1
