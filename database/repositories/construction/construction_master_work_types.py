"""Read-only master work-type catalog for a caller-authorized Construction session."""
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select

from database.models import (
    ConstructionMasterWorkType, ConstructionMasterWorkTypeParameter, ConstructionMasterWorkTypeVersion,
)


class ConstructionMasterWorkTypeRepository:
    def __init__(self, session):
        self.session = session
        self.work_types = ConstructionMasterWorkType.__table__
        self.versions = ConstructionMasterWorkTypeVersion.__table__
        self.parameters = ConstructionMasterWorkTypeParameter.__table__

    def _visible_version(self, as_of):
        if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
            raise ValueError("Catalog read requires an aware observation time.")
        version = self.versions.c
        return version.status == "PUBLISHED", version.published_at <= as_of

    def _exact_version(self, work_type_id, version_id, as_of):
        if not isinstance(work_type_id, UUID) or not isinstance(version_id, UUID):
            raise ValueError("Exact work-type and version UUIDs are required.")
        version = self.versions.c
        return (
            version.master_work_type_id == work_type_id,
            version.id == version_id,
            *self._visible_version(as_of),
        )

    def _version_columns(self):
        root, version = self.work_types.c, self.versions.c
        return (
            root.id.label("work_type_id"), root.code, root.active,
            version.id.label("version_id"), version.version, version.category_code,
            version.survey_phase_code, version.name, version.source_language,
            version.applicable_area_types, version.applicable_element_types,
            version.appearance_rule, version.structural_risk, version.requires_engineer_rule,
            version.requires_design_rule, version.photo_policy, version.published_at,
        )

    async def list_latest(self, *, as_of, limit, after_work_type_id=None):
        if type(limit) is not int or not 1 <= limit <= 101:
            raise ValueError("Catalog query must be bounded.")
        if after_work_type_id is not None and not isinstance(after_work_type_id, UUID):
            raise ValueError("Catalog position must be a work-type UUID.")

        root, version = self.work_types, self.versions
        columns = self._version_columns()
        candidates = select(
            *columns,
            func.row_number().over(
                partition_by=root.c.id, order_by=version.c.version.desc(),
            ).label("version_rank"),
        ).select_from(root.join(version, version.c.master_work_type_id == root.c.id)).where(
            root.c.active.is_(True), *self._visible_version(as_of),
        )
        if after_work_type_id is not None:
            candidates = candidates.where(root.c.id > after_work_type_id)
        ranked = candidates.subquery()
        query = select(*(ranked.c[column.key] for column in columns)).where(
            ranked.c.version_rank == 1,
        ).order_by(ranked.c.work_type_id).limit(limit)
        records = await self.session.execute(query.execution_options(autoflush=False))
        return tuple(dict(row) for row in records.mappings().all())

    async def get_latest_version(self, *, work_type_id, as_of):
        if not isinstance(work_type_id, UUID):
            raise ValueError("An exact work-type UUID is required.")
        root, version = self.work_types, self.versions
        query = select(*self._version_columns()).select_from(
            root.join(version, version.c.master_work_type_id == root.c.id),
        ).where(
            root.c.id == work_type_id, root.c.active.is_(True), *self._visible_version(as_of),
        ).order_by(version.c.version.desc()).limit(1)
        records = await self.session.execute(query.execution_options(autoflush=False))
        row = records.mappings().one_or_none()
        return None if row is None else dict(row)

    async def get_version(self, *, work_type_id, version_id, as_of):
        """Read the exact published version, including historical inactive types."""
        root, version = self.work_types, self.versions
        query = select(*self._version_columns()).select_from(
            root.join(version, version.c.master_work_type_id == root.c.id),
        ).where(*self._exact_version(work_type_id, version_id, as_of))
        records = await self.session.execute(query.execution_options(autoflush=False))
        row = records.mappings().one_or_none()
        return None if row is None else dict(row)

    async def list_parameters(self, *, work_type_id, version_id, as_of):
        version, parameter = self.versions, self.parameters
        query = select(parameter).select_from(
            parameter.join(version, parameter.c.work_type_version_id == version.c.id),
        ).where(*self._exact_version(work_type_id, version_id, as_of)).order_by(
            parameter.c.sort_order, parameter.c.parameter_code,
        )
        records = await self.session.execute(query.execution_options(autoflush=False))
        return tuple(dict(row) for row in records.mappings().all())
