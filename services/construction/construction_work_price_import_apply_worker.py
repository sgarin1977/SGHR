"""Run one authorized CON-030 application job with a persisted lease."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select

from database.construction_session import construction_transaction
from database.models import ConstructionBackgroundJobRecord
from database.repositories.job_queue import JobLeaseLostError
from services.api_identity import ApiIdentityAccessError, ApiIdentityService
from services.construction.construction_permissions import ConstructionPermissionDeniedError, ConstructionScopeDeniedError
from services.construction.construction_price_books import PriceBookValidationError
from services.construction.construction_work_price_import_artifact import WorkPricePreviewArtifactError
from services.construction.construction_work_price_import_confirmation import build_work_price_import_confirmation
from services.construction.construction_work_price_import_queue import APPLY_RESOURCE_TYPE
from services.construction.construction_work_price_import_service import WorkPriceImportConflictError
from services.construction.construction_work_price_import_worker import JOB_TYPE, WorkPriceImportJobQueue
from services.module_access import (
    ModuleDisabledError, SuiteDisabledError, build_tenant_module_access_service, build_tenant_suite_access_service,
)


@dataclass(frozen=True)
class _Claim:
    job_id: UUID
    tenant_id: UUID
    user_id: UUID
    import_id: UUID
    owner: str
    expires_at: datetime
    attempt: int


async def _claim_job(*, tenant_id, lease_owner, lease_duration, clock, scoped_transaction, model):
    async with scoped_transaction(tenant_id=tenant_id) as session:
        queue = WorkPriceImportJobQueue(
            session=session, tenant_id=tenant_id, resource_type=APPLY_RESOURCE_TYPE, model=model,
        )
        started = clock()
        expires_at = started + lease_duration
        job = await queue.claim_next(now=started, lease_owner=lease_owner, lease_expires_at=expires_at)
        if job is None:
            return None
        return _Claim(job.id, tenant_id, job.user_id, job.resource_id, lease_owner, expires_at, job.attempts)


async def _lock_claim(*, session, model, claim, now):
    statement = select(model.id).where(
        model.id == claim.job_id, model.tenant_id == claim.tenant_id, model.user_id == claim.user_id,
        model.resource_id == claim.import_id, model.resource_type == APPLY_RESOURCE_TYPE, model.job_type == JOB_TYPE,
        model.status == "RUNNING", model.lease_owner == claim.owner, model.attempts == claim.attempt,
        model.lease_expires_at == claim.expires_at, model.lease_expires_at > now,
    ).with_for_update()
    if (await session.execute(statement)).scalar_one_or_none() != claim.job_id:
        raise JobLeaseLostError("Work price import application lease is unavailable.")


async def _require_modules(platform_session, tenant_id):
    await build_tenant_suite_access_service(platform_session).require_enabled(
        tenant_id=tenant_id, suite_code="construction",
    )
    await build_tenant_module_access_service(platform_session).require_enabled(
        tenant_id=tenant_id, module_code="construction.core",
    )


async def run_work_price_apply_once(
    *, tenant_id, platform_session, lease_owner, lease_duration, clock,
    scoped_transaction=construction_transaction, model=ConstructionBackgroundJobRecord,
):
    if (
        not isinstance(tenant_id, UUID) or not isinstance(lease_owner, str) or not lease_owner.strip()
        or not isinstance(lease_duration, timedelta) or lease_duration <= timedelta(0)
    ):
        raise ValueError("A tenant and a positive work price job lease are required.")
    claim = await _claim_job(
        tenant_id=tenant_id, lease_owner=lease_owner.strip(), lease_duration=lease_duration,
        clock=clock, scoped_transaction=scoped_transaction, model=model,
    )
    if claim is None:
        return None

    try:
        async with scoped_transaction(tenant_id=tenant_id) as session:
            await _lock_claim(session=session, model=model, claim=claim, now=clock())
            actor = await ApiIdentityService(platform_session).require_actor(
                user_id=claim.user_id, tenant_id=tenant_id,
            )
            if (actor.user_id, actor.tenant_id) != (claim.user_id, tenant_id):
                raise ApiIdentityAccessError("Work price import actor differs.")
            await _require_modules(platform_session, tenant_id)
            service = build_work_price_import_confirmation(session=session, platform_session=platform_session)
            await service.confirm(
                actor=actor, import_id=claim.import_id, trace_id=str(claim.job_id), manage_transaction=False,
            )
            await _require_modules(platform_session, tenant_id)
            queue = WorkPriceImportJobQueue(
                session=session, tenant_id=tenant_id, resource_type=APPLY_RESOURCE_TYPE, model=model,
            )
            await queue.mark_ready(
                job_id=claim.job_id, lease_owner=claim.owner, now=clock(),
                result_reference=f"{APPLY_RESOURCE_TYPE}:{claim.import_id}",
            )
        return claim.job_id
    except JobLeaseLostError:
        raise
    except (ApiIdentityAccessError, ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
            ModuleDisabledError, SuiteDisabledError):
        error_code = "WORK_PRICE_IMPORT_ACCESS_UNAVAILABLE"
    except WorkPriceImportConflictError:
        error_code = "WORK_PRICE_IMPORT_PREVIEW_CHANGED"
    except (PriceBookValidationError, WorkPricePreviewArtifactError):
        error_code = "WORK_PRICE_IMPORT_PREVIEW_INVALID"
    except Exception:
        error_code = "WORK_PRICE_IMPORT_APPLY_UNAVAILABLE"

    # The price transaction has rolled back. Only the original lease may record failure.
    async with scoped_transaction(tenant_id=tenant_id) as session:
        await _lock_claim(session=session, model=model, claim=claim, now=clock())
        queue = WorkPriceImportJobQueue(
            session=session, tenant_id=tenant_id, resource_type=APPLY_RESOURCE_TYPE, model=model,
        )
        return await queue.mark_failed(
            job_id=claim.job_id, lease_owner=claim.owner, error_code=error_code, now=clock(),
        )


async def process_work_price_apply_once(
    *, tenant_id, platform_session_factory, lease_owner, lease_seconds, timeout_seconds,
):
    if not 0 < timeout_seconds < lease_seconds:
        raise ValueError("The work price import timeout must be shorter than its lease.")
    async with platform_session_factory() as platform_session:
        return await asyncio.wait_for(
            run_work_price_apply_once(
                tenant_id=tenant_id, platform_session=platform_session, lease_owner=lease_owner,
                lease_duration=timedelta(seconds=lease_seconds), clock=lambda: datetime.now(timezone.utc),
            ),
            timeout=timeout_seconds,
        )
