"""Organization work-type draft persistence in the caller transaction."""
from uuid import uuid4

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from database.models import (
    ConstructionMeasurementTemplate, ConstructionMeasurementTemplateSection, ConstructionMeasurementTemplateVersion,
    ConstructionOrganizationWorkType,
    ConstructionOrganizationWorkTypeParameter,
    ConstructionOrganizationWorkTypeVersion,
)


class ConstructionOrganizationWorkTypeRepository:
    def __init__(self, session):
        self.session = session
        self.work_types = ConstructionOrganizationWorkType.__table__
        self.versions = ConstructionOrganizationWorkTypeVersion.__table__
        self.parameters = ConstructionOrganizationWorkTypeParameter.__table__

    phase_templates = ConstructionMeasurementTemplate.__table__
    phase_versions = ConstructionMeasurementTemplateVersion.__table__
    phase_sections = ConstructionMeasurementTemplateSection.__table__

    async def custom_phase_exists(self, *, tenant_id, phase_code, as_of):
        templates, versions, sections = self.phase_templates, self.phase_versions, self.phase_sections
        template, version, section = templates.c, versions.c, sections.c
        newer = versions.alias("newer_published_phase_template").c
        newer_published = select(newer.id).where(
            newer.tenant_id == version.tenant_id,
            newer.template_id == version.template_id,
            newer.status == "PUBLISHED",
            newer.published_at <= as_of,
            newer.version > version.version,
        ).correlate(versions).exists()
        joined = sections.join(
            versions, (version.tenant_id == section.tenant_id) & (version.id == section.template_version_id),
        ).join(
            templates, (template.tenant_id == version.tenant_id) & (template.id == version.template_id),
        )
        candidate = select(section.id).select_from(joined).where(
            section.tenant_id == tenant_id, section.work_phase_code == phase_code,
            section.after_base_phase_code.is_not(None), section.active.is_(True), template.active.is_(True),
            or_(
                version.status == "DRAFT",
                and_(version.status == "PUBLISHED", version.published_at <= as_of, ~newer_published),
            ),
        )
        return (await self.session.execute(
            select(candidate.exists()).execution_options(autoflush=False),
        )).scalar_one()

    def _insert(self, table):
        return insert(table)

    async def create_draft(self, *, actor, work_type_id, version_id, definition):
        root = self.work_types.c
        root_insert = self._insert(self.work_types).values(
            id=work_type_id, tenant_id=actor.tenant_id, code=definition.code, active=definition.active,
            source_master_work_type_id=definition.source_master_work_type_id, created_by=actor.user_id,
        ).on_conflict_do_nothing(
            index_elements=[root.tenant_id, root.code],
        ).returning(root.id, root.tenant_id, root.row_version)
        saved_root = (await self.session.execute(root_insert)).mappings().one_or_none()
        if saved_root is None:
            return None

        saved_version = await self.insert_draft_version(
            actor=actor, work_type_id=work_type_id, version_id=version_id, version_number=1,
            definition=definition.version.model_dump(),
            parameters=tuple(parameter.model_dump() for parameter in definition.parameters),
        )
        return dict(saved_root), saved_version

    async def insert_draft_version(self, *, actor, work_type_id, version_id, version_number, definition, parameters):
        version = self.versions.c
        version_insert = self._insert(self.versions).values(
            id=version_id, tenant_id=actor.tenant_id, organization_work_type_id=work_type_id,
            version=version_number, status="DRAFT", created_by=actor.user_id, **definition,
        ).returning(
            version.id, version.tenant_id, version.organization_work_type_id, version.version,
            version.status, version.published_at, version.row_version,
        )
        saved_version = (await self.session.execute(version_insert)).mappings().one()
        if parameters:
            await self.session.execute(self._insert(self.parameters), [
                dict(
                    id=uuid4(), tenant_id=actor.tenant_id, organization_work_type_version_id=version_id,
                    **parameter,
                )
                for parameter in parameters
            ])
        return dict(saved_version)

    async def lock_work_type(self, *, tenant_id, work_type_id):
        root = self.work_types.c
        statement = select(self.work_types).where(
            root.tenant_id == tenant_id, root.id == work_type_id,
        ).with_for_update()
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def latest_version_number(self, *, tenant_id, work_type_id):
        version = self.versions.c
        statement = select(func.max(version.version)).where(
            version.tenant_id == tenant_id, version.organization_work_type_id == work_type_id,
        )
        return (await self.session.execute(statement.execution_options(autoflush=False))).scalar_one()

    def _version_predicates(self, *, tenant_id, work_type_id, version_id):
        version = self.versions.c
        return (
            version.tenant_id == tenant_id,
            version.organization_work_type_id == work_type_id,
            version.id == version_id,
        )

    def _draft_predicates(self, *, tenant_id, work_type_id, version_id):
        return (
            *self._version_predicates(tenant_id=tenant_id, work_type_id=work_type_id, version_id=version_id),
            self.versions.c.status == "DRAFT",
        )

    async def lock_draft_version(self, *, tenant_id, work_type_id, version_id):
        statement = select(self.versions).where(*self._draft_predicates(
            tenant_id=tenant_id, work_type_id=work_type_id, version_id=version_id,
        )).with_for_update()
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def update_draft_version(self, *, tenant_id, work_type_id, version_id, expected_row_version, fields):
        version = self.versions.c
        now = func.now()
        statement = update(self.versions).where(
            *self._draft_predicates(tenant_id=tenant_id, work_type_id=work_type_id, version_id=version_id),
            version.row_version == expected_row_version,
        ).values(
            **fields, row_version=version.row_version + 1,
            updated_at=case((version.updated_at > now, version.updated_at), else_=now),
        ).returning(self.versions)
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def get_draft_parameter(self, *, tenant_id, version_id, parameter_id=None, code=None):
        parameter = self.parameters.c
        selector = parameter.id == parameter_id if parameter_id is not None else parameter.parameter_code == code
        statement = select(self.parameters).where(
            parameter.tenant_id == tenant_id, parameter.organization_work_type_version_id == version_id, selector,
        )
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def create_draft_parameter(self, *, tenant_id, version_id, parameter_id, fields):
        parameter = self.parameters.c
        statement = self._insert(self.parameters).values(
            id=parameter_id, tenant_id=tenant_id, organization_work_type_version_id=version_id, **fields,
        ).on_conflict_do_nothing(
            index_elements=[parameter.tenant_id, parameter.organization_work_type_version_id, parameter.parameter_code],
        ).returning(self.parameters)
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def update_draft_parameter(self, *, tenant_id, version_id, parameter_id, fields):
        parameter = self.parameters.c
        statement = update(self.parameters).where(
            parameter.tenant_id == tenant_id, parameter.organization_work_type_version_id == version_id,
            parameter.id == parameter_id,
        ).values(**fields).returning(self.parameters)
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    async def list_work_types(self, *, tenant_id, as_of, limit, after_work_type_id=None, published_only=False):
        root, version = self.work_types.c, self.versions.c
        candidates = select(
            root.id, root.tenant_id, root.code, root.active, root.source_master_work_type_id, root.row_version,
        ).where(root.tenant_id == tenant_id)
        published = (version.status == "PUBLISHED") & (version.published_at <= as_of)
        if published_only:
            has_publication = select(version.id).where(
                version.tenant_id == root.tenant_id, version.organization_work_type_id == root.id, published,
            ).correlate(self.work_types).exists()
            candidates = candidates.where(root.active.is_(True), has_publication)
        if after_work_type_id is not None:
            candidates = candidates.where(root.id > after_work_type_id)
        page = candidates.order_by(root.id).limit(limit).cte("organization_work_type_page")
        ranked = select(
            version.tenant_id, version.organization_work_type_id, version.id.label("version_id"),
            version.version, version.name, version.source_language, version.status, version.published_at,
            version.survey_phase_code, version.category_code,
            func.row_number().over(
                partition_by=version.organization_work_type_id, order_by=version.version.desc(),
            ).label("rank"),
        ).select_from(self.versions.join(
            page,
            (version.tenant_id == page.c.tenant_id) & (version.organization_work_type_id == page.c.id),
        )).where(
            published if published_only else (version.status == "DRAFT") | published,
        ).subquery()
        latest = ranked.c
        statement = select(
            page, latest.version_id, latest.version, latest.name, latest.source_language, latest.status, latest.published_at,
            latest.survey_phase_code, latest.category_code,
        ).select_from(page.outerjoin(
            ranked,
            (latest.tenant_id == page.c.tenant_id)
            & (latest.organization_work_type_id == page.c.id) & (latest.rank == 1),
        )).order_by(page.c.id)
        rows = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().all()
        return tuple(dict(row) for row in rows)

    async def read_draft(self, *, tenant_id, work_type_id, version_id):
        return await self._read_version(*self._draft_predicates(
            tenant_id=tenant_id, work_type_id=work_type_id, version_id=version_id,
        ))

    async def read_published_version(self, *, tenant_id, work_type_id, version_id, as_of):
        version = self.versions.c
        return await self._read_version(
            *self._version_predicates(tenant_id=tenant_id, work_type_id=work_type_id, version_id=version_id),
            version.status == "PUBLISHED", version.published_at <= as_of,
        )

    async def read_latest_published_version(self, *, tenant_id, work_type_id, as_of):
        """Read the latest selectable organization publication and its parameters."""
        candidates = self.versions.alias("publication_candidate").c
        latest = select(candidates.id).where(
            candidates.tenant_id == tenant_id,
            candidates.organization_work_type_id == work_type_id,
            candidates.status == "PUBLISHED",
            candidates.published_at <= as_of,
        ).order_by(candidates.version.desc()).limit(1).scalar_subquery()
        return await self._read_version(
            *self._version_predicates(tenant_id=tenant_id, work_type_id=work_type_id, version_id=latest),
            self.work_types.c.active.is_(True),
        )

    async def _read_version(self, *predicates):
        root, version, parameter = self.work_types, self.versions, self.parameters
        joined = root.join(
            version,
            (version.c.tenant_id == root.c.tenant_id) & (version.c.organization_work_type_id == root.c.id),
        ).outerjoin(
            parameter,
            (parameter.c.tenant_id == version.c.tenant_id)
            & (parameter.c.organization_work_type_version_id == version.c.id),
        )
        statement = select(root, version, parameter).select_from(joined).where(
            *predicates,
        ).order_by(parameter.c.sort_order, parameter.c.parameter_code)
        rows = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().all()
        if not rows:
            return None
        return (
            {column.key: rows[0][column] for column in root.c},
            {column.key: rows[0][column] for column in version.c},
            tuple(
                {column.key: row[column] for column in parameter.c}
                for row in rows if row[parameter.c.id] is not None
            ),
        )

# CON_039J_ORGANIZATION_CURRENT_PUBLICATION_V1

# CON_039A_ORGANIZATION_WORK_TYPE_PHASE_V1

# CON_039_TELEGRAM_QUESTION_BINDING_V1
