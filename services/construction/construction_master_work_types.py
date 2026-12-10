'''Authorized master work-type reads for the organization settings surface.'''
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import json
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, field_validator

from services.construction.construction_areas import CONSTRUCTION_PROJECT_AREA_TYPES
from services.construction.construction_audit import ConstructionAuditChange
from services.construction.construction_elements import CONSTRUCTION_AREA_ELEMENT_TYPES
from services.construction.construction_content_translation import ConstructionContentTranslator
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError,
    ConstructionOnboardingService,
    ConstructionOnboardingStateConflictError,
    ConstructionOnboardingValidationError,
)
from services.construction.construction_organization_template_definitions import matches_question_condition
from services.construction.construction_starter_template_definitions import (
    PHASES, normalize_survey_answer, validate_question_condition,
)
from services.construction.construction_units import require_construction_unit
from services.construction.construction_work_type_translations import ConstructionWorkTypeTranslations


class ConstructionMasterWorkTypeValidationError(ConstructionOnboardingValidationError):
    pass


class ConstructionMasterWorkTypeNotFoundError(ConstructionOnboardingStateConflictError):
    pass


class ConstructionMasterWorkTypeOperationError(ConstructionOnboardingOperationError):
    pass


class WorkTypeVersionDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    category_code: str
    survey_phase_code: str
    name: str
    source_language: str = Field(max_length=10, pattern=r"^[a-z]{2,3}([-_][A-Za-z0-9]{2,6})?$")
    applicable_area_types: list[str]
    applicable_element_types: list[str]
    appearance_rule: JsonValue
    structural_risk: Literal["NONE", "POTENTIAL", "STRUCTURAL"]
    requires_engineer_rule: JsonValue
    requires_design_rule: JsonValue
    photo_policy: Literal["NONE", "OPTIONAL", "REQUIRED"]

    @field_validator("category_code", "name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Text is required.")
        return value

    @field_validator("survey_phase_code")
    @classmethod
    def known_phase(cls, value):
        if value not in PHASES:
            raise ValueError("Unknown survey phase.")
        return value

    @field_validator("applicable_area_types")
    @classmethod
    def known_areas(cls, value):
        if not CONSTRUCTION_PROJECT_AREA_TYPES.issuperset(value):
            raise ValueError("Unknown area type.")
        return value

    @field_validator("applicable_element_types")
    @classmethod
    def known_elements(cls, value):
        if not CONSTRUCTION_AREA_ELEMENT_TYPES.issuperset(value):
            raise ValueError("Unknown element type.")
        return value


class MasterWorkTypeVersionState(WorkTypeVersionDefinition):
    work_type_id: UUID
    version_id: UUID
    code: str
    active: bool
    version: int = Field(ge=1, le=2**31 - 1)
    published_at: AwareDatetime

    @field_validator("code")
    @classmethod
    def nonblank_code(cls, value):
        if not value.strip():
            raise ValueError("Text is required.")
        return value


class WorkTypeParameterDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    parameter_code: str
    label: str
    value_type: Literal[
        "NUMBER", "BOOLEAN", "TEXT", "SINGLE_CHOICE", "MULTI_CHOICE", "ELEMENT", "PHOTO", "DOCUMENT",
    ]
    unit_code: str | None
    source: Literal["MEASURED", "DERIVED", "PROJECT", "USER_CONFIRMATION"]
    required_rule: JsonValue
    show_if: JsonValue
    validation_schema: JsonValue
    sort_order: int

    @field_validator("parameter_code", "label")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Text is required.")
        return value

    @field_validator("unit_code")
    @classmethod
    def known_unit(cls, value):
        if value is not None:
            require_construction_unit(value)
        return value

    @field_validator("required_rule", "validation_schema")
    @classmethod
    def explicit_json(cls, value):
        if value is None:
            raise ValueError("An explicit JSON value is required.")
        return value


class MasterWorkTypeParameterState(WorkTypeParameterDefinition):
    id: UUID
    work_type_version_id: UUID


class MasterWorkTypePreference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    enabled: bool
    display_order: int | None = Field(default=None, ge=-(2**31), le=2**31 - 1)
    preferred: bool | None = None
    label_override: str | None = None
    row_version: int | None = Field(default=None, ge=1, le=2**63 - 1)

    @field_validator("label_override")
    @classmethod
    def nonblank_override(cls, value):
        if value is not None and (not value.strip() or "\x00" in value):
            raise ValueError("A stored name override must be nonblank.")
        return value


@dataclass(frozen=True)
class MasterWorkTypeCursor:
    tenant_id: UUID
    user_id: UUID
    after_work_type_id: UUID


@dataclass(frozen=True)
class MasterWorkTypePage:
    items: tuple[MasterWorkTypeVersionState, ...]
    next_cursor: MasterWorkTypeCursor | None
    preferences: dict[UUID, MasterWorkTypePreference]
    localized_names: dict[UUID, str] = field(default_factory=dict)


def validate_work_type_parameter_conditions(
    parameters: Iterable[WorkTypeParameterDefinition],
) -> None:
    """Check conditions in the order used by the survey question contract."""
    previous = {}
    for parameter in parameters:
        code = parameter.parameter_code
        try:
            if parameter.show_if is not None:
                validate_question_condition(parameter.show_if, previous)
            if type(parameter.required_rule) is not bool:
                validate_question_condition(parameter.required_rule, previous)
        except (ValueError, ArithmeticError):
            raise ConstructionOnboardingValidationError(
                f"Invalid condition for work-type parameter {code}."
            ) from None
        previous[code] = SimpleNamespace(question_type=parameter.value_type, options=None)


@dataclass(frozen=True)
class MissingWorkTypeQuestion:
    parameter: WorkTypeParameterDefinition
    required: bool


@dataclass(frozen=True)
class WorkTypeMeasurementSnapshot:
    work_type_source: Literal["MASTER", "ORGANIZATION"]
    work_type_id: UUID
    work_type_version_id: UUID
    work_type_name_snapshot: str
    _parameter_schema_json: str = field(repr=False)

    @classmethod
    def capture(
        cls, *, work_type_source, work_type_id, work_type_version_id, version, parameters,
    ):
        definition_fields = set(WorkTypeParameterDefinition.model_fields)
        schema = [parameter.model_dump(mode="json", include=definition_fields) for parameter in parameters]
        return cls(
            work_type_source=work_type_source,
            work_type_id=work_type_id,
            work_type_version_id=work_type_version_id,
            work_type_name_snapshot=version.name,
            _parameter_schema_json=json.dumps(schema, ensure_ascii=False, allow_nan=False),
        )

    @property
    def parameter_schema_snapshot(self):
        return json.loads(self._parameter_schema_json)

    def question_parameters(
        self, additional_parameters: tuple[WorkTypeParameterDefinition, ...] = (),
    ) -> tuple[WorkTypeParameterDefinition, ...]:
        """Merge base parameters with facts from the selected technology version."""
        if not isinstance(additional_parameters, (list, tuple)) or any(
            not isinstance(parameter, WorkTypeParameterDefinition) for parameter in additional_parameters
        ):
            raise ConstructionOnboardingValidationError("Typed technology fact parameters are required.")

        base = tuple(
            WorkTypeParameterDefinition.model_validate(payload) for payload in self.parameter_schema_snapshot
        )
        base_codes = {parameter.parameter_code for parameter in base}
        definition_fields = set(WorkTypeParameterDefinition.model_fields)
        additions = {}
        for parameter in sorted(additional_parameters, key=lambda item: item.sort_order):
            code = parameter.parameter_code
            if code in base_codes:
                continue
            definition = WorkTypeParameterDefinition.model_validate(
                parameter.model_dump(mode="json", include=definition_fields),
            )
            if code in additions and additions[code] != definition:
                raise ConstructionOnboardingValidationError("Conflicting technology fact parameters.")
            additions.setdefault(code, definition)
        return (*base, *additions.values())

    def missing_questions(
        self, known_facts: Mapping[str, object], *,
        additional_parameters: tuple[WorkTypeParameterDefinition, ...] = (),
    ) -> tuple[MissingWorkTypeQuestion, ...]:
        """Project unanswered questions from the merged contract and normalized facts."""
        if not isinstance(known_facts, Mapping):
            raise ConstructionOnboardingValidationError("Known facts must be keyed by parameter code.")

        parameters = self.question_parameters(additional_parameters)
        validate_work_type_parameter_conditions(parameters)
        visible_answers = {}
        missing = []
        for parameter in parameters:
            code, kind = parameter.parameter_code, parameter.value_type
            show_if, required_rule = parameter.show_if, parameter.required_rule
            if show_if is not None and not matches_question_condition(show_if, visible_answers):
                continue

            answer = normalize_survey_answer(
                kind, known_facts.get(code), schemas=(parameter.validation_schema,),
            )
            if answer is not None:
                visible_answers[code] = (kind, answer)
                continue
            required = (
                required_rule if type(required_rule) is bool
                else matches_question_condition(required_rule, visible_answers)
            )
            missing.append(MissingWorkTypeQuestion(parameter, required))
        return tuple(missing)

    def as_item_values(self):
        return {
            "work_type_source": self.work_type_source,
            "work_type_id": self.work_type_id,
            "work_type_version_id": self.work_type_version_id,
            "work_type_name_snapshot": self.work_type_name_snapshot,
            "parameter_schema_snapshot": self.parameter_schema_snapshot,
        }


@dataclass(frozen=True)
class MasterWorkTypeContract:
    version: MasterWorkTypeVersionState
    parameters: tuple[MasterWorkTypeParameterState, ...]
    localized_name: str | None = None
    localized_parameters: dict[str, str] = field(default_factory=dict)

    def measurement_snapshot(self):
        return WorkTypeMeasurementSnapshot.capture(
            work_type_source="MASTER", work_type_id=self.version.work_type_id,
            work_type_version_id=self.version.version_id, version=self.version,
            parameters=self.parameters,
        )


@dataclass(frozen=True)
class MasterWorkTypePreferenceUpdate:
    preference: MasterWorkTypePreference
    changed: bool


PREFERENCE_FIELDS = ("enabled", "display_order", "preferred", "label_override")


class ConstructionMasterWorkTypeService:
    def __init__(
        self, *, session, repository, settings_repository, authorizer,
        translation_repository=None, translator_factory=None,
    ):
        if (
            not isinstance(authorizer, ConstructionOnboardingService)
            or authorizer.session is not session or getattr(repository, "session", None) is not session
            or getattr(settings_repository, "session", None) is not session
            or not callable(getattr(settings_repository, "list_settings", None))
            or any(not callable(getattr(repository, name, None))
                   for name in ("list_latest", "get_latest_version", "get_version", "list_parameters"))
        ):
            raise ValueError("Master catalog requires shared-session settings authority.")
        self.repository, self.authorizer = repository, authorizer
        self.settings_repository = settings_repository
        if translation_repository is not None and translation_repository.session is not session:
            raise ValueError("Master catalog translations require the shared session.")
        self.translation_repository = translation_repository
        self.translator_factory = translator_factory

    async def _recheck(self, actor, transaction):
        self.authorizer._same_transaction(transaction)
        await self.authorizer._authorize(actor)
        self.authorizer._same_transaction(transaction)

    async def _preferences(self, actor, transaction, work_type_ids):
        if not work_type_ids:
            return {}
        rows = await self.settings_repository.list_settings(
            tenant_id=actor.tenant_id, work_type_ids=work_type_ids,
        )
        await self._recheck(actor, transaction)

        if not isinstance(rows, (tuple, list)) or len(rows) > len(work_type_ids):
            raise ConstructionMasterWorkTypeOperationError("Organization work-type settings differ.")
        preferences = {identifier: MasterWorkTypePreference(enabled=True) for identifier in work_type_ids}
        seen = set()
        try:
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError()
                identifier = row["master_work_type_id"]
                if (
                    row["tenant_id"] != actor.tenant_id or identifier not in preferences
                    or identifier in seen or row["row_version"] is None
                ):
                    raise ValueError()
                preferences[identifier] = MasterWorkTypePreference.model_validate({
                    name: value for name, value in row.items()
                    if name not in ("tenant_id", "master_work_type_id")
                })
                seen.add(identifier)
        except (KeyError, TypeError, ValueError):
            raise ConstructionMasterWorkTypeOperationError("Organization work-type settings differ.") from None
        return preferences

    @staticmethod
    def _version(row, as_of):
        try:
            result = MasterWorkTypeVersionState.model_validate(row)
            if result.published_at > as_of:
                raise ValueError("Publication is in the future.")
            return result
        except (TypeError, ValueError):
            raise ConstructionMasterWorkTypeOperationError("Stored work-type version is invalid.") from None

    @staticmethod
    def _parameters(rows, version_id):
        try:
            if not isinstance(rows, (list, tuple)):
                raise ValueError()
            states = tuple(MasterWorkTypeParameterState.model_validate(row) for row in rows)
            orders = [item.sort_order for item in states]
            if (
                any(item.work_type_version_id != version_id for item in states)
                or len({item.id for item in states}) != len(states)
                or len({item.parameter_code for item in states}) != len(states)
                or orders != sorted(orders)
            ):
                raise ValueError()
            return states
        except (TypeError, ValueError):
            raise ConstructionMasterWorkTypeOperationError("Stored work-type parameters are invalid.") from None

    async def _localized_labels(self, actor, fields, transaction):
        translations = ConstructionWorkTypeTranslations(
            authorizer=self.authorizer, cache=self.translation_repository,
            translator_factory=self.translator_factory, origin="master",
        )
        return await translations.read_labels(actor, fields, transaction)

    async def list_latest(self, *, actor, limit=20, after=None, include_translations=False):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ConstructionMasterWorkTypeValidationError("Catalog limit must be from 1 to 100.")
        if after is not None and (
            not isinstance(after, MasterWorkTypeCursor)
            or not isinstance(after.after_work_type_id, UUID)
            or (after.tenant_id, after.user_id)
            != (getattr(actor, "tenant_id", None), getattr(actor, "user_id", None))
        ):
            raise ConstructionMasterWorkTypeValidationError("Catalog cursor context differs.")
        position = None if after is None else after.after_work_type_id
        async with self.authorizer._operation(actor, write=False) as transaction:
            as_of = self.authorizer._now()
            rows = await self.repository.list_latest(limit=limit + 1, as_of=as_of, after_work_type_id=position)
            await self._recheck(actor, transaction)
            if not isinstance(rows, (list, tuple)) or len(rows) > limit + 1:
                raise ConstructionMasterWorkTypeOperationError("Catalog page is invalid.")
            states = tuple(self._version(row, as_of) for row in rows)
            ids = [item.work_type_id for item in states]
            if (
                ids != sorted(set(ids)) or len({item.code for item in states}) != len(states)
                or any(not item.active for item in states)
                or position is not None and ids and ids[0] <= position
            ):
                raise ConstructionMasterWorkTypeOperationError("Catalog page identity or order differs.")
            items = states[:limit]
            cursor = None
            if len(states) > limit:
                cursor = MasterWorkTypeCursor(actor.tenant_id, actor.user_id, items[-1].work_type_id)
            preferences = await self._preferences(actor, transaction, tuple(item.work_type_id for item in items))
            localized_names = {}
            if include_translations and self.translation_repository is not None:
                localized_names = await self._localized_labels(
                    actor, ((item.version_id, item, None) for item in items), transaction,
                )
            return MasterWorkTypePage(items, cursor, preferences, localized_names)

    async def get_version(self, *, actor, work_type_id, version_id, include_translations=False):
        if not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID):
            raise ConstructionMasterWorkTypeValidationError("Exact work-type and version UUIDs are required.")
        return await self._read_contract(
            actor=actor, work_type_id=work_type_id, version_id=version_id,
            require_active=False, include_translations=include_translations,
        )

    async def resolve_binding(
        self, *, actor, work_type_source, work_type_id, work_type_version_policy,
        pinned_work_type_version_id=None,
    ):
        if work_type_source != "MASTER" or not isinstance(work_type_id, UUID):
            raise ConstructionMasterWorkTypeValidationError("A canonical MASTER work type is required.")
        if work_type_version_policy == "CURRENT_PUBLISHED":
            if pinned_work_type_version_id is not None:
                raise ConstructionMasterWorkTypeValidationError("Current publication does not use a pinned UUID.")
        elif work_type_version_policy != "PINNED" or not isinstance(pinned_work_type_version_id, UUID):
            raise ConstructionMasterWorkTypeValidationError("A valid work-type version policy is required.")
        return await self._read_contract(
            actor=actor, work_type_id=work_type_id, version_id=pinned_work_type_version_id,
            require_active=True,
        )

    @staticmethod
    def _stored_setting(row, tenant_id, work_type_id):
        try:
            if (
                row["tenant_id"] != tenant_id or row["master_work_type_id"] != work_type_id
                or not isinstance(row["id"], UUID) or row["row_version"] is None
            ):
                raise ValueError()
            state = MasterWorkTypePreference.model_validate({
                name: value for name, value in row.items()
                if name not in ("id", "tenant_id", "master_work_type_id")
            })
            return row["id"], state
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ConstructionMasterWorkTypeOperationError("Stored work-type settings differ.") from None

    async def update_preference(
        self, *, actor, work_type_id, expected_row_version, fields,
        trace_id=None, manage_transaction=True,
    ):
        if (
            not isinstance(work_type_id, UUID) or type(manage_transaction) is not bool
            or type(fields) is not dict or not fields.keys() <= set(PREFERENCE_FIELDS)
            or expected_row_version is not None and (
                type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1
            )
        ):
            raise ConstructionMasterWorkTypeValidationError("Work-type settings request is invalid.")
        fields = fields.copy()
        defaults = MasterWorkTypePreference(enabled=True)
        try:
            MasterWorkTypePreference.model_validate(defaults.model_dump() | fields)
        except ValueError:
            raise ConstructionMasterWorkTypeValidationError("Work-type settings fields are invalid.") from None

        async with self.authorizer._operation(actor, write=True) as transaction:
            as_of = self.authorizer._now()
            row = await self.repository.get_latest_version(work_type_id=work_type_id, as_of=as_of)
            await self._recheck(actor, transaction)
            if row is None:
                raise ConstructionMasterWorkTypeNotFoundError("Published work type is unavailable.")
            version = self._version(row, as_of)
            if version.work_type_id != work_type_id or not version.active:
                raise ConstructionMasterWorkTypeOperationError("Current work type differs.")

            identity = {"tenant_id": actor.tenant_id, "work_type_id": work_type_id}
            current = await self.settings_repository.get_setting(**identity)
            await self._recheck(actor, transaction)
            setting_id, before = (
                (None, defaults) if current is None else self._stored_setting(current, **identity)
            )
            if before.row_version != expected_row_version:
                raise ConstructionRowVersionConflictError()
            changes = {
                name: value for name, value in fields.items() if getattr(before, name) != value
            }
            if not changes:
                if manage_transaction:
                    await self.authorizer.session.commit()
                return MasterWorkTypePreferenceUpdate(before, changed=False)
            if before.row_version == 2**63 - 1:
                raise ConstructionMasterWorkTypeOperationError("Work-type settings version is exhausted.")

            next_version = (before.row_version or 0) + 1
            desired = before.model_dump() | changes
            if setting_id is None:
                setting_id = uuid4()
                stored = await self.settings_repository.create_setting(
                    **identity, setting_id=setting_id, user_id=actor.user_id,
                    fields={name: desired[name] for name in PREFERENCE_FIELDS},
                )
            else:
                stored = await self.settings_repository.update_setting(
                    **identity, expected_row_version=expected_row_version, fields=changes,
                )
            await self._recheck(actor, transaction)
            if stored is None:
                raise ConstructionRowVersionConflictError()
            actual_id, after = self._stored_setting(stored, **identity)
            if actual_id != setting_id or after.model_dump() != (desired | {"row_version": next_version}):
                raise ConstructionMasterWorkTypeOperationError("Saved work-type settings differ.")

            await self.authorizer.audit.record_operation(
                actor=actor, event_type="construction_work_type_settings_updated",
                entity_type="organization_work_type_setting", entity_id=setting_id,
                operation="create" if current is None else "update", trace_id=trace_id,
                changes=tuple(
                    ConstructionAuditChange(name, getattr(before, name), changes[name])
                    for name in PREFERENCE_FIELDS if name in changes
                ),
                details={
                    "master_work_type_id": str(work_type_id), "row_version": after.row_version,
                    "previous_row_version": before.row_version,
                },
            )
            await self._recheck(actor, transaction)
            if manage_transaction:
                await self.authorizer.session.commit()
            return MasterWorkTypePreferenceUpdate(after, changed=True)

    async def _read_contract(
        self, *, actor, work_type_id, version_id, require_active, include_translations=False,
    ):
        async with self.authorizer._operation(actor, write=False) as transaction:
            as_of = self.authorizer._now()
            if version_id is None:
                row = await self.repository.get_latest_version(work_type_id=work_type_id, as_of=as_of)
            else:
                row = await self.repository.get_version(
                    work_type_id=work_type_id, version_id=version_id, as_of=as_of,
                )
            await self._recheck(actor, transaction)
            if row is None:
                raise ConstructionMasterWorkTypeNotFoundError("Published work-type version is unavailable.")
            version = self._version(row, as_of)
            if version.work_type_id != work_type_id or (
                version_id is not None and version.version_id != version_id
            ):
                raise ConstructionMasterWorkTypeOperationError("Work-type version identity differs.")
            if require_active and not version.active:
                raise ConstructionMasterWorkTypeNotFoundError("Published work-type version is unavailable.")
            if require_active:
                preferences = await self._preferences(actor, transaction, (work_type_id,))
                if not preferences[work_type_id].enabled:
                    raise ConstructionMasterWorkTypeNotFoundError("Published work-type version is unavailable.")
            rows = await self.repository.list_parameters(
                work_type_id=work_type_id, version_id=version.version_id, as_of=as_of,
            )
            await self._recheck(actor, transaction)
            parameters = self._parameters(rows, version.version_id)
            if not include_translations or self.translation_repository is None:
                return MasterWorkTypeContract(version, parameters)
            fields = [(None, version, None)]
            fields.extend((parameter.parameter_code, version, parameter) for parameter in parameters)
            labels = await self._localized_labels(actor, fields, transaction)
            localized_name = labels.pop(None, None)
            return MasterWorkTypeContract(version, parameters, localized_name, labels)


def build_construction_master_work_type_service(*, session, now_provider=None):
    from database.repositories.construction import ConstructionAccessRepository
    from database.repositories.construction.construction_content_translations import (
        ConstructionContentTranslationRepository,
    )
    from database.repositories.construction.construction_master_work_types import ConstructionMasterWorkTypeRepository
    from database.repositories.construction.construction_onboarding import ConstructionOnboardingRepository
    from database.repositories.construction.construction_organization_work_type_settings import (
        ConstructionOrganizationWorkTypeSettingsRepository,
    )
    from database.repositories.event import EventRepository
    from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository
    from services.translation import LibreTranslateProvider

    def translator_factory():
        return ConstructionContentTranslator(provider=LibreTranslateProvider(), now_provider=now_provider)

    authorizer = ConstructionOnboardingService(
        session=session, repository=ConstructionOnboardingRepository(session),
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session), now_provider=now_provider,
    )
    return ConstructionMasterWorkTypeService(
        session=session, repository=ConstructionMasterWorkTypeRepository(session),
        settings_repository=ConstructionOrganizationWorkTypeSettingsRepository(session), authorizer=authorizer,
        translation_repository=ConstructionContentTranslationRepository(session),
        translator_factory=translator_factory,
    )

# CON_038_SURVEY_NUMERIC_AND_BOOLEAN_ANSWERS_V1

# CON_038_TEXT_DATE_CHOICE_ELEMENT_ANSWERS_V1

# CON_039C_VALIDATE_PARAMETER_CONDITIONS_AT_PUBLICATION_V1
