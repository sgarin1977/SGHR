"""One bounded internal Platform expiration transaction."""
# CON_B011_ENTITLEMENT_EXPIRATION_RUNTIME_V1
import asyncio
import math
from uuid import UUID

from api.settings import ApiSubscriptionSettings
from services.platform_entitlement_expiration import (
    EntitlementExpirationResult,
    build_platform_entitlement_expiration_service,
)


async def process_entitlement_expiration_once(
    *, session_factory, settings, limit=100, timeout_seconds=30,
    service_factory=build_platform_entitlement_expiration_service,
):
    if (
        not isinstance(settings, ApiSubscriptionSettings)
        or not callable(session_factory) or not callable(service_factory)
        or type(limit) is not int or not 1 <= limit <= 100
        or type(timeout_seconds) not in (int, float)
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= 300
    ):
        raise ValueError("Invalid expiration runtime configuration.")

    # Validate and snapshot the same configuration type used by the API.
    config = ApiSubscriptionSettings(
        grace_period_seconds=settings.grace_period_seconds,
    )

    async def execute():
        async with session_factory() as session:
            async with session.begin():
                transaction = session.get_transaction()
                service = service_factory(
                    session=session,
                    grace_period_seconds=config.grace_period_seconds,
                )
                results = await service.run_batch(limit=limit)
                if (
                    not isinstance(results, tuple) or len(results) > limit
                    or transaction is None or transaction.is_active is not True
                    or session.get_transaction() is not transaction
                    or session.get_nested_transaction() is not None
                ):
                    raise ValueError("Expiration transaction or result differs.")

                identifiers, audit_ids = set(), set()
                for result in results:
                    if not isinstance(result, EntitlementExpirationResult):
                        raise ValueError("Expiration receipt type differs.")
                    state = result.entitlement
                    if (
                        not isinstance(result.audit_event_id, UUID)
                        or not isinstance(state.id, UUID)
                        or not isinstance(state.tenant_id, UUID)
                        or state.module_code != "CONSTRUCTION"
                        or state.status not in ("GRACE_PERIOD", "EXPIRED")
                        or result.previous_status not in (
                            "FREE", "ACTIVE", "GRACE_PERIOD",
                        )
                        or state.status == result.previous_status
                        or type(state.row_version) is not int
                        or state.row_version < 2
                        or state.id in identifiers
                        or result.audit_event_id in audit_ids
                    ):
                        raise ValueError("Expiration receipt context differs.")
                    identifiers.add(state.id)
                    audit_ids.add(result.audit_event_id)
            # The outer transaction has committed before results are returned.
            return results

    # Include transaction completion and session cleanup in the bounded task.
    # A connection failure during commit can have an uncertain outcome;
    # repeated execution reads current statuses instead of replaying mutations.
    return await asyncio.wait_for(execute(), timeout=timeout_seconds)
