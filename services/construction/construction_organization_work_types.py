"""Authorized creation of organization work types and their first draft."""
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from services.api_idempotency import hash_request_payload
from services.construction.construction_audit import ConstructionAuditChange
from services.construction.construction_foundation import (
    ConstructionRowVersionConflictError, require_expected_row_version,
)
from services.construction.construction_master_work_types import (
    MasterWorkTypeVersionState, WorkTypeMeasurementSnapshot, WorkTypeParameterDefinition, WorkTypeVersionDefinition,
    build_construction_master_work_type_service, validate_work_type_parameter_conditions,
)
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError, ConstructionOnboardingService,
    ConstructionOnboardingStateConflictError, ConstructionOnboardingValidationError,
)


from services.construction.construction_starter_template_definitions import (
    PHASES, _code, validate_survey_schema_for_publication,
)
from services.construction.construction_work_type_translations import ConstructionWorkTypeTranslations


class OrganizationWorkTypeCodeConflict(ConstructionOnboardingStateConflictError):
    pass


class OrganizationWorkTypeSourceUnavailable(ConstructionOnboardingStateConflictError):
    pass


def exact_code(value):
    if not value or value != value.strip() or "\x00" in value:
        raise ValueError("An exact catalog code is required.")
    return value


class OrganizationWorkTypeParameterInput(WorkTypeParameterDefinition):
    sort_order: int = Field(ge=-(2**31), le=2**31 - 1)

    @field_validator("parameter_code")
    @classmethod
    def valid_code(cls, value):
        return exact_code(value)


class OrganizationWorkTypeVersionDefinition(WorkTypeVersionDefinition):
    @field_validator("survey_phase_code")
    @classmethod
    def known_phase(cls, value):
        return _code(value)


class OrganizationWorkTypeDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    code: str
    active: bool
    source_master_work_type_id: UUID | None = None
    version: OrganizationWorkTypeVersionDefinition
    parameters: list[OrganizationWorkTypeParameterInput]

    @field_validator("code")
    @classmethod
    def valid_code(cls, value):
        return exact_code(value)

    @model_validator(mode="after")
    def unique_parameter_codes(self):
        if len({item.parameter_code for item in self.parameters}) != len(self.parameters):
            raise ValueError("Duplicate parameter code in work-type version.")
        return self


class OrganizationWorkTypeDraftNotFound(ConstructionOnboardingStateConflictError):
    pass


class OrganizationWorkTypeIdentityState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: UUID
    code: str
    active: bool
    source_master_work_type_id: UUID | None
    row_version: int = Field(ge=1, le=2**63 - 1)


class OrganizationWorkTypeDraftVersionState(OrganizationWorkTypeVersionDefinition):
    id: UUID
    version: int = Field(ge=1, le=2**31 - 1)
    status: Literal["DRAFT"]
    row_version: int = Field(ge=1, le=2**63 - 1)


class OrganizationWorkTypeDraftParameterState(OrganizationWorkTypeParameterInput):
    id: UUID


@dataclass(frozen=True)
class OrganizationWorkTypeDraftState:
    work_type: OrganizationWorkTypeIdentityState
    version: OrganizationWorkTypeDraftVersionState
    parameters: tuple[OrganizationWorkTypeDraftParameterState, ...]


class OrganizationWorkTypeParameterCodeConflict(ConstructionOnboardingStateConflictError):
    pass


@dataclass(frozen=True)
class OrganizationWorkTypeDraftParameterUpdate:
    work_type_id: UUID
    version_id: UUID
    row_version: int
    parameter: OrganizationWorkTypeDraftParameterState
    created: bool
    changed: bool


@dataclass(frozen=True)
class OrganizationWorkTypeDraftDefinitionUpdate:
    work_type_id: UUID
    version: OrganizationWorkTypeDraftVersionState
    changed: bool


class OrganizationWorkTypeCatalogVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version_id: UUID
    version: int = Field(ge=1, le=2**31 - 1)
    name: str
    status: Literal["DRAFT", "PUBLISHED"]
    published_at: AwareDatetime | None

    @field_validator("name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Work-type name is required.")
        return value

    @field_validator("published_at")
    @classmethod
    def utc_time(cls, value):
        return None if value is None else value.astimezone(timezone.utc)


class OrganizationWorkTypeCatalogItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    work_type: OrganizationWorkTypeIdentityState
    latest_version: OrganizationWorkTypeCatalogVersion | None


class OrganizationWorkTypeClassification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    survey_phase_code: str
    category_code: str

    @field_validator("survey_phase_code")
    @classmethod
    def valid_phase(cls, value):
        return _code(value)

    @field_validator("category_code")
    @classmethod
    def valid_category(cls, value):
        if not value.strip():
            raise ValueError("A work type category is required.")
        return value


@dataclass(frozen=True)
class OrganizationWorkTypeCatalogPage:
    items: tuple[OrganizationWorkTypeCatalogItem, ...]
    next_position: UUID | None
    localized_names: dict[UUID, str] = field(default_factory=dict)
    classifications: dict[UUID, OrganizationWorkTypeClassification] = field(default_factory=dict)


class OrganizationWorkTypePublishedVersionNotFound(ConstructionOnboardingStateConflictError):
    pass


class OrganizationWorkTypePublishedVersionState(OrganizationWorkTypeVersionDefinition):
    id: UUID
    version: int = Field(ge=1, le=2**31 - 1)
    status: Literal["PUBLISHED"]
    row_version: int = Field(ge=1, le=2**63 - 1)
    published_at: AwareDatetime

    @field_validator("published_at")
    @classmethod
    def utc_publication_time(cls, value):
        return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class OrganizationWorkTypePublishedState:
    work_type: OrganizationWorkTypeIdentityState
    version: OrganizationWorkTypePublishedVersionState
    parameters: tuple[OrganizationWorkTypeDraftParameterState, ...]
    localized_name: str | None = None
    localized_parameters: dict[str, str] = field(default_factory=dict)

    def measurement_snapshot(self):
        return WorkTypeMeasurementSnapshot.capture(
            work_type_source="ORGANIZATION", work_type_id=self.work_type.id,
            work_type_version_id=self.version.id, version=self.version,
            parameters=self.parameters,
        )


@dataclass(frozen=True)
class OrganizationWorkTypeRevisionCreated:
    work_type_id: UUID
    base_version_id: UUID
    version_id: UUID
    version: int
    work_type_row_version: int
    version_row_version: int


@dataclass(frozen=True)
class OrganizationWorkTypeVersionPublished:
    work_type_id: UUID
    version_id: UUID
    version: int
    row_version: int
    published_at: datetime


@dataclass(frozen=True)
class OrganizationWorkTypeDraftCreated:
    work_type_id: UUID
    version_id: UUID
    version: int
    work_type_row_version: int
    version_row_version: int


class ConstructionOrganizationWorkTypeService:
    def __init__(
        self, *, repository, master_repository, authorizer,
        translation_repository=None, translator_factory=None,
    ):
        if (
            not isinstance(authorizer, ConstructionOnboardingService)
            or getattr(repository, "session", None) is not authorizer.session
            or getattr(master_repository, "session", None) is not authorizer.session
            or not callable(getattr(repository, "create_draft", None))
            or not callable(getattr(master_repository, "get_latest_version", None))
        ):
            raise ValueError("Organization work-type creation requires one Construction session.")
        self.repository = repository
        self.master_repository = master_repository
        self.authorizer = authorizer
        self.translation_repository = translation_repository
        self.translator_factory = translator_factory

    async def _recheck(self, actor, transaction):
        self.authorizer._same_transaction(transaction)
        await self.authorizer._authorize(actor)
        self.authorizer._same_transaction(transaction)

    async def _require_survey_phase(self, actor, phase_code, transaction):
        if phase_code in PHASES:
            return
        available = await self.repository.custom_phase_exists(
            tenant_id=actor.tenant_id, phase_code=phase_code, as_of=self.authorizer._now(),
        )
        await self._recheck(actor, transaction)
        if available is not True:
            raise ConstructionOnboardingValidationError("Organization survey phase is unavailable.")

    @staticmethod
    def _draft_version(row, *, tenant_id, work_type_id, version_id):
        if (
            (row["tenant_id"], row["organization_work_type_id"], row["id"])
            != (tenant_id, work_type_id, version_id)
            or row["published_at"] is not None
        ):
            raise ConstructionOnboardingOperationError("Stored organization work-type draft differs.")
        return OrganizationWorkTypeDraftVersionState.model_validate({
            name: row[name] for name in OrganizationWorkTypeDraftVersionState.model_fields
        })

    async def _lock_draft(self, *, actor, transaction, identity, expected_row_version):
        row = await self.repository.lock_draft_version(**identity)
        await self._recheck(actor, transaction)
        if row is None:
            raise OrganizationWorkTypeDraftNotFound("Organization work-type draft is unavailable.")
        before = self._draft_version(row, **identity)
        require_expected_row_version(
            actual_row_version=before.row_version, expected_row_version=expected_row_version,
        )
        return before

    @staticmethod
    def _parameter_state(row, *, tenant_id, version_id):
        if (row["tenant_id"], row["organization_work_type_version_id"]) != (tenant_id, version_id):
            raise ConstructionOnboardingOperationError("Stored work-type parameter belongs to another draft.")
        return OrganizationWorkTypeDraftParameterState.model_validate({
            name: row[name] for name in OrganizationWorkTypeDraftParameterState.model_fields
        })

    async def update_draft_definition(
        self, *, actor, work_type_id, version_id, expected_row_version,
        fields, trace_id=None, manage_transaction=True,
    ):
        editable = WorkTypeVersionDefinition.model_fields
        if (
            not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID)
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
            or type(fields) is not dict or not fields.keys() <= editable.keys()
            or type(manage_transaction) is not bool
        ):
            raise ConstructionOnboardingValidationError("Organization work-type draft update is invalid.")
        requested = deepcopy(fields)

        async with self.authorizer._operation(actor, write=True) as transaction:
            identity = {"tenant_id": actor.tenant_id, "work_type_id": work_type_id, "version_id": version_id}
            before = await self._lock_draft(
                actor=actor, transaction=transaction, identity=identity, expected_row_version=expected_row_version,
            )

            original = before.model_dump(include=set(editable))
            try:
                candidate = OrganizationWorkTypeVersionDefinition.model_validate(original | requested).model_dump()
                changes = {
                    name: candidate[name] for name in editable if name in requested
                    and hash_request_payload(original[name]) != hash_request_payload(candidate[name])
                }
            except (TypeError, ValueError):
                raise ConstructionOnboardingValidationError("Organization work-type draft fields are invalid.") from None

            if not changes:
                if manage_transaction:
                    await self.authorizer.session.commit()
                return OrganizationWorkTypeDraftDefinitionUpdate(work_type_id, before, changed=False)
            if before.row_version == 2**63 - 1:
                raise ConstructionOnboardingOperationError("Draft row version is exhausted.")

            if "survey_phase_code" in changes:
                await self._require_survey_phase(actor, changes["survey_phase_code"], transaction)
            saved = await self.repository.update_draft_version(
                **identity, expected_row_version=before.row_version, fields=changes,
            )
            await self._recheck(actor, transaction)
            if saved is None:
                raise ConstructionRowVersionConflictError()
            after = self._draft_version(saved, **identity)
            if (
                after.version != before.version or after.row_version != before.row_version + 1
                or hash_request_payload(after.model_dump(include=set(editable))) != hash_request_payload(candidate)
            ):
                raise ConstructionOnboardingOperationError("Saved organization work-type draft differs.")

            await self.authorizer.audit.record_operation(
                actor=actor, event_type="construction_organization_work_type_draft_updated",
                entity_type="organization_work_type", entity_id=work_type_id,
                operation="edit_draft_definition", trace_id=trace_id,
                changes=tuple(
                    ConstructionAuditChange(name, original[name], value) for name, value in changes.items()
                ),
                details={
                    "version_id": str(version_id), "version": after.version,
                    "previous_row_version": before.row_version, "row_version": after.row_version,
                },
            )
            await self._recheck(actor, transaction)
            if manage_transaction:
                await self.authorizer.session.commit()
            return OrganizationWorkTypeDraftDefinitionUpdate(work_type_id, after, changed=True)

    async def save_draft_parameter(
        self, *, actor, work_type_id, version_id, expected_row_version, definition,
        parameter_id=None, trace_id=None, manage_transaction=True,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID)
            or parameter_id is not None and not isinstance(parameter_id, UUID)
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
            or type(definition) is not dict or type(manage_transaction) is not bool
        ):
            raise ConstructionOnboardingValidationError("Organization work-type parameter request is invalid.")
        try:
            desired = OrganizationWorkTypeParameterInput.model_validate(definition).model_dump()
            desired_hash = hash_request_payload(desired)
        except (TypeError, ValueError):
            raise ConstructionOnboardingValidationError("Organization work-type parameter fields are invalid.") from None

        async with self.authorizer._operation(actor, write=True) as transaction:
            scope = {"tenant_id": actor.tenant_id, "version_id": version_id}
            identity = scope | {"work_type_id": work_type_id}
            before = await self._lock_draft(
                actor=actor, transaction=transaction, identity=identity, expected_row_version=expected_row_version,
            )

            created = parameter_id is None
            if created:
                original = {}
                parameter_id = uuid4()
            else:
                row = await self.repository.get_draft_parameter(**scope, parameter_id=parameter_id)
                await self._recheck(actor, transaction)
                if row is None:
                    raise OrganizationWorkTypeDraftNotFound("Organization work-type parameter is unavailable.")
                current = self._parameter_state(row, **scope)
                if current.id != parameter_id:
                    raise ConstructionOnboardingOperationError("Stored work-type parameter identity differs.")
                original = current.model_dump(exclude={"id"})
                if hash_request_payload(original) == desired_hash:
                    if manage_transaction:
                        await self.authorizer.session.commit()
                    return OrganizationWorkTypeDraftParameterUpdate(
                        work_type_id, version_id, before.row_version, current, created=False, changed=False,
                    )

            if before.row_version == 2**63 - 1:
                raise ConstructionOnboardingOperationError("Draft row version is exhausted.")
            duplicate = await self.repository.get_draft_parameter(**scope, code=desired["parameter_code"])
            await self._recheck(actor, transaction)
            if duplicate is not None and self._parameter_state(duplicate, **scope).id != parameter_id:
                raise OrganizationWorkTypeParameterCodeConflict("A parameter with this code already exists in the draft.")

            changes = {
                name: value for name, value in desired.items()
                if hash_request_payload(original.get(name)) != hash_request_payload(value)
            }
            if created:
                saved = await self.repository.create_draft_parameter(**scope, parameter_id=parameter_id, fields=desired)
            else:
                saved = await self.repository.update_draft_parameter(**scope, parameter_id=parameter_id, fields=changes)
            await self._recheck(actor, transaction)
            if saved is None:
                if created:
                    raise OrganizationWorkTypeParameterCodeConflict("A parameter with this code already exists in the draft.")
                raise ConstructionRowVersionConflictError()
            parameter = self._parameter_state(saved, **scope)
            if parameter.id != parameter_id or hash_request_payload(parameter.model_dump(exclude={"id"})) != desired_hash:
                raise ConstructionOnboardingOperationError("Saved work-type parameter differs.")

            version_row = await self.repository.update_draft_version(
                **identity, expected_row_version=before.row_version, fields={},
            )
            await self._recheck(actor, transaction)
            if version_row is None:
                raise ConstructionRowVersionConflictError()
            after = self._draft_version(version_row, **identity)
            if (
                after.row_version != before.row_version + 1
                or hash_request_payload(after.model_dump(exclude={"row_version"}, mode="json"))
                != hash_request_payload(before.model_dump(exclude={"row_version"}, mode="json"))
            ):
                raise ConstructionOnboardingOperationError("Saved work-type draft version differs.")

            await self.authorizer.audit.record_operation(
                actor=actor, event_type="construction_organization_work_type_draft_updated",
                entity_type="organization_work_type", entity_id=work_type_id,
                operation="add_draft_parameter" if created else "edit_draft_parameter", trace_id=trace_id,
                changes=tuple(
                    ConstructionAuditChange(name, original.get(name), value) for name, value in changes.items()
                ),
                details={
                    "version_id": str(version_id), "parameter_id": str(parameter.id),
                    "previous_row_version": before.row_version, "row_version": after.row_version,
                },
            )
            await self._recheck(actor, transaction)
            if manage_transaction:
                await self.authorizer.session.commit()
            return OrganizationWorkTypeDraftParameterUpdate(
                work_type_id, version_id, after.row_version, parameter, created=created, changed=True,
            )

    async def publish_draft(
        self, *, actor, work_type_id, version_id, expected_row_version,
        trace_id=None, manage_transaction=True,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID)
            or type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
            or type(manage_transaction) is not bool
        ):
            raise ConstructionOnboardingValidationError("Organization work-type publication request is invalid.")

        async with self.authorizer._operation(actor, write=True) as transaction:
            identity = {"tenant_id": actor.tenant_id, "work_type_id": work_type_id, "version_id": version_id}
            before = await self._lock_draft(
                actor=actor, transaction=transaction, identity=identity, expected_row_version=expected_row_version,
            )
            if before.row_version == 2**63 - 1:
                raise ConstructionOnboardingOperationError("Draft row version is exhausted.")
            draft = await self._read_draft(
                actor=actor, work_type_id=work_type_id, version_id=version_id, transaction=transaction,
            )
            if (
                hash_request_payload(before.model_dump(mode="json"))
                != hash_request_payload(draft.version.model_dump(mode="json"))
            ):
                raise ConstructionOnboardingOperationError("Locked organization work-type draft differs.")

            validate_work_type_parameter_conditions(draft.parameters)
            for parameter in draft.parameters:
                try:
                    validate_survey_schema_for_publication(parameter.validation_schema, allow_boolean=True)
                except (ValueError, ArithmeticError):
                    raise ConstructionOnboardingValidationError(
                        f"Invalid validation schema for work-type parameter {parameter.parameter_code}."
                    ) from None
            await self._require_survey_phase(actor, draft.version.survey_phase_code, transaction)
            published_at = self.authorizer._now()
            saved = await self.repository.update_draft_version(
                **identity, expected_row_version=before.row_version,
                fields={"status": "PUBLISHED", "published_at": published_at},
            )
            await self._recheck(actor, transaction)
            if saved is None:
                raise ConstructionRowVersionConflictError()
            definition_fields = WorkTypeVersionDefinition.model_fields
            if (
                (saved["tenant_id"], saved["organization_work_type_id"], saved["id"], saved["version"])
                != (actor.tenant_id, work_type_id, version_id, before.version)
                or saved["status"] != "PUBLISHED" or saved["published_at"] != published_at
                or saved["row_version"] != before.row_version + 1
                or hash_request_payload({name: saved[name] for name in definition_fields})
                != hash_request_payload(before.model_dump(include=set(definition_fields)))
            ):
                raise ConstructionOnboardingOperationError("Published organization work-type version differs.")

            await self.authorizer.audit.record_operation(
                actor=actor, event_type="construction_organization_work_type_published",
                entity_type="organization_work_type", entity_id=work_type_id,
                operation="publish_work_type_version", trace_id=trace_id,
                changes=(ConstructionAuditChange("status", "DRAFT", "PUBLISHED"),),
                details={
                    "version_id": str(version_id), "version": before.version,
                    "previous_row_version": before.row_version, "row_version": saved["row_version"],
                    "published_at": published_at.isoformat(), "parameter_count": len(draft.parameters),
                },
            )
            await self._recheck(actor, transaction)
            if manage_transaction:
                await self.authorizer.session.commit()
            return OrganizationWorkTypeVersionPublished(
                work_type_id=work_type_id, version_id=version_id, version=before.version,
                row_version=saved["row_version"], published_at=published_at,
            )

    async def read_draft(self, *, actor, work_type_id, version_id):
        if not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID):
            raise ConstructionOnboardingValidationError("Exact work-type and draft UUIDs are required.")
        async with self.authorizer._operation(actor, write=False) as transaction:
            return await self._read_draft(
                actor=actor, work_type_id=work_type_id, version_id=version_id, transaction=transaction,
            )

    async def list_work_types(
        self, *, actor, limit=20, after_work_type_id=None, published_only=False,
        include_translations=False, include_classification=False,
    ):
        if (
            type(include_classification) is not bool
            or type(include_translations) is not bool
            or type(published_only) is not bool
            or type(limit) is not int or not 1 <= limit <= 100
            or (after_work_type_id is not None and not isinstance(after_work_type_id, UUID))
        ):
            raise ConstructionOnboardingValidationError("Invalid organization work-type catalog position.")
        async with self.authorizer._operation(actor, write=False) as transaction:
            as_of = self.authorizer._now()
            rows = await self.repository.list_work_types(
                tenant_id=actor.tenant_id, as_of=as_of, limit=limit + 1,
                after_work_type_id=after_work_type_id,
                **({"published_only": True} if published_only else {}),
            )
            await self._recheck(actor, transaction)
            if not isinstance(rows, (list, tuple)) or len(rows) > limit + 1:
                raise ConstructionOnboardingOperationError("Organization work-type catalog page differs.")

            items = tuple(self._catalog_item(row, tenant_id=actor.tenant_id, as_of=as_of) for row in rows)
            if published_only and any(
                not item.work_type.active or item.latest_version is None
                or item.latest_version.status != "PUBLISHED" for item in items
            ):
                raise ConstructionOnboardingOperationError("Published catalog scope differs.")
            ids = [item.work_type.id for item in items]
            if ids != sorted(set(ids)) or (ids and after_work_type_id is not None and ids[0] <= after_work_type_id):
                raise ConstructionOnboardingOperationError("Organization work-type catalog order differs.")
            names = {}
            if include_translations and self.translation_repository is not None:
                fields = []
                for row, item in zip(rows[:limit], items[:limit], strict=True):
                    version = item.latest_version
                    if version is not None and version.status == "PUBLISHED":
                        source = SimpleNamespace(
                            id=version.version_id, version=version.version,
                            source_language=row["source_language"], name=version.name,
                        )
                        fields.append((version.version_id, source, None))
                if fields:
                    translations = ConstructionWorkTypeTranslations(
                        authorizer=self.authorizer, cache=self.translation_repository,
                        translator_factory=self.translator_factory, origin="organization",
                    )
                    names = await translations.read_labels(actor, fields, transaction)
            classifications = {}
            if include_classification:
                try:
                    for row, item in zip(rows[:limit], items[:limit], strict=True):
                        if item.latest_version is None:
                            continue
                        classifications[item.latest_version.version_id] = OrganizationWorkTypeClassification(
                            survey_phase_code=row["survey_phase_code"],
                            category_code=row["category_code"],
                        )
                except (KeyError, ValueError, TypeError):
                    raise ConstructionOnboardingOperationError(
                        "Organization work-type classification differs."
                    ) from None
            return OrganizationWorkTypeCatalogPage(
                localized_names=names, classifications=classifications, items=items[:limit],
                next_position=ids[limit - 1] if len(items) > limit else None,
            )

    def _catalog_item(self, row, *, tenant_id, as_of):
        if row["tenant_id"] != tenant_id:
            raise ConstructionOnboardingOperationError("Work-type catalog organization differs.")
        work_type = self._work_type_identity(row)
        values = {name: row[name] for name in OrganizationWorkTypeCatalogVersion.model_fields}
        if all(value is None for value in values.values()):
            return OrganizationWorkTypeCatalogItem(work_type=work_type, latest_version=None)

        latest = OrganizationWorkTypeCatalogVersion.model_validate(values)
        if (
            latest.status == "DRAFT" and latest.published_at is not None
            or latest.status == "PUBLISHED" and (latest.published_at is None or latest.published_at > as_of)
        ):
            raise ConstructionOnboardingOperationError("Work-type catalog version visibility differs.")
        return OrganizationWorkTypeCatalogItem(work_type=work_type, latest_version=latest)

    async def create_revision(
        self, *, actor, work_type_id, base_version_id, expected_work_type_row_version,
        trace_id=None, manage_transaction=True,
    ):
        if (
            not isinstance(work_type_id, UUID) or not isinstance(base_version_id, UUID)
            or type(expected_work_type_row_version) is not int
            or not 1 <= expected_work_type_row_version <= 2**63 - 1
            or type(manage_transaction) is not bool
        ):
            raise ConstructionOnboardingValidationError("Organization work-type revision request is invalid.")

        async with self.authorizer._operation(actor, write=True) as transaction:
            identity = {"tenant_id": actor.tenant_id, "work_type_id": work_type_id}
            root = await self.repository.lock_work_type(**identity)
            await self._recheck(actor, transaction)
            if root is None:
                raise OrganizationWorkTypePublishedVersionNotFound("Organization work type is unavailable.")
            if (root["tenant_id"], root["id"]) != (actor.tenant_id, work_type_id):
                raise ConstructionOnboardingOperationError("Locked organization work type differs.")
            work_type = self._work_type_identity(root)
            require_expected_row_version(
                actual_row_version=work_type.row_version, expected_row_version=expected_work_type_row_version,
            )

            base = await self._read_published(
                actor=actor, work_type_id=work_type_id, version_id=base_version_id, transaction=transaction,
            )
            maximum = await self.repository.latest_version_number(**identity)
            await self._recheck(actor, transaction)
            if (
                base.work_type != work_type or type(maximum) is not int
                or not base.version.version <= maximum < 2**31 - 1
            ):
                raise ConstructionOnboardingOperationError("Organization work-type version allocation is unavailable.")

            version_id, number = uuid4(), maximum + 1
            definition_keys = set(WorkTypeVersionDefinition.model_fields)
            definition = base.version.model_dump(include=definition_keys)
            parameters = tuple(parameter.model_dump(exclude={"id"}) for parameter in base.parameters)
            saved = await self.repository.insert_draft_version(
                actor=actor, work_type_id=work_type_id, version_id=version_id, version_number=number,
                definition=definition, parameters=parameters,
            )
            await self._recheck(actor, transaction)
            if saved != {
                "id": version_id, "tenant_id": actor.tenant_id, "organization_work_type_id": work_type_id,
                "version": number, "status": "DRAFT", "published_at": None, "row_version": 1,
            }:
                raise ConstructionOnboardingOperationError("Saved organization work-type revision differs.")

            draft = await self._read_draft(
                actor=actor, work_type_id=work_type_id, version_id=version_id, transaction=transaction,
            )
            if (
                draft.work_type != work_type or draft.version.version != number or draft.version.row_version != 1
                or hash_request_payload(draft.version.model_dump(include=definition_keys)) != hash_request_payload(definition)
                or hash_request_payload(tuple(item.model_dump(exclude={"id"}) for item in draft.parameters))
                != hash_request_payload(parameters)
                or {item.id for item in draft.parameters} & {item.id for item in base.parameters}
            ):
                raise ConstructionOnboardingOperationError("Copied organization work-type revision differs.")

            await self.authorizer.audit.record_operation(
                actor=actor, event_type="construction_organization_work_type_draft_created",
                entity_type="organization_work_type", entity_id=work_type_id,
                operation="create_revision", trace_id=trace_id,
                changes=(ConstructionAuditChange("status", None, "DRAFT"),),
                details={
                    "base_version_id": str(base_version_id), "version_id": str(version_id), "version": number,
                    "work_type_row_version": work_type.row_version, "version_row_version": 1,
                    "parameter_count": len(parameters),
                },
            )
            await self._recheck(actor, transaction)
            if manage_transaction:
                await self.authorizer.session.commit()
            return OrganizationWorkTypeRevisionCreated(
                work_type_id=work_type_id, base_version_id=base_version_id, version_id=version_id,
                version=number, work_type_row_version=work_type.row_version, version_row_version=1,
            )

    @staticmethod
    def _work_type_identity(row):
        return OrganizationWorkTypeIdentityState.model_validate({
            name: row[name] for name in OrganizationWorkTypeIdentityState.model_fields
        })

    async def read_published_version(self, *, actor, work_type_id, version_id, include_translations=False):
        if not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID):
            raise ConstructionOnboardingValidationError("Exact work-type and published version UUIDs are required.")
        async with self.authorizer._operation(actor, write=False) as transaction:
            result = await self._read_published(
                actor=actor, work_type_id=work_type_id, version_id=version_id, transaction=transaction,
            )
            if not include_translations or self.translation_repository is None:
                return result
            translations = ConstructionWorkTypeTranslations(
                authorizer=self.authorizer, cache=self.translation_repository,
                translator_factory=self.translator_factory, origin="organization",
            )
            fields = [(None, result.version, None)]
            fields.extend((fact.parameter_code, result.version, fact) for fact in result.parameters)
            labels = await translations.read_labels(actor, fields, transaction)
            localized_name = labels.pop(None, None)
            return replace(result, localized_name=localized_name, localized_parameters=labels)

    async def _read_published(self, *, actor, work_type_id, version_id, transaction):
        as_of = self.authorizer._now()
        result = await self.repository.read_published_version(
            tenant_id=actor.tenant_id, work_type_id=work_type_id, version_id=version_id, as_of=as_of,
        )
        await self._recheck(actor, transaction)
        if result is None:
            raise OrganizationWorkTypePublishedVersionNotFound("Published organization work-type version is unavailable.")
        identity, row, parameters = self._version_parts(
            result, tenant_id=actor.tenant_id, work_type_id=work_type_id, version_id=version_id,
        )
        version = OrganizationWorkTypePublishedVersionState.model_validate({
            name: row[name] for name in OrganizationWorkTypePublishedVersionState.model_fields
        })
        if version.published_at > as_of:
            raise ConstructionOnboardingOperationError("Stored work-type publication is in the future.")
        return OrganizationWorkTypePublishedState(identity, version, parameters)

    def _version_parts(self, result, *, tenant_id, work_type_id, version_id):
        root, version, parameters = result
        if (
            (root["tenant_id"], root["id"]) != (tenant_id, work_type_id)
            or (version["tenant_id"], version["organization_work_type_id"], version["id"])
            != (tenant_id, work_type_id, version_id)
        ):
            raise ConstructionOnboardingOperationError("Stored organization work-type version differs.")

        identity = self._work_type_identity(root)
        facts = tuple(self._parameter_state(row, tenant_id=tenant_id, version_id=version_id) for row in parameters)
        if len({fact.parameter_code for fact in facts}) != len(facts):
            raise ConstructionOnboardingOperationError("Stored work-type parameter codes differ.")
        return identity, version, facts

    async def _read_draft(self, *, actor, work_type_id, version_id, transaction):
        result = await self.repository.read_draft(
            tenant_id=actor.tenant_id, work_type_id=work_type_id, version_id=version_id,
        )
        await self._recheck(actor, transaction)
        if result is None:
            raise OrganizationWorkTypeDraftNotFound("Organization work-type draft is unavailable.")
        identity, row, parameters = self._version_parts(
            result, tenant_id=actor.tenant_id, work_type_id=work_type_id, version_id=version_id,
        )
        version = self._draft_version(row, tenant_id=actor.tenant_id, work_type_id=work_type_id, version_id=version_id)
        return OrganizationWorkTypeDraftState(identity, version, parameters)

    async def create_draft(self, *, actor, payload, trace_id=None, manage_transaction=True):
        if type(payload) is not dict or type(manage_transaction) is not bool:
            raise ConstructionOnboardingValidationError("Organization work-type draft input is invalid.")
        try:
            definition = OrganizationWorkTypeDraftInput.model_validate(payload)
        except ValueError:
            raise ConstructionOnboardingValidationError("Organization work-type draft input is invalid.") from None

        async with self.authorizer._operation(actor, write=True) as transaction:
            await self._require_survey_phase(actor, definition.version.survey_phase_code, transaction)
            source = definition.source_master_work_type_id
            if source is not None:
                as_of = self.authorizer._now()
                row = await self.master_repository.get_latest_version(work_type_id=source, as_of=as_of)
                await self._recheck(actor, transaction)
                if row is None:
                    raise OrganizationWorkTypeSourceUnavailable("Published master work type is unavailable.")
                master = MasterWorkTypeVersionState.model_validate(row)
                if master.work_type_id != source or not master.active or master.published_at > as_of:
                    raise ConstructionOnboardingOperationError("Published master work type differs.")

            work_type_id, version_id = uuid4(), uuid4()
            saved = await self.repository.create_draft(
                actor=actor, work_type_id=work_type_id, version_id=version_id, definition=definition,
            )
            await self._recheck(actor, transaction)
            if saved is None:
                raise OrganizationWorkTypeCodeConflict("Organization work-type code already exists.")
            if saved != (
                {"id": work_type_id, "tenant_id": actor.tenant_id, "row_version": 1},
                {"id": version_id, "tenant_id": actor.tenant_id, "organization_work_type_id": work_type_id,
                 "version": 1, "status": "DRAFT", "published_at": None, "row_version": 1},
            ):
                raise ConstructionOnboardingOperationError("Saved organization work-type draft differs.")

            await self.authorizer.audit.record_operation(
                actor=actor, event_type="construction_organization_work_type_draft_created",
                entity_type="organization_work_type", entity_id=work_type_id,
                operation="create_draft", trace_id=trace_id,
                changes=(ConstructionAuditChange("status", None, "DRAFT"),),
                details={
                    "code": definition.code, "version_id": str(version_id), "version": 1,
                    "work_type_row_version": 1, "version_row_version": 1,
                    "parameter_count": len(definition.parameters),
                    "source_master_work_type_id": None if source is None else str(source),
                },
            )
            await self._recheck(actor, transaction)
            if manage_transaction:
                await self.authorizer.session.commit()
            return OrganizationWorkTypeDraftCreated(
                work_type_id=work_type_id, version_id=version_id, version=1,
                work_type_row_version=1, version_row_version=1,
            )


def build_construction_organization_work_type_service(*, session, now_provider=None):
    from database.repositories.construction.construction_organization_work_types import (
        ConstructionOrganizationWorkTypeRepository,
    )

    catalog = build_construction_master_work_type_service(session=session, now_provider=now_provider)
    return ConstructionOrganizationWorkTypeService(
        repository=ConstructionOrganizationWorkTypeRepository(session),
        master_repository=catalog.repository, authorizer=catalog.authorizer,
        translation_repository=catalog.translation_repository, translator_factory=catalog.translator_factory,
    )

# CON_039A_ORGANIZATION_WORK_TYPE_PHASE_V1

# CON_039C_VALIDATE_PARAMETER_CONDITIONS_AT_PUBLICATION_V1

# CON_039C_VALIDATE_PARAMETER_SCHEMAS_AT_PUBLICATION_V1

# CON_039_TELEGRAM_QUESTION_BINDING_V1
