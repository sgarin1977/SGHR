"""Tenant-scoped worker for CON-030 price-import previews."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from database.construction_session import construction_transaction
from database.models import ConstructionBackgroundJobRecord
from database.repositories.construction.construction_work_price_imports import ConstructionWorkPriceImportRepository
from database.repositories.job_queue import JobLeaseLostError, PostgresJobQueue
from services.api_identity import ApiIdentityAccessError, ApiIdentityService
from services.construction.construction_jobs import (
    ConstructionBackgroundJobWorker, ConstructionJobPermanentError, ConstructionJobType,
)
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_price_books import EDIT, PriceBookNotFoundError, PriceBookOperationError
from services.construction.construction_work_price_import_artifact import (
    WorkPricePreviewBinding, prepare_work_price_preview,
)
from services.construction.construction_work_price_import_artifact_storage import build_work_price_import_artifact_storage
from services.construction.construction_work_price_import_queue import APPLY_RESOURCE_TYPE, RESOURCE_TYPE
from services.construction.construction_work_price_import_service import build_construction_work_price_import_service
from services.construction.construction_work_price_xlsx import WorkPriceWorkbookError
from services.construction.construction_work_prices import build_construction_work_price_service
from services.module_access import ModuleDisabledError, SuiteDisabledError

JOB_TYPE = ConstructionJobType.BULK_IMPORT.value


class _PreviewPublication(BaseModel):
    """Message passed inside the worker from its handler to mark_ready."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    binding: WorkPricePreviewBinding
    preview_file_id: UUID
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_row_version: int = Field(ge=1, lt=2**63 - 1)


class _PreviewLeaseLost(JobLeaseLostError, PriceBookOperationError):
    """Preserve lease loss through the shared price operation rollback."""


def _require_lease(job, *, owner, now):
    expires = getattr(job, "lease_expires_at", None)
    if (
        getattr(job, "status", None) != "RUNNING" or getattr(job, "lease_owner", None) != owner
        or not isinstance(expires, datetime) or expires.utcoffset() is None or expires <= now
    ):
        raise _PreviewLeaseLost("Work price preview job lease is unavailable.")


def _binding(job, state):
    if (
        state is None or (state["id"], state["tenant_id"], state["created_by"])
        != (job.resource_id, job.tenant_id, job.user_id)
        or any(state[field] is not None for field in ("preview_file_id", "preview_sha256", "applied_at"))
    ):
        raise PriceBookOperationError("Work price import state is unavailable.")
    return WorkPricePreviewBinding(
        job_id=job.id, import_id=state["id"], tenant_id=job.tenant_id, user_id=job.user_id,
        book_id=state["price_book_id"], source_file_id=state["source_file_id"], sheet_name=state["sheet_name"],
    )


class WorkPriceImportJobQueue(PostgresJobQueue):
    def __init__(self, *, session, tenant_id, resource_type, model=ConstructionBackgroundJobRecord):
        super().__init__(session, model=model)
        if not isinstance(tenant_id, UUID) or resource_type not in (RESOURCE_TYPE, APPLY_RESOURCE_TYPE):
            raise ValueError("Work price import queue scope is invalid.")
        self.tenant_id, self.resource_type = tenant_id, resource_type

    async def claim_next(self, *, now, lease_owner, lease_expires_at):
        model = self.model
        statement = select(model).where(
            model.tenant_id == self.tenant_id, model.job_type == JOB_TYPE, model.resource_type == self.resource_type,
            model.status.in_(("QUEUED", "RETRY", "RUNNING")), model.available_at <= now,
            or_(model.lease_expires_at.is_(None), model.lease_expires_at <= now),
        ).order_by(model.available_at, model.id).limit(1).with_for_update(
            skip_locked=True,
        ).execution_options(populate_existing=True)
        job = (await self.session.execute(statement)).scalar_one_or_none()
        if job is not None:
            job.status = "RUNNING"
            job.lease_owner = lease_owner
            job.lease_expires_at = lease_expires_at
            job.attempts += 1
            await self.session.flush()
        return job


class WorkPricePreviewQueue(WorkPriceImportJobQueue):
    def __init__(self, *, session, tenant_id, prices, repository, identity, clock, model=ConstructionBackgroundJobRecord):
        super().__init__(session=session, tenant_id=tenant_id, resource_type=RESOURCE_TYPE, model=model)
        if prices.session is not session or repository.session is not session:
            raise ValueError("Work-price preview queue requires scoped shared-session writes.")
        self.prices, self.repository = prices, repository
        self.identity, self.clock = identity, clock

    async def mark_ready(self, *, job_id, lease_owner, result_reference, now):
        publication = _PreviewPublication.model_validate_json(result_reference)
        binding = publication.binding
        if binding.job_id != job_id or binding.tenant_id != self.tenant_id:
            raise JobLeaseLostError("Work price preview publication differs from the claimed job.")
        actor = await self.identity.require_actor(user_id=binding.user_id, tenant_id=binding.tenant_id)
        model = self.model
        async with self.prices._operation(actor, EDIT) as transaction:
            statement = select(model).where(
                model.id == binding.job_id, model.tenant_id == binding.tenant_id,
                model.user_id == binding.user_id, model.resource_id == binding.import_id,
                model.job_type == JOB_TYPE, model.resource_type == RESOURCE_TYPE,
            ).with_for_update().execution_options(populate_existing=True)
            job = (await self.session.execute(statement)).scalar_one_or_none()
            _require_lease(job, owner=lease_owner, now=self.clock())
            state = await self.repository.get(
                import_id=binding.import_id, tenant_id=binding.tenant_id, user_id=binding.user_id,
            )
            if _binding(job, state) != binding or state["row_version"] != publication.expected_row_version:
                raise PriceBookOperationError("Work price import changed before publication.")
            await self.prices._authorize(actor, EDIT, transaction)
            saved_id = await self.repository.attach_preview(
                import_id=binding.import_id, tenant_id=binding.tenant_id, user_id=binding.user_id,
                expected_row_version=publication.expected_row_version,
                preview_file_id=publication.preview_file_id, preview_sha256=publication.preview_sha256,
                as_of=max(self.clock(), state["updated_at"]),
            )
            if saved_id != binding.import_id:
                raise PriceBookOperationError("Work price import preview could not be attached.")
            await self.prices._authorize(actor, EDIT, transaction)
            try:
                return await super().mark_ready(
                    job_id=job_id, lease_owner=lease_owner,
                    result_reference=f"{RESOURCE_TYPE}:{binding.import_id}", now=self.clock(),
                )
            except JobLeaseLostError as error:
                raise _PreviewLeaseLost(str(error)) from None


class WorkPricePreviewHandler:
    def __init__(self, *, repository, platform_session, identity, artifact_storage, lease_owner, clock,
                 scoped_transaction=construction_transaction):
        self.repository, self.platform_session = repository, platform_session
        self.identity, self.artifact_storage = identity, artifact_storage
        self.lease_owner, self.clock, self.scoped_transaction = lease_owner, clock, scoped_transaction

    async def __call__(self, job):
        try:
            if (
                job.job_type != JOB_TYPE or job.resource_type != RESOURCE_TYPE
                or any(not isinstance(getattr(job, field, None), UUID)
                       for field in ("id", "tenant_id", "user_id", "resource_id"))
            ):
                raise PriceBookOperationError("Work price preview job differs.")
            _require_lease(job, owner=self.lease_owner, now=self.clock())
            state = await self.repository.get(import_id=job.resource_id, tenant_id=job.tenant_id, user_id=job.user_id)
            binding = _binding(job, state)
            actor = await self.identity.require_actor(user_id=binding.user_id, tenant_id=binding.tenant_id)
            source = await self.artifact_storage.read_source(actor=actor, binding=binding)
            async with self.scoped_transaction(tenant_id=binding.tenant_id) as session:
                artifact = await prepare_work_price_preview(
                    import_service=build_construction_work_price_import_service(session=session),
                    actor=actor, binding=binding, source_content=source,
                )
            _require_lease(job, owner=self.lease_owner, now=self.clock())
            file_id = await self.artifact_storage.write_preview(actor=actor, binding=binding, artifact=artifact)
            publication = _PreviewPublication(
                binding=binding, preview_file_id=file_id, preview_sha256=artifact.sha256_hex,
                expected_row_version=state["row_version"],
            )
            _require_lease(job, owner=self.lease_owner, now=self.clock())
            # The Platform file metadata must be committed before the scoped FK is attached.
            await self.platform_session.commit()
            return publication.model_dump_json()
        except JobLeaseLostError:
            raise
        except WorkPriceWorkbookError:
            raise ConstructionJobPermanentError(error_code="WORK_PRICE_WORKBOOK_INVALID") from None
        except (ApiIdentityAccessError, ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
                ModuleDisabledError, SuiteDisabledError, PriceBookNotFoundError):
            raise ConstructionJobPermanentError(error_code="WORK_PRICE_IMPORT_ACCESS_UNAVAILABLE") from None
        except PriceBookOperationError:
            raise ConstructionJobPermanentError(error_code="WORK_PRICE_PREVIEW_UNAVAILABLE") from None


def build_work_price_preview_worker(*, session, platform_session, tenant_id, lease_owner, lease_duration, clock):
    if session is platform_session:
        raise ValueError("Work price preview requires a separate Platform file session.")
    if not isinstance(lease_owner, str) or not lease_owner.strip():
        raise ValueError("Construction worker lease owner is required.")
    lease_owner = lease_owner.strip()
    repository = ConstructionWorkPriceImportRepository(session)
    identity = ApiIdentityService(platform_session)
    queue = WorkPricePreviewQueue(
        session=session, tenant_id=tenant_id, repository=repository, identity=identity,
        prices=build_construction_work_price_service(session=session), clock=clock,
    )
    handler = WorkPricePreviewHandler(
        repository=repository, platform_session=platform_session, identity=identity,
        artifact_storage=build_work_price_import_artifact_storage(platform_session=platform_session),
        lease_owner=lease_owner, clock=clock,
    )
    return ConstructionBackgroundJobWorker(
        queue=queue, handlers={JOB_TYPE: handler}, lease_owner=lease_owner,
        lease_duration=lease_duration, clock=clock,
    )


async def process_work_price_preview_once(
    *, tenant_id, platform_session_factory, lease_owner, lease_seconds, timeout_seconds,
):
    if not isinstance(tenant_id, UUID) or not 0 < timeout_seconds < lease_seconds:
        raise ValueError("A tenant and a timeout shorter than the lease are required.")
    async with platform_session_factory() as platform_session:
        async with construction_transaction(tenant_id=tenant_id) as session:
            worker = build_work_price_preview_worker(
                session=session, platform_session=platform_session, tenant_id=tenant_id,
                lease_owner=lease_owner, lease_duration=timedelta(seconds=lease_seconds),
                clock=lambda: datetime.now(timezone.utc),
            )
            return await asyncio.wait_for(worker.run_once(), timeout=timeout_seconds)
