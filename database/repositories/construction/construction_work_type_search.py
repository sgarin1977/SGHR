"""Search both published work-type catalogs in a tenant-scoped session."""
from sqlalchemy import (
    BigInteger, Uuid, and_, case, cast, false, func, literal, literal_column, null, or_, select, tuple_, union_all,
)

from database.models import (
    ConstructionAreaElement,
    ConstructionContentTranslation,
    ConstructionMeasurementTemplateSection,
    ConstructionMeasurementTemplateVersion,
    ConstructionProjectArea,
    ConstructionMasterWorkType,
    ConstructionMasterWorkTypeVersion,
    ConstructionOrganizationWorkType,
    ConstructionOrganizationWorkTypeSetting,
    ConstructionOrganizationWorkTypeVersion,
)
from services.construction.construction_master_work_type_labels import UK_V1
from services.construction.construction_work_type_search import UNCONFIGURED_DISPLAY_ORDER


class ConstructionWorkTypeSearchRepository:
    def __init__(self, session):
        self.session = session
        self.master_types = ConstructionMasterWorkType.__table__
        self.master_versions = ConstructionMasterWorkTypeVersion.__table__
        self.organization_types = ConstructionOrganizationWorkType.__table__
        self.organization_versions = ConstructionOrganizationWorkTypeVersion.__table__
        self.settings = ConstructionOrganizationWorkTypeSetting.__table__
        self.translations = ConstructionContentTranslation.__table__

    @staticmethod
    def _ranked(source, tenant, root, version, label, joined, as_of, *, preferred, display_order):
        return select(
            literal(source).label("work_type_source"), tenant.label("tenant_id"),
            root.id.label("work_type_id"), version.id.label("version_id"),
            root.code, version.version, version.name, label.label("label_override"),
            version.source_language, version.survey_phase_code,
            version.applicable_area_types, version.applicable_element_types, version.appearance_rule,
            case((preferred.is_(True), 0), else_=1).label("preferred_rank"),
            func.coalesce(
                cast(display_order, BigInteger), literal(UNCONFIGURED_DISPLAY_ORDER, type_=BigInteger()),
            ).label("display_order"),
            func.row_number().over(
                partition_by=root.id, order_by=version.version.desc(),
            ).label("version_rank"),
        ).select_from(joined).where(
            root.active.is_(True), version.status == "PUBLISHED", version.published_at <= as_of,
        )

    def _localized_names(self, ranked, *, tenant_id, language):
        c, translation = ranked.c, self.translations.c
        entity_type = case(
            (c.work_type_source == "MASTER", "construction.master_work_type_version"),
            else_="construction.organization_work_type_version",
        )
        utf8 = func.convert_to(c.name, literal_column("'UTF8'"))
        source_hash = func.encode(func.sha256(utf8), "hex")
        joined = ranked.outerjoin(self.translations, and_(
            translation.tenant_id == tenant_id,
            translation.entity_type == entity_type,
            translation.entity_id == c.version_id,
            translation.field_name == "name",
            translation.source_language == c.source_language,
            translation.target_language == language,
            translation.source_version == c.version,
            translation.source_text_hash == source_hash,
            translation.translation_status.in_(("VERIFIED", "AUTO_TRANSLATED")),
            c.source_language != language,
        ))
        fallback = translation.translated_text
        if language == "uk":
            seed = case(*(
                (and_(c.code == code, c.name == original), label)
                for code, (original, label, _) in UK_V1.items()
            ))
            seed = case((
                and_(c.work_type_source == "MASTER", c.version == 1, c.source_language == "ru"),
                seed,
            ))
            fallback = func.coalesce(seed, fallback)
        name = case(
            (translation.translation_status == "VERIFIED", translation.translated_text),
            else_=fallback,
        )
        return joined, name

    def _current_catalog(self, *, tenant_id, as_of, language):
        root, version, settings = self.master_types.c, self.master_versions.c, self.settings.c
        master_join = self.master_types.join(
            self.master_versions, version.master_work_type_id == root.id,
        ).outerjoin(
            self.settings, (settings.master_work_type_id == root.id) & (settings.tenant_id == tenant_id),
        )
        master = self._ranked(
            "MASTER", cast(null(), Uuid()), root, version, settings.label_override, master_join, as_of,
            preferred=settings.preferred, display_order=settings.display_order,
        ).where(or_(settings.id.is_(None), settings.enabled.is_(True)))

        root, version = self.organization_types.c, self.organization_versions.c
        organization_join = self.organization_types.join(
            self.organization_versions,
            (version.organization_work_type_id == root.id) & (version.tenant_id == root.tenant_id),
        )
        organization = self._ranked(
            "ORGANIZATION", root.tenant_id, root, version, null(), organization_join, as_of,
            preferred=false(), display_order=null(),
        ).where(root.tenant_id == tenant_id)

        ranked = union_all(master, organization).subquery()
        c = ranked.c
        joined, localized = self._localized_names(ranked, tenant_id=tenant_id, language=language)
        position = (c.preferred_rank, c.display_order, c.work_type_source, c.work_type_id)
        statement = select(
            c.preferred_rank, c.display_order, c.work_type_source, c.tenant_id, c.work_type_id, c.version_id,
            c.code, c.version, c.name, c.label_override, c.source_language, c.survey_phase_code,
            localized.label("localized_name"),
        ).select_from(joined).where(c.version_rank == 1)
        return statement, c, localized, position

    async def search(self, *, tenant_id, as_of, query, language, limit, after):
        statement, columns, localized, position = self._current_catalog(
            tenant_id=tenant_id, as_of=as_of, language=language,
        )
        statement = statement.where(or_(
            columns.name.icontains(query, autoescape=True),
            columns.label_override.icontains(query, autoescape=True),
            columns.code.icontains(query, autoescape=True),
            localized.icontains(query, autoescape=True),
        ))
        if after is not None:
            statement = statement.where(tuple_(*position) > after)
        rows = await self.session.execute(
            statement.order_by(*position).limit(limit).execution_options(autoflush=False),
        )
        return tuple(dict(row) for row in rows.mappings())

    context_areas = ConstructionProjectArea.__table__
    context_elements = ConstructionAreaElement.__table__
    context_sections = ConstructionMeasurementTemplateSection.__table__
    context_versions = ConstructionMeasurementTemplateVersion.__table__

    async def read_context(
        self, *, tenant_id, project_id, area_id, element_id, template_version_id, section_id, as_of,
    ):
        areas, elements = self.context_areas, self.context_elements
        sections, versions = self.context_sections, self.context_versions
        area, element, section, version = areas.c, elements.c, sections.c, versions.c
        joined = areas.join(sections, section.tenant_id == area.tenant_id).join(
            versions, (version.tenant_id == section.tenant_id) & (version.id == section.template_version_id),
        )
        element_type = null()
        if element_id is not None:
            joined = joined.join(elements, and_(
                element.tenant_id == area.tenant_id, element.project_area_id == area.id,
                element.id == element_id, element.deleted_at.is_(None),
            ))
            element_type = element.element_type

        statement = select(
            area.area_type, element_type.label("element_type"), section.work_phase_code.label("phase_code"),
        ).select_from(joined).where(
            area.tenant_id == tenant_id, area.project_id == project_id,
            area.id == area_id, area.deleted_at.is_(None),
            section.id == section_id, section.active.is_(True),
            version.id == template_version_id, version.status == "PUBLISHED", version.published_at <= as_of,
        )
        row = (await self.session.execute(statement.execution_options(autoflush=False))).mappings().one_or_none()
        return None if row is None else dict(row)

    @staticmethod
    def _matches_catalog_type(column, value):
        unrestricted = func.jsonb_array_length(column) == 0
        if value is None:
            return unrestricted
        return or_(unrestricted, func.jsonb_exists(column, value).is_(True))

    async def list_context_candidates(
        self, *, tenant_id, as_of, language, phase_code, area_type, element_type=None, limit=10,
    ):
        if (
            type(limit) is not int or not 1 <= limit <= 20
            or not isinstance(phase_code, str) or not phase_code
            or not isinstance(area_type, str) or not area_type
            or (element_type is not None and (not isinstance(element_type, str) or not element_type))
        ):
            raise ValueError("A bounded work-type context is required.")
        statement, columns, _, position = self._current_catalog(
            tenant_id=tenant_id, as_of=as_of, language=language,
        )
        statement = statement.where(
            columns.survey_phase_code == phase_code,
            self._matches_catalog_type(columns.applicable_area_types, area_type),
            self._matches_catalog_type(columns.applicable_element_types, element_type),
            or_(columns.appearance_rule.is_(None), func.jsonb_typeof(columns.appearance_rule) == "null"),
        )
        rows = await self.session.execute(
            statement.order_by(*position).limit(limit).execution_options(autoflush=False),
        )
        return tuple(dict(row) for row in rows.mappings())

# CON_039_T57_CONTEXT_CATALOG_V1

# CON_039_T57_PROJECT_SUGGESTIONS_HTTP_V1
