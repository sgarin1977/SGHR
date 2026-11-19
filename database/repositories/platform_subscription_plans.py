"""Read-only global Platform plan catalog; caller authorizes the request."""
import re
from uuid import UUID

from sqlalchemy import select

from database.models import PlatformSubscriptionPlan


def module_code(value):
    if type(value) is not str or re.fullmatch(
        r"[A-Z][A-Z0-9_]{0,63}", value,
    ) is None:
        raise ValueError("An exact module code is required.")
    return value


class PlatformSubscriptionPlanRepository:
    def __init__(self, session):
        self.session = session
        self.table = PlatformSubscriptionPlan.__table__

    async def list_active(self, *, module_code, after_id=None, limit=21):
        globals()["module_code"](module_code)
        if (
            after_id is not None and not isinstance(after_id, UUID)
            or type(limit) is not int or not 1 <= limit <= 101
        ):
            raise ValueError("Invalid catalog page.")
        c = self.table.c
        query = select(self.table).where(
            c.module_code == module_code, c.status == "active",
        )
        if after_id is not None:
            query = query.where(c.id > after_id)
        query = query.order_by(c.id).limit(limit)
        result = await self.session.execute(
            query.execution_options(autoflush=False),
        )
        return result.mappings().all()

    async def get_active(self, *, module_code, plan_id):
        globals()["module_code"](module_code)
        if not isinstance(plan_id, UUID):
            raise ValueError("An exact plan UUID is required.")
        c = self.table.c
        result = await self.session.execute(
            select(self.table).where(
                c.module_code == module_code,
                c.status == "active",
                c.id == plan_id,
            ).execution_options(autoflush=False),
        )
        return result.mappings().one_or_none()
