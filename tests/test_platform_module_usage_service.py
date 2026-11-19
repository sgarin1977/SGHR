"""Local admission/domain-adapter composition; no production domain or native claims."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Text, Uuid, func, insert, select, update

from database.repositories.platform_membership_serialization import (
    PlatformMembershipSerializationReceipt,
)
from database.repositories.white_label import WhiteLabelRepository
from services.api_identity import ApiIdentityAccessError
from services.platform_module_usage import (
    GUARD_KEY, UsageResource, UsageAuthority,
    UsageAuthorizationDenied, UsageModuleDisabled, UsagePoolUnavailable,
    UsageQuotaExhausted, UsageProtocolError, UsageOperationError,
    PlatformModuleUsageAdmissionService,
    build_platform_construction_free_usage_service,
)
from test_platform_module_usage_repository import usage_case, rows, acquire, append
from test_platform_module_entitlements import entitlement_case, NOW


class LocalDomainAdapter:
    """Explicit test-only canonical lookup, not an Estimate domain implementation."""
    def __init__(self, c):
        self.c, self.session = c, c.session

    def proof(self, *, actor, resource, trigger_code, transaction):
        c = self.c
        if not c.allowed:
            raise UsageAuthorizationDenied("Domain action unavailable.")
        row = c.sync.execute(select(c.documents).where(
            c.documents.c.id == resource.id,
            c.documents.c.tenant_id == actor.tenant_id,
        )).mappings().one_or_none()
        if row is None:
            raise UsageAuthorizationDenied("Domain resource unavailable.")
        return UsageAuthority(
            actor.tenant_id, actor.user_id, "CONSTRUCTION", c.module,
            resource.kind, resource.id, trigger_code,
            row["unit_type"], row["unit_id"], True, transaction,
        )

    async def authorize_usage(self, **values):
        self.c.order.append("domain")
        return self.proof(**{key: values[key] for key in (
            "actor", "resource", "trigger_code", "transaction",
        )})

    async def revalidate_usage(self, **values):
        proof = self.proof(**{key: values[key] for key in (
            "actor", "resource", "trigger_code", "transaction",
        )})
        identifier = values["audit_event_id"]
        if identifier is not None:
            c = self.c
            fact = c.sync.execute(select(c.audit_facts).where(
                c.audit_facts.c.id == identifier,
                c.audit_facts.c.tenant_id == values["actor"].tenant_id,
                c.audit_facts.c.user_id == values["actor"].user_id,
                c.audit_facts.c.resource_id == values["resource"].id,
                c.audit_facts.c.trigger_code == values["trigger_code"],
                c.audit_facts.c.unit_id == proof.unit_id,
            )).mappings().one_or_none()
            if fact is None:
                raise UsageAuthorizationDenied("Business action/audit binding unavailable.")
        return proof


@pytest.fixture
def admission_case(usage_case):
    c = usage_case
    # Baseline admission scenarios exercise an organization with only its FREE pool.
    c.sync.execute(c.table.delete().where(c.table.c.id == UUID(int=3)))
    metadata = MetaData()
    c.documents = Table("local_domain_documents", metadata,
        Column("id", Uuid, primary_key=True),
        Column("tenant_id", Uuid, nullable=False),
        Column("unit_type", Text, nullable=False),
        Column("unit_id", Uuid, nullable=False),
        Column("actions", Integer, nullable=False))
    c.audit_facts = Table("local_domain_audits", metadata,
        Column("id", Uuid, primary_key=True),
        Column("tenant_id", Uuid), Column("user_id", Uuid),
        Column("resource_id", Uuid), Column("unit_id", Uuid),
        Column("trigger_code", Text))
    metadata.create_all(c.sync.get_bind())
    c.resource = UsageResource("ESTIMATE_VERSION", uuid4())
    c.sync.execute(insert(c.documents).values(
        id=c.resource.id, tenant_id=c.actor.tenant_id,
        unit_type="ROOT_ESTIMATE", unit_id=c.unit, actions=0,
    ))
    c.sync.commit()
    c.sync.begin()
    c.session.sync_session = c.sync
    c.allowed, c.member, c.clock_now = True, True, NOW
    c.order = []

    async def identity(**values):
        if not c.member:
            raise ApiIdentityAccessError("Identity unavailable.")
        assert values == {"user_id": c.actor.user_id, "tenant_id": c.actor.tenant_id}
        return c.actor

    async def serialize(**values):
        c.order.append("member")
        return PlatformMembershipSerializationReceipt(
            values["tenant_id"], values["user_id"], c.session.get_transaction(),
        )

    original = c.usage_repo.lock_scope
    async def scope(**values):
        c.order.append("tenant")
        return await original(**values)
    c.usage_repo.lock_scope = AsyncMock(side_effect=scope)
    c.identity = NS(session=c.session, require_actor=AsyncMock(side_effect=identity))
    c.serializer = NS(session=c.session, lock_member=AsyncMock(side_effect=serialize))
    c.adapter = LocalDomainAdapter(c)
    c.service = PlatformModuleUsageAdmissionService(
        session=c.session, repository=c.usage_repo, identity=c.identity,
        modules=WhiteLabelRepository(c.session), serializer=c.serializer,
        domain_adapter=c.adapter, now_provider=lambda: c.clock_now,
    )
    return c


def start(c):
    if not c.sync.in_transaction():
        c.sync.begin()


def admit(c, *, resource=None, trigger="ESTIMATE_SUBMIT"):
    start(c)
    return c.service.admit(
        actor=c.actor, resource=resource or c.resource,
        trigger_code=trigger, trace_id="local-usage-admission",
    )


async def perform(c, admission, *, resource=None, trigger="ESTIMATE_SUBMIT"):
    resource = resource or c.resource
    document = c.sync.execute(select(c.documents).where(
        c.documents.c.id == resource.id,
    )).mappings().one()
    c.sync.execute(update(c.documents).where(
        c.documents.c.id == resource.id,
    ).values(actions=c.documents.c.actions + 1))
    audit = uuid4()
    c.sync.execute(insert(c.audit_table).values(
        id=audit, tenant_id=c.actor.tenant_id, user_id=c.actor.user_id,
    ))
    c.sync.execute(insert(c.audit_facts).values(
        id=audit, tenant_id=c.actor.tenant_id, user_id=c.actor.user_id,
        resource_id=resource.id, unit_id=document["unit_id"], trigger_code=trigger,
    ))
    if admission.requires_record:
        await admission.record(audit_event_id=audit)
    return audit


def action_count(c):
    return c.sync.scalar(select(func.sum(c.documents.c.actions))) or 0


def audit_count(c):
    return c.sync.scalar(select(func.count()).select_from(c.audit_table))


@pytest.mark.asyncio
async def test_new_unit_domain_write_audit_and_usage_share_caller_transaction(admission_case):
    c = admission_case
    transaction = c.sync.get_transaction()
    async with admit(c) as admission:
        assert admission.requires_record and not admission.already_counted
        audit = await perform(c, admission)
        assert admission.usage.audit_event_id == audit
    assert c.sync.get_transaction() is transaction
    assert c.order[:3] == ["member", "tenant", "domain"]
    assert len(rows(c)) == 1 and action_count(c) == 1
    assert audit_count(c) == 4
    c.sync.commit()
    assert admission.usage.quantity == 1
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_already_counted_unit_requires_no_second_ledger_or_billing_audit(admission_case):
    c = admission_case
    async with admit(c) as first:
        await perform(c, first)
    c.sync.commit()
    identifier = first.usage.id
    before_audits = audit_count(c)
    async with admit(c) as replay:
        assert replay.already_counted and not replay.requires_record
    assert replay.usage.id == identifier
    assert len(rows(c)) == 1 and audit_count(c) == before_audits


@pytest.mark.asyncio
async def test_another_version_uses_same_server_resolved_root(admission_case):
    c = admission_case
    async with admit(c) as first:
        await perform(c, first)
    c.sync.commit()
    another = UsageResource("ESTIMATE_VERSION", uuid4())
    c.sync.execute(insert(c.documents).values(
        id=another.id, tenant_id=c.actor.tenant_id,
        unit_type="ROOT_ESTIMATE", unit_id=c.unit, actions=0,
    ))
    c.sync.commit()
    async with admit(c, resource=another, trigger="CLIENT_EXPORT") as second:
        assert second.already_counted
        await perform(c, second, resource=another, trigger="CLIENT_EXPORT")
    assert second.usage.id == first.usage.id
    assert len(rows(c)) == 1 and action_count(c) == 2
    assert audit_count(c) == 5


@pytest.mark.asyncio
async def test_standalone_change_order_counts_separately(admission_case):
    c = admission_case
    async with admit(c) as first:
        await perform(c, first)
    c.sync.commit()
    change = UsageResource("CHANGE_ORDER", uuid4())
    c.sync.execute(insert(c.documents).values(
        id=change.id, tenant_id=c.actor.tenant_id,
        unit_type="CHANGE_ORDER", unit_id=uuid4(), actions=0,
    ))
    c.sync.commit()
    async with admit(c, resource=change, trigger="CLIENT_EXPORT") as second:
        await perform(c, second, resource=change, trigger="CLIENT_EXPORT")
    assert len(rows(c)) == 2
    assert second.usage.unit_type == "CHANGE_ORDER"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing_record", "audit_binding", "domain_error", "cancel", "double_record"])
async def test_failures_roll_back_domain_audit_and_usage(admission_case, failure):
    c = admission_case
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else UsageAuthorizationDenied if failure == "audit_binding"
        else UsageProtocolError if failure in ("missing_record", "double_record")
        else UsageOperationError
    )
    with pytest.raises(expected):
        async with admit(c) as admission:
            if failure == "audit_binding":
                await admission.record(audit_event_id=c.audit)
            elif failure == "missing_record":
                c.sync.execute(update(c.documents).values(actions=1))
            else:
                audit = await perform(c, admission)
                if failure == "cancel":
                    raise asyncio.CancelledError()
                if failure == "double_record":
                    await admission.record(audit_event_id=audit)
                raise RuntimeError("Domain failure after local writes.")
    assert rows(c) == [] and action_count(c) == 0 and audit_count(c) == 3
    assert GUARD_KEY not in c.sync.info


@pytest.mark.asyncio
async def test_commit_inside_admission_is_blocked_before_persistence(admission_case):
    c = admission_case
    with pytest.raises(UsageProtocolError):
        async with admit(c) as admission:
            await perform(c, admission)
            c.sync.commit()
    assert rows(c) == [] and action_count(c) == 0 and audit_count(c) == 3
    assert GUARD_KEY not in c.sync.info
    c.sync.commit()


@pytest.mark.asyncio
async def test_caught_commit_attempt_still_invalidates_admission(admission_case):
    c = admission_case
    with pytest.raises(UsageProtocolError):
        async with admit(c) as admission:
            await perform(c, admission)
            try:
                c.sync.commit()
            except UsageProtocolError:
                pass
    assert rows(c) == [] and action_count(c) == 0


@pytest.mark.asyncio
async def test_record_cannot_be_used_after_context_exit(admission_case):
    c = admission_case
    async with admit(c) as admission:
        audit = await perform(c, admission)
    with pytest.raises(UsageProtocolError):
        await admission.record(audit_event_id=audit)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission", "module", "root", "expiry"])
async def test_authority_and_identity_are_rechecked_before_completion(admission_case, failure):
    c = admission_case
    if failure == "expiry":
        # Isolate entitlement expiry from the independent Suite deadline.
        c.sync.execute(update(c.tenant_suites).where(
            c.tenant_suites.c.tenant_id == c.actor.tenant_id,
        ).values(expires_at=None))
        c.sync.commit()
    expected = UsagePoolUnavailable if failure == "expiry" else UsageAuthorizationDenied
    with pytest.raises(expected):
        async with admit(c) as admission:
            await perform(c, admission)
            if failure == "membership":
                c.member = False
            elif failure == "permission":
                c.allowed = False
            elif failure == "module":
                c.sync.execute(update(c.tenant_suites).values(status="disabled"))
            elif failure == "root":
                c.sync.execute(update(c.documents).values(unit_id=uuid4()))
            else:
                c.clock_now = NOW + timedelta(days=2)
    assert rows(c) == [] and action_count(c) == 0 and audit_count(c) == 3


@pytest.mark.asyncio
async def test_missing_free_pool_does_not_auto_allocate_or_assume_unlimited(admission_case):
    c = admission_case
    c.sync.execute(c.table.delete().where(c.table.c.id == UUID(int=1)))
    c.sync.commit()
    with pytest.raises(UsagePoolUnavailable):
        async with admit(c):
            pytest.fail("No domain operation should run.")
    assert rows(c) == [] and action_count(c) == 0


@pytest.mark.asyncio
async def test_wrong_physical_module_binding_cannot_be_spent(admission_case):
    c = admission_case
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=1)).values(
        module_id=c.other_module,
    ))
    c.sync.commit()
    with pytest.raises(UsagePoolUnavailable):
        async with admit(c):
            pytest.fail("No domain operation should run.")
    assert rows(c) == []


@pytest.mark.asyncio
async def test_exhausted_pool_blocks_new_unit_before_domain_writes(admission_case):
    c = admission_case
    _, pool = await acquire(c)
    for _ in range(10):
        await append(c, pool, unit_id=uuid4())
    c.sync.commit()
    with pytest.raises(UsageQuotaExhausted):
        async with admit(c):
            pytest.fail("No domain operation should run.")
    assert len(rows(c)) == 10 and action_count(c) == 0


@pytest.mark.asyncio
async def test_existing_unit_does_not_need_a_new_active_pool(admission_case):
    c = admission_case
    async with admit(c) as first:
        await perform(c, first)
    c.sync.commit()
    c.sync.execute(update(c.table).where(c.table.c.id == UUID(int=1)).values(
        status="CANCELLED", row_version=2,
    ))
    c.sync.commit()
    async with admit(c) as existing:
        assert existing.already_counted
    assert existing.usage.id == first.usage.id and len(rows(c)) == 1


@pytest.mark.asyncio
async def test_actor_claims_do_not_replace_domain_authorization(admission_case):
    c = admission_case
    c.actor = replace(c.actor, roles=("super_admin",), permissions=(
        "platform.organization.subscriptions.read", "construction.estimates.submit",
    ))
    c.allowed = False
    with pytest.raises(UsageAuthorizationDenied):
        async with admit(c):
            pytest.fail("No domain operation should run.")
    assert rows(c) == []


def test_factory_requires_explicit_single_session_adapter_and_opens_no_connection(admission_case):
    c = admission_case
    before = c.session.executions
    service = build_platform_construction_free_usage_service(
        c.session, domain_adapter=c.adapter,
    )
    assert service.domain_adapter is c.adapter
    for port in (
        service.repository, service.identity, service.modules, service.serializer,
    ):
        assert port.session is c.session
    assert c.session.executions == before
    with pytest.raises(ValueError):
        build_platform_construction_free_usage_service(c.session, domain_adapter=None)
    with pytest.raises(ValueError):
        build_platform_construction_free_usage_service(
            c.session, domain_adapter=NS(
                session=object(), authorize_usage=AsyncMock(), revalidate_usage=AsyncMock(),
            ),
        )


def set_non_free(c, *, quota, policy, **changes):
    from test_platform_module_entitlements import record

    values = dict(
        source_type="MANUAL_FREE", plan_id=None,
        quota_override=quota, post_expiry_policy=policy,
    )
    values.update(changes)
    c.sync.execute(insert(c.table).values(**record(c, 3, **values)))
    c.sync.commit()


def another_unit(c):
    resource = UsageResource("ESTIMATE_VERSION", uuid4())
    c.sync.execute(insert(c.documents).values(
        id=resource.id, tenant_id=c.actor.tenant_id,
        unit_type="ROOT_ESTIMATE", unit_id=uuid4(), actions=0,
    ))
    c.sync.commit()
    return resource


@pytest.mark.asyncio
@pytest.mark.parametrize("quota,quantity", [(1, 1), (None, 0)])
async def test_admission_records_non_free_and_keeps_free_intact(admission_case, quota, quantity):
    c = admission_case
    set_non_free(c, quota=quota, policy="REQUIRE_SUBSCRIPTION")
    async with admit(c) as admission:
        await perform(c, admission)
    assert [(row["entitlement_id"], row["quantity"]) for row in rows(c)] == [
        (UUID(int=3), quantity),
    ]
    c.sync.commit()
    async with admit(c, trigger="CLIENT_EXPORT") as replay:
        assert replay.already_counted and replay.usage.id == admission.usage.id
        await perform(c, replay, trigger="CLIENT_EXPORT")
    assert len(rows(c)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_only_allowed_fallback_debits_the_last_free_unit(admission_case, expired):
    c = admission_case
    status = {"status": "EXPIRED", "valid_until": NOW - timedelta(seconds=1)} if expired else {}
    set_non_free(c, quota=0, policy="FALLBACK_FREE_IF_QUOTA_REMAINS", **status)
    _, free = await acquire(c)
    for _ in range(9):
        await append(c, free, unit_id=uuid4())
    c.sync.commit()
    async with admit(c) as admission:
        audit_id = await perform(c, admission)
    assert (admission.usage.entitlement_id, admission.usage.quantity) == (free.id, 1)
    assert admission.usage.audit_event_id == audit_id
    assert len(rows(c)) == 10

    another = another_unit(c)
    with pytest.raises(UsageQuotaExhausted):
        async with admit(c, resource=another):
            pytest.fail("An exhausted FREE fallback must prevent a new action.")
    assert len(rows(c)) == 10 and action_count(c) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_require_subscription_prevents_spending_free(admission_case, expired):
    from services.platform_module_usage import UsageNonFreeQuotaExhausted, UsageNonFreeUnavailable

    c = admission_case
    status = {"status": "EXPIRED", "valid_until": NOW - timedelta(seconds=1)} if expired else {}
    set_non_free(c, quota=0, policy="REQUIRE_SUBSCRIPTION", **status)
    expected = UsageNonFreeUnavailable if expired else UsageNonFreeQuotaExhausted
    with pytest.raises(expected):
        async with admit(c):
            pytest.fail("REQUIRE_SUBSCRIPTION must prevent the action.")
    assert rows(c) == [] and action_count(c) == 0 and audit_count(c) == 3


@pytest.mark.asyncio
async def test_expiry_at_finalize_rolls_back_instead_of_switching_debit_to_free(admission_case):
    c = admission_case
    set_non_free(
        c, quota=1, policy="FALLBACK_FREE_IF_QUOTA_REMAINS",
        valid_until=NOW + timedelta(seconds=1),
    )
    with pytest.raises(UsageProtocolError, match="decision changed"):
        async with admit(c) as admission:
            await perform(c, admission)
            c.clock_now = NOW + timedelta(seconds=1)
    assert rows(c) == [] and action_count(c) == 0 and audit_count(c) == 3
