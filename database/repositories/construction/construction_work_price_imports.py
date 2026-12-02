"""Metadata and job lookup for work-price import submission."""
from sqlalchemy import insert, select, update

from database.models import ConstructionBackgroundJobRecord, ConstructionWorkPriceImport


class ConstructionWorkPriceImportRepository:
    def __init__(self, session):
        self.session = session
        self.table = ConstructionWorkPriceImport.__table__
        self.jobs = ConstructionBackgroundJobRecord.__table__

    async def create(self, *, import_id, tenant_id, user_id, book_id, source_file_id, sheet_name):
        statement = insert(self.table).values(
            id=import_id, tenant_id=tenant_id, created_by=user_id,
            price_book_id=book_id, source_file_id=source_file_id, sheet_name=sheet_name,
        ).returning(*self.table.c)
        return dict((await self.session.execute(statement)).mappings().one())

    async def get(self, *, import_id, tenant_id, user_id, lock=False):
        columns = self.table.c
        statement = select(self.table).where(
            columns.id == import_id, columns.tenant_id == tenant_id, columns.created_by == user_id,
        )
        if lock:
            statement = statement.with_for_update()
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def attach_preview(self, *, import_id, tenant_id, user_id, expected_row_version,
                             preview_file_id, preview_sha256, as_of):
        columns = self.table.c
        statement = update(self.table).where(
            columns.id == import_id, columns.tenant_id == tenant_id, columns.created_by == user_id,
            columns.row_version == expected_row_version, columns.preview_file_id.is_(None),
            columns.preview_sha256.is_(None), columns.applied_at.is_(None),
        ).values(
            preview_file_id=preview_file_id, preview_sha256=preview_sha256,
            row_version=columns.row_version + 1, updated_at=as_of,
        ).returning(columns.id)
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def get_job_status(self, *, job_id, tenant_id, user_id, job_type, resource_types):
        jobs, imports = self.jobs.c, self.table.c
        statement = select(
            jobs.id, jobs.resource_id, jobs.resource_type, jobs.status, jobs.progress, jobs.error_code,
            imports.preview_file_id, jobs.result_reference, imports.applied_at,
        ).select_from(self.jobs).join(
            self.table,
            (imports.id == jobs.resource_id) & (imports.tenant_id == jobs.tenant_id)
            & (imports.created_by == jobs.user_id),
        ).where(
            jobs.id == job_id, jobs.tenant_id == tenant_id, jobs.user_id == user_id,
            jobs.job_type == job_type, jobs.resource_type.in_(resource_types),
        )
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def get_ready_preview_file(self, *, import_id, file_id, tenant_id, user_id, job_type, resource_type):
        jobs, imports = self.jobs.c, self.table.c
        statement = select(
            imports.price_book_id, imports.preview_sha256, jobs.result_reference, jobs.id.label("job_id"),
        ).select_from(self.table).join(
            self.jobs,
            (jobs.resource_id == imports.id) & (jobs.tenant_id == imports.tenant_id)
            & (jobs.user_id == imports.created_by),
        ).where(
            imports.id == import_id, imports.preview_file_id == file_id,
            imports.tenant_id == tenant_id, imports.created_by == user_id,
            jobs.job_type == job_type, jobs.resource_type == resource_type,
            jobs.status == "READY", jobs.progress == 100,
        )
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None

    async def mark_applied(self, *, import_id, tenant_id, user_id, expected_row_version,
                           preview_file_id, preview_sha256, as_of):
        columns = self.table.c
        statement = update(self.table).where(
            columns.id == import_id, columns.tenant_id == tenant_id, columns.created_by == user_id,
            columns.row_version == expected_row_version, columns.applied_at.is_(None),
            columns.preview_file_id == preview_file_id, columns.preview_sha256 == preview_sha256,
        ).values(
            applied_at=as_of, row_version=columns.row_version + 1, updated_at=as_of,
        ).returning(columns.id)
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def get_job_by_key(self, *, tenant_id, user_id, job_type, key):
        jobs = self.jobs.c
        statement = select(jobs.id, jobs.resource_type, jobs.resource_id).where(
            jobs.tenant_id == tenant_id, jobs.user_id == user_id,
            jobs.job_type == job_type, jobs.idempotency_key == key,
        )
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return dict(row) if row is not None else None
