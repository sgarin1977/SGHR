"""Calculate fixed work lines from the selected project price book and explicit adjustments."""
from datetime import date
from decimal import Decimal
from uuid import UUID

from database.repositories.construction import ConstructionAccessRepository
from database.repositories.construction.construction_project_work_pricing import ConstructionProjectWorkPricingRepository
from database.repositories.event import EventRepository
from database.repositories.platform_membership_serialization import PlatformMembershipSerializationRepository
from services.construction.construction_price_books import (
    READ, ConstructionPriceBookAccess, PriceBookNotFoundError, PriceBookValidationError, _state as book_state,
)
from services.construction.construction_pricing_profiles import ConstructionPricingProfileService
from services.construction.construction_project_pricing_adjustments import ConstructionProjectPricingAdjustmentService
from services.construction.construction_work_prices import _state as work_price_state
from services.construction.construction_work_pricing import (
    ConstructionWorkPricingValidationError, calculate_fixed_work_line,
)


class ConstructionProjectWorkPricingService(ConstructionPriceBookAccess):
    async def calculate_fixed_line(self, *, actor, project_id, work_item_id, profile_id, quantity, as_of):
        if (
            any(not isinstance(value, UUID) for value in (project_id, work_item_id, profile_id))
            or type(as_of) is not date
            or not isinstance(quantity, Decimal) or not quantity.is_finite() or quantity < 0
        ):
            raise PriceBookValidationError("Project work price inputs are invalid.")

        async with self._operation(actor, READ, project_id=project_id) as transaction:
            sources = await self.repository.get_fixed_sources(
                tenant_id=actor.tenant_id, project_id=project_id, work_item_id=work_item_id,
                profile_id=profile_id, as_of=as_of,
            )
            await self._authorize(actor, READ, transaction, project_id=project_id)
            if sources is None:
                raise PriceBookNotFoundError("Selected work price sources are unavailable.")

            book = book_state(sources.book, actor.tenant_id, sources.book["id"])
            price = work_price_state(
                sources.price, tenant_id=actor.tenant_id, book_id=book.id,
                price_id=sources.price["id"], currency=book.currency,
            )
            profile = ConstructionPricingProfileService._state(
                sources.profile, tenant_id=actor.tenant_id, profile_id=profile_id,
            )
            adjustments = tuple(
                ConstructionProjectPricingAdjustmentService._state(
                    row, tenant_id=actor.tenant_id, project_id=project_id, adjustment_id=row["id"],
                )
                for row in sources.adjustments
            )
            try:
                return calculate_fixed_work_line(
                    tenant_id=actor.tenant_id, project_id=project_id, work_item_id=work_item_id,
                    price_book=book, work_price=price, profile=profile, adjustments=adjustments, quantity=quantity,
                )
            except ConstructionWorkPricingValidationError as error:
                raise PriceBookValidationError(str(error)) from None


def build_project_work_pricing_service(*, session):
    return ConstructionProjectWorkPricingService(
        session=session, repository=ConstructionProjectWorkPricingRepository(session),
        access_repository=ConstructionAccessRepository(session), event_repository=EventRepository(session),
        serialization=PlatformMembershipSerializationRepository(session),
    )
