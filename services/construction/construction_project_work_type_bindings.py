"""Resolve template work-type bindings for a project using the published catalogs."""
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from services.construction.construction_grants import ConstructionAccessContextResolver
from services.construction.construction_master_work_types import (
    ConstructionMasterWorkTypeService, MasterWorkTypeContract, WorkTypeMeasurementSnapshot,
)
from services.construction.construction_organization_work_types import (
    OrganizationWorkTypeDraftParameterState, OrganizationWorkTypeIdentityState,
    OrganizationWorkTypePublishedState, OrganizationWorkTypePublishedVersionState,
)
from services.construction.construction_organization_templates import (
    OrganizationTemplateVersionState, _assemble, _summary,
)
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)
from services.construction.construction_project_read import ConstructionProjectReadService
from services.construction.construction_projects import ConstructionProjectNotFoundError


class WorkTypeBindingValidationError(ValueError):
    pass


class WorkTypeBindingUnavailable(Exception):
    pass


class WorkTypeBindingOperationError(Exception):
    pass


@dataclass(frozen=True)
class PreparedSurveyTemplate:
    template: OrganizationTemplateVersionState
    work_type_bindings: tuple[tuple[UUID, WorkTypeMeasurementSnapshot], ...]


class ConstructionProjectWorkTypeBindingService:
    def __init__(
        self, *, session, master_repository, organization_repository, settings_repository,
        access_repository, project_repository, now_provider=None, template_repository=None,
    ):
        if session is None or any(
            getattr(repository, "session", None) is not session
            for repository in (
                master_repository, organization_repository, settings_repository, access_repository, project_repository,
            )
        ):
            raise ValueError("Work-type bindings require shared-session repositories.")
        if template_repository is not None and getattr(template_repository, "session", None) is not session:
            raise ValueError("Survey template reads require the same Construction session.")
        self.session = session
        self.templates = template_repository
        self.master = master_repository
        self.organization = organization_repository
        self.settings = settings_repository
        self.access = access_repository
        self.projects = ConstructionProjectReadService(repository=project_repository)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.resolver = ConstructionAccessContextResolver(repository=access_repository, now_provider=self._now)

    def _now(self):
        value = self.now_provider()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise WorkTypeBindingOperationError("Work-type binding clock must be aware.")
        return value.astimezone(timezone.utc)

    def _same_transaction(self, transaction):
        if (
            transaction is None or self.session.get_transaction() is not transaction
            or not self.session.in_transaction() or self.session.get_nested_transaction() is not None
        ):
            raise WorkTypeBindingOperationError("Work-type resolution requires an active outer transaction.")

    async def _authorize(self, *, actor, project_id, transaction):
        self._same_transaction(transaction)
        if await self.access.has_active_platform_membership(
            tenant_id=actor.tenant_id, user_id=actor.user_id,
        ) is not True:
            raise ConstructionPermissionDeniedError("Work-type binding membership is unavailable.")
        context = await self.resolver.resolve(actor=actor)
        require_construction_access(
            actor=actor, access_context=context, permission_code="construction.measurements.edit",
            project_id=project_id,
        )
        await self.projects.get_project(actor=actor, access_context=context, project_id=project_id)
        self._same_transaction(transaction)

    async def resolve(
        self, *, actor, project_id, work_type_source, work_type_id, work_type_version_policy,
        pinned_work_type_version_id=None,
    ):
        self._require_actor(actor)
        if (
            not isinstance(project_id, UUID) or not isinstance(work_type_id, UUID)
            or work_type_source not in ("MASTER", "ORGANIZATION")
            or work_type_version_policy not in ("CURRENT_PUBLISHED", "PINNED")
            or (work_type_version_policy == "PINNED" and not isinstance(pinned_work_type_version_id, UUID))
            or (work_type_version_policy == "CURRENT_PUBLISHED" and pinned_work_type_version_id is not None)
        ):
            raise WorkTypeBindingValidationError("Invalid work-type binding.")

        try:
            transaction = self.session.get_transaction()
            with self.session.no_autoflush:
                authorization = {"actor": actor, "project_id": project_id, "transaction": transaction}
                await self._authorize(**authorization)
                lookup = {
                    "tenant_id": actor.tenant_id, "work_type_id": work_type_id,
                    "version_id": pinned_work_type_version_id, "as_of": self._now(),
                }
                contract = await self._read_binding(work_type_source, **lookup)
                await self._authorize(**authorization)
                if contract is None:
                    raise WorkTypeBindingUnavailable("Published work-type binding is unavailable.")
                return contract.measurement_snapshot()
        except (
            ConstructionPermissionDeniedError, ConstructionScopeDeniedError, ConstructionProjectNotFoundError,
            WorkTypeBindingOperationError, WorkTypeBindingUnavailable,
        ):
            raise
        except Exception:
            raise WorkTypeBindingOperationError("Work-type binding resolution failed.") from None

    @staticmethod
    def _require_actor(actor):
        if (
            getattr(actor, "status", None) != "active"
            or not isinstance(getattr(actor, "tenant_id", None), UUID)
            or not isinstance(getattr(actor, "user_id", None), UUID)
        ):
            raise ConstructionPermissionDeniedError("Work-type binding identity is unavailable.")

    async def _read_binding(self, source, **lookup):
        if source == "MASTER":
            return await self._read_master(**lookup)
        return await self._read_organization(**lookup)

    async def prepare_template(self, *, actor, project_id, template_version_id):
        """Resolve active bindings for one exact published template in the caller transaction."""
        self._require_actor(actor)
        if not isinstance(project_id, UUID) or not isinstance(template_version_id, UUID):
            raise WorkTypeBindingValidationError("Exact project and template version UUIDs are required.")
        if self.templates is None:
            raise WorkTypeBindingOperationError("Survey template repository is unavailable.")

        try:
            transaction = self.session.get_transaction()
            with self.session.no_autoflush:
                authority = {"actor": actor, "project_id": project_id, "transaction": transaction}
                await self._authorize(**authority)
                as_of = self._now()
                identity = {"tenant_id": actor.tenant_id, "version_id": template_version_id}
                header = await self.templates.get_version_header(**identity, as_of=as_of)
                self._same_transaction(transaction)
                if header is None:
                    await self._authorize(**authority)
                    raise WorkTypeBindingUnavailable("Published survey template is unavailable.")
                summary = _summary(header, tenant_id=actor.tenant_id, as_of=as_of, requested_id=template_version_id)
                if not summary.active:
                    await self._authorize(**authority)
                    raise WorkTypeBindingUnavailable("Published survey template is unavailable.")
                content = await self.templates.get_content(**identity)
                self._same_transaction(transaction)
                template = _assemble(header, content, summary=summary)

                snapshots, bindings = {}, []
                for section, section_ref in zip(template.definition.payload()["sections"], template.sections, strict=True):
                    if not section["active"]:
                        continue
                    for question, ref in zip(section["questions"], section_ref.questions, strict=True):
                        source = question["work_type_source"]
                        if not question["active"] or source is None:
                            continue
                        work_type_id = UUID(question["work_type_id"])
                        pinned = question["pinned_work_type_version_id"]
                        version_id = None if pinned is None else UUID(pinned)
                        key = (source, work_type_id, version_id)
                        if key not in snapshots:
                            contract = await self._read_binding(
                                source, tenant_id=actor.tenant_id, work_type_id=work_type_id,
                                version_id=version_id, as_of=as_of,
                            )
                            self._same_transaction(transaction)
                            if contract is None:
                                await self._authorize(**authority)
                                raise WorkTypeBindingUnavailable("A template work-type binding is unavailable.")
                            snapshots[key] = contract.measurement_snapshot()
                        bindings.append((ref.id, snapshots[key]))
                await self._authorize(**authority)
                return PreparedSurveyTemplate(template, tuple(bindings))
        except (
            ConstructionPermissionDeniedError, ConstructionScopeDeniedError, ConstructionProjectNotFoundError,
            WorkTypeBindingOperationError, WorkTypeBindingUnavailable,
        ):
            raise
        except Exception:
            raise WorkTypeBindingOperationError("Survey template preparation failed.") from None

    async def _read_master(self, *, tenant_id, work_type_id, version_id, as_of):
        if version_id is None:
            row = await self.master.get_latest_version(work_type_id=work_type_id, as_of=as_of)
        else:
            row = await self.master.get_version(work_type_id=work_type_id, version_id=version_id, as_of=as_of)
        if row is None:
            return None
        version = ConstructionMasterWorkTypeService._version(row, as_of)
        if version.work_type_id != work_type_id or (version_id is not None and version.version_id != version_id):
            raise WorkTypeBindingOperationError("Stored master work-type identity differs.")
        if not version.active:
            return None

        settings = await self.settings.list_settings(tenant_id=tenant_id, work_type_ids=(work_type_id,))
        if settings:
            if len(settings) != 1:
                raise WorkTypeBindingOperationError("Stored work-type settings differ.")
            setting = settings[0]
            if (
                (setting["tenant_id"], setting["master_work_type_id"]) != (tenant_id, work_type_id)
                or type(setting["enabled"]) is not bool
            ):
                raise WorkTypeBindingOperationError("Stored work-type settings differ.")
            if not setting["enabled"]:
                return None

        rows = await self.master.list_parameters(work_type_id=work_type_id, version_id=version.version_id, as_of=as_of)
        return MasterWorkTypeContract(version, ConstructionMasterWorkTypeService._parameters(rows, version.version_id))

    async def _read_organization(self, *, tenant_id, work_type_id, version_id, as_of):
        scope = {"tenant_id": tenant_id, "work_type_id": work_type_id, "as_of": as_of}
        if version_id is None:
            result = await self.organization.read_latest_published_version(**scope)
        else:
            result = await self.organization.read_published_version(**scope, version_id=version_id)
        if result is None:
            return None
        root, row, parameters = result
        identity = OrganizationWorkTypeIdentityState.model_validate(
            {field: root[field] for field in OrganizationWorkTypeIdentityState.model_fields},
        )
        version = OrganizationWorkTypePublishedVersionState.model_validate(
            {field: row[field] for field in OrganizationWorkTypePublishedVersionState.model_fields},
        )
        if (
            (root["tenant_id"], identity.id) != (tenant_id, work_type_id)
            or (row["tenant_id"], row["organization_work_type_id"]) != (tenant_id, work_type_id)
            or (version_id is not None and version.id != version_id) or version.published_at > as_of
            or any(
                (item["tenant_id"], item["organization_work_type_version_id"]) != (tenant_id, version.id)
                for item in parameters
            )
        ):
            raise WorkTypeBindingOperationError("Stored organization work-type identity differs.")
        if not identity.active:
            return None
        facts = tuple(
            OrganizationWorkTypeDraftParameterState.model_validate(
                {field: item[field] for field in OrganizationWorkTypeDraftParameterState.model_fields},
            )
            for item in parameters
        )
        if len({fact.parameter_code for fact in facts}) != len(facts):
            raise WorkTypeBindingOperationError("Stored organization work-type parameters differ.")
        return OrganizationWorkTypePublishedState(identity, version, facts)


def build_construction_project_work_type_binding_service(session):
    from database.repositories.construction.construction_organization_templates import (
        ConstructionOrganizationTemplateRepository,
    )
    from database.repositories.construction import ConstructionAccessRepository, ConstructionProjectRepository
    from database.repositories.construction.construction_master_work_types import ConstructionMasterWorkTypeRepository
    from database.repositories.construction.construction_organization_work_type_settings import (
        ConstructionOrganizationWorkTypeSettingsRepository,
    )
    from database.repositories.construction.construction_organization_work_types import (
        ConstructionOrganizationWorkTypeRepository,
    )

    return ConstructionProjectWorkTypeBindingService(
        session=session, master_repository=ConstructionMasterWorkTypeRepository(session),
        organization_repository=ConstructionOrganizationWorkTypeRepository(session),
        settings_repository=ConstructionOrganizationWorkTypeSettingsRepository(session),
        access_repository=ConstructionAccessRepository(session),
        project_repository=ConstructionProjectRepository(session),
        template_repository=ConstructionOrganizationTemplateRepository(session),
    )

# CON_039IJ_PREPARE_SURVEY_TEMPLATE_V1
