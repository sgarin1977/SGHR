"""Local authorized payment/audit tests; no native or public-flow claim."""
# CON_B013_AUTHORIZED_BANK_TRANSFER_V1
import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import (
    Column, DateTime, JSON, MetaData, Numeric, Table,
    func, insert, select, update,
)
from sqlalchemy.dialects import postgresql

from database.models import PlatformSubscriptionPlan
from database.repositories.platform_module_payments import PAYMENTS
from database.repositories.platform_module_payment_plans import (
    PlatformModulePaymentPlanRepository,
)
from services.platform_subscription_admin import SubscriptionAdminDenied
from services.platform_module_bank_transfer import (
    GUARD_KEY,
    ModuleBankTransferRequest,
    ModuleBankTransferValidationError,
    ModuleBankTransferUnavailable,
    ModuleBankTransferOperationError,
    PlatformModuleBankTransferService,
    build_platform_module_bank_transfer_service,
)
from test_platform_subscription_admin import admin_case
from test_platform_manual_module_access import access_case, NOW
from test_platform_module_payment_repository import (
    LocalPaymentRepository, NullableUTC,
)
from test_platform_subscription_plans import ExactDecimal


class LocalPlanRepository(PlatformModulePaymentPlanRepository):
    async def require_runtime(self):
        assert self.session.get_bind().dialect.name == "sqlite"
        transaction = self.session.get_transaction()
        assert transaction is not None and transaction.is_active
        return transaction


def portable(source):
    if isinstance(source.type, Numeric):
        kind = ExactDecimal()
    elif isinstance(source.type, DateTime):
        kind = NullableUTC()
    elif isinstance(source.type, JSON):
        kind = JSON()
    else:
        kind = source.type.copy()
    return Column(
        source.name, kind,
        primary_key=source.primary_key, nullable=source.nullable,
    )


@pytest.fixture
def bank_case(access_case):
    c = access_case
    metadata = MetaData()
    payments = Table("payments", metadata, *[portable(column) for column in PAYMENTS.c])
    plans = Table(
        "subscription_plans", metadata,
        *[portable(column) for column in PlatformSubscriptionPlan.__table__.c],
    )
    metadata.create_all(c.sync.get_bind())
    c.plan_id = uuid4()
    c.plan_values = {
        "id": c.plan_id, "module_code": "CONSTRUCTION",
        "code": "CONSTRUCTION_TEST", "name": "Explicit test plan",
        "description": None, "price": Decimal("99.90"), "currency": "EUR",
        "billing_period": "month", "quota_mode": "LIMITED", "quota_limit": 25,
        "status": "active", "row_version": 3,
        "created_by_user_id": c.actor.user_id,
        "created_at": NOW - timedelta(days=1),
        "updated_at": NOW - timedelta(days=1),
    }
    c.sync.execute(insert(plans).values(**c.plan_values))
    c.sync.commit()
    c.sync.begin()
    c.payment_table, c.plan_table = payments, plans
    c.payments = LocalPaymentRepository(c.session)
    c.payments.table = payments
    c.payment_plans = LocalPlanRepository(c.session)
    c.payment_plans.table = plans
    c.bank_service = PlatformModuleBankTransferService(
        session=c.session,
        payments=c.payments,
        targets=c.access_repository,
        plans=c.payment_plans,
        admin_policy=c.policy,
        events=c.events,
        now_provider=lambda: NOW,
    )
    return c


def request(c, **changes):
    return ModuleBankTransferRequest(**{
        "tenant_id": c.target, "plan_id": c.plan_id,
        "amount": Decimal("99.90"), "currency": "EUR",
        "paid_at": NOW - timedelta(hours=1),
        "period_start": NOW,
        "period_end": NOW + timedelta(days=30),
        "payment_reference": "Explicit bank transfer reference",
        **changes,
    })


async def record(c, **changes):
    return await c.bank_service.record(
        actor=c.actor, request=request(c, **changes),
        trace_id="module-bank-transfer-test",
    )


def count(c, table):
    return c.sync.scalar(select(func.count()).select_from(table))


@pytest.mark.asyncio
async def test_received_payment_snapshot_and_audit_share_caller_transaction(bank_case):
    c = bank_case
    transaction = c.sync.get_transaction()
    result = await record(c)
    payment = c.sync.execute(select(c.payment_table)).mappings().one()
    context = payment["metadata"]["platform_module_payment"]
    assert payment["id"] == result.payment.payment_id
    assert payment["tenant_id"] == c.target
    assert payment["invoice_id"] is None and payment["user_id"] is None
    assert payment["subscription_id"] is None
    assert payment["provider"] is None and payment["provider_payment_id"] is None
    assert payment["payment_method"] == "bank_transfer" and payment["status"] == "paid"
    assert payment["amount"] == Decimal("99.90")
    assert isinstance(payment["amount"], Decimal)
    assert context["plan"]["id"] == str(c.plan_id)
    assert context["plan"]["row_version"] == 3
    assert context["plan"]["quota_mode"] == "LIMITED"
    assert context["plan"]["quota_limit"] == 25
    assert context["recorded_by_user_id"] == str(c.actor.user_id)
    audit = c.sync.execute(select(c.audits)).mappings().one()
    assert audit["id"] == result.audit_event_id
    assert audit["tenant_id"] == c.target
    assert audit["user_id"] == c.actor.user_id
    assert audit["entity_id"] == payment["id"]
    assert audit["payload"]["amount"] == "99.90"
    assert audit["payload"]["plan"] == context["plan"]
    assert c.sync.get_transaction() is transaction
    assert count(c, c.entitlements) == 1
    assert c.actor.roles == ("client",)
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_actual_amount_is_not_replaced_by_current_plan_price(bank_case):
    c = bank_case
    result = await record(c, amount=Decimal("19.90"))
    payment = c.sync.execute(select(c.payment_table)).mappings().one()
    assert payment["amount"] == result.payment.amount == Decimal("19.90")
    assert payment["metadata"]["platform_module_payment"]["plan"]["price"] == "99.90"
    assert count(c, c.entitlements) == 1


@pytest.mark.asyncio
async def test_explicit_open_ended_period_is_preserved(bank_case):
    c = bank_case
    result = await record(c, period_end=None)
    payment = c.sync.execute(select(c.payment_table)).mappings().one()
    assert result.payment.period_end is None
    assert payment["metadata"]["platform_module_payment"]["period_end"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"amount": Decimal("0.001")},
    {"amount": 99.90},
    {"amount": Decimal("NaN")},
    {"currency": "ZZZ"},
    {"paid_at": None},
    {"period_end": NOW},
    {"payment_reference": " "},
])
async def test_invalid_request_is_rejected_before_sql(bank_case, changes):
    c = bank_case
    before = c.session.executions
    with pytest.raises(ModuleBankTransferValidationError):
        await record(c, **changes)
    assert c.session.executions == before
    assert count(c, c.payment_table) == 0
    assert count(c, c.audits) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN", "finance_admin"])
async def test_other_roles_cannot_record_module_payment(bank_case, role):
    c = bank_case
    c.fresh = replace(c.actor, roles=(role,))
    with pytest.raises(SubscriptionAdminDenied):
        await record(c)
    assert count(c, c.payment_table) == 0
    assert count(c, c.audits) == 0


@pytest.mark.asyncio
async def test_stale_role_claim_does_not_replace_canonical_role_lock(bank_case):
    c = bank_case
    c.actor = replace(c.actor, roles=("super_admin",))
    c.sync.execute(update(c.roles).values(status="revoked"))
    c.sync.commit()
    c.sync.begin()
    with pytest.raises(SubscriptionAdminDenied):
        await record(c)
    assert count(c, c.payment_table) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["organization", "plan", "inactive_plan", "other_module"])
async def test_unavailable_target_never_creates_payment(bank_case, failure):
    c = bank_case
    changes = {}
    if failure == "organization":
        changes["tenant_id"] = uuid4()
    elif failure == "plan":
        changes["plan_id"] = uuid4()
    else:
        c.sync.execute(update(c.plan_table).values(**(
            {"status": "inactive"} if failure == "inactive_plan"
            else {"module_code": "OTHER"}
        )))
        c.sync.commit()
        c.sync.begin()
    with pytest.raises(ModuleBankTransferUnavailable):
        await record(c, **changes)
    assert count(c, c.payment_table) == 0
    assert count(c, c.audits) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "cancel", "revoked_after_audit"])
async def test_payment_and_real_audit_roll_back_together(bank_case, failure):
    c = bank_case
    original = c.events.create_event

    async def failing(**kwargs):
        audit = await original(**kwargs)
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "revoked_after_audit":
            c.sync.execute(update(c.roles).values(status="revoked"))
            return audit
        raise RuntimeError("Private audit fault")

    c.events.create_event = AsyncMock(side_effect=failing)
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else SubscriptionAdminDenied if failure == "revoked_after_audit"
        else ModuleBankTransferOperationError
    )
    with pytest.raises(expected):
        await record(c)
    assert count(c, c.payment_table) == 0
    assert count(c, c.audits) == 0
    assert count(c, c.entitlements) == 1
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_outer_workflow_can_rollback_payment_and_audit(bank_case):
    c = bank_case
    await record(c)
    assert count(c, c.payment_table) == 1
    assert count(c, c.audits) == 1
    await c.session.rollback()
    assert count(c, c.payment_table) == 0
    assert count(c, c.audits) == 0


@pytest.mark.asyncio
async def test_intercepted_premature_commit_aborts_recording(bank_case):
    c = bank_case
    original = c.payments.insert_bank_transfer

    async def premature(**kwargs):
        payment = await original(**kwargs)
        try:
            c.sync.commit()
        except ModuleBankTransferOperationError:
            pass
        return payment

    c.payments.insert_bank_transfer = premature
    with pytest.raises(ModuleBankTransferOperationError):
        await record(c)
    assert count(c, c.payment_table) == 0
    assert count(c, c.audits) == 0


@pytest.mark.asyncio
async def test_native_plan_lookup_serializes_exact_active_construction_plan(bank_case):
    c = bank_case
    c.session.statements.clear()
    plan = await c.payment_plans.lock_active(plan_id=c.plan_id)
    assert plan["id"] == c.plan_id
    sql = str(c.session.statements[-1].compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    ))
    assert "FOR SHARE" in sql
    assert "CONSTRUCTION" in sql
    assert "active" in sql


def test_factory_is_single_session_and_opens_no_connection(bank_case):
    c = bank_case
    before = c.session.executions
    service = build_platform_module_bank_transfer_service(c.session)
    for port in (
        service.payments, service.targets, service.plans,
        service.admin_policy, service.events,
    ):
        assert port.session is c.session
    assert c.session.executions == before
