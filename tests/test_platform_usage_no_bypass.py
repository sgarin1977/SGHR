"""CON-B019 local admission regressions.

Uses the existing production admission service and repository with the
explicit local domain adapter. Does not claim production Estimate archive,
export generation, PostgreSQL locking or native acceptance.
"""
# CON_B019_USAGE_NO_BYPASS_V1
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update

from services.platform_module_usage import (
    UsageResource,
    UsageAuthorizationDenied,
    UsageQuotaExhausted,
)
from test_platform_module_entitlements import entitlement_case
from test_platform_module_usage_repository import (
    usage_case, rows, acquire, append,
)
from test_platform_module_usage_service import (
    admission_case, admit, perform, action_count, audit_count,
)

TRIGGERS = (
    "ESTIMATE_SUBMIT",
    "OFFER_CREATE",
    "OFFER_PUBLISH",
    "CLIENT_EXPORT",
)


def ledger(c):
    return [dict(row) for row in rows(c)]


def add_resource(c, *, unit_id=None, unit_type="ROOT_ESTIMATE"):
    resource = UsageResource(
        "CHANGE_ORDER" if unit_type == "CHANGE_ORDER"
        else "ESTIMATE_VERSION",
        uuid4(),
    )
    c.sync.execute(insert(c.documents).values(
        id=resource.id,
        tenant_id=c.actor.tenant_id,
        unit_type=unit_type,
        unit_id=c.unit if unit_id is None else unit_id,
        actions=0,
    ))
    c.sync.commit()
    return resource


async def act(c, *, resource=None, trigger="ESTIMATE_SUBMIT"):
    resource = resource or c.resource
    async with admit(c, resource=resource, trigger=trigger) as admission:
        await perform(
            c, admission, resource=resource, trigger=trigger,
        )
    c.sync.commit()
    return admission


async def fill_remaining(c, count):
    _, pool = await acquire(c)
    for _ in range(count):
        await append(c, pool, unit_id=uuid4())
    c.sync.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_trigger", TRIGGERS)
@pytest.mark.parametrize("next_trigger", TRIGGERS)
async def test_first_action_counts_once_across_other_resource_versions(
    admission_case, first_trigger, next_trigger,
):
    c = admission_case
    resources = [c.resource] + [add_resource(c) for _ in range(3)]

    first = await act(c, resource=resources[0], trigger=first_trigger)
    original = ledger(c)

    assert len(original) == 1
    assert original[0]["unit_type"] == "ROOT_ESTIMATE"
    assert original[0]["unit_id"] == c.unit
    assert original[0]["trigger_code"] == first_trigger
    assert original[0]["audit_event_id"] == first.usage.audit_event_id
    assert original[0]["quantity"] == 1

    for resource in resources[1:]:
        following = await act(
            c, resource=resource, trigger=next_trigger,
        )
        assert following.already_counted
        assert not following.requires_record
        assert following.usage == first.usage
        assert ledger(c) == original

    assert action_count(c) == 4


@pytest.mark.asyncio
async def test_repeated_exports_keep_original_actor_audit_and_usage(
    admission_case,
):
    c = admission_case
    first_actor = c.actor.user_id
    first = await act(c, trigger="OFFER_PUBLISH")
    original = ledger(c)
    before_audits = audit_count(c)

    # The fixture's identity port follows c.actor and verifies its tenant.
    # This models another authorized member using the same organization unit.
    c.actor = replace(c.actor, user_id=c.other_actor)

    for _ in range(4):
        exported = await act(c, trigger="CLIENT_EXPORT")
        assert exported.already_counted
        assert exported.usage == first.usage
        assert ledger(c) == original

    assert original[0]["actor_user_id"] == first_actor
    assert original[0]["trigger_code"] == "OFFER_PUBLISH"
    assert action_count(c) == 5
    # Business actions may have their own audits; usage stays unchanged.
    assert audit_count(c) == before_audits + 4


@pytest.mark.asyncio
async def test_additional_work_is_separate_even_with_same_uuid(
    admission_case,
):
    c = admission_case
    root = await act(c)
    change = add_resource(
        c, unit_type="CHANGE_ORDER", unit_id=c.unit,
    )

    first_change = await act(
        c, resource=change, trigger="OFFER_CREATE",
    )
    original = ledger(c)

    assert len(original) == 2
    assert {
        (row["unit_type"], row["unit_id"])
        for row in original
    } == {
        ("ROOT_ESTIMATE", c.unit),
        ("CHANGE_ORDER", c.unit),
    }
    assert root.usage.id != first_change.usage.id

    another_version = add_resource(
        c, unit_type="CHANGE_ORDER", unit_id=c.unit,
    )
    for trigger in TRIGGERS:
        following = await act(
            c, resource=another_version, trigger=trigger,
        )
        assert following.already_counted
        assert following.usage == first_change.usage
        assert ledger(c) == original


@pytest.mark.asyncio
async def test_removing_local_resource_does_not_remove_or_refund_usage(
    admission_case,
):
    c = admission_case
    first = await act(c, trigger="CLIENT_EXPORT")
    original = ledger(c)

    # Remove only the local domain projection, never the usage ledger.
    c.sync.execute(c.documents.delete().where(
        c.documents.c.id == c.resource.id,
    ))
    c.sync.commit()

    assert c.sync.scalar(select(c.documents.c.id).where(
        c.documents.c.id == c.resource.id,
    )) is None
    assert ledger(c) == original

    _, pool = await acquire(c)
    assert await c.usage_repo.used_quantity(pool) == 1
    c.sync.commit()

    surviving_version = add_resource(c)
    following = await act(
        c, resource=surviving_version, trigger="CLIENT_EXPORT",
    )
    assert following.already_counted
    assert following.usage == first.usage
    assert ledger(c) == original


@pytest.mark.asyncio
async def test_full_pool_remains_full_after_counted_resource_is_removed(
    admission_case,
):
    c = admission_case
    first = await act(c)
    await fill_remaining(c, 9)
    original = ledger(c)
    assert len(original) == 10

    c.sync.execute(c.documents.delete().where(
        c.documents.c.id == c.resource.id,
    ))
    c.sync.commit()

    survivor = add_resource(c)
    exported = await act(
        c, resource=survivor, trigger="CLIENT_EXPORT",
    )
    assert exported.already_counted
    assert exported.usage == first.usage
    assert ledger(c) == original

    fresh_root = add_resource(c, unit_id=uuid4())
    before_audits = audit_count(c)
    before_actions = action_count(c)

    with pytest.raises(UsageQuotaExhausted):
        async with admit(
            c, resource=fresh_root, trigger="OFFER_CREATE",
        ):
            pytest.fail("Deleted resources must not restore free quota.")

    assert ledger(c) == original
    assert audit_count(c) == before_audits
    assert action_count(c) == before_actions
    _, pool = await acquire(c)
    assert await c.usage_repo.used_quantity(pool) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["membership", "permission", "module"])
async def test_prior_debit_does_not_replace_fresh_authorization(
    admission_case, failure,
):
    c = admission_case
    await act(c)
    original = ledger(c)
    before_audits = audit_count(c)
    before_actions = action_count(c)

    if failure == "membership":
        c.member = False
    elif failure == "permission":
        c.allowed = False
    else:
        c.sync.execute(update(c.tenant_suites).where(
            c.tenant_suites.c.tenant_id == c.actor.tenant_id,
        ).values(status="disabled"))
        c.sync.commit()

    with pytest.raises(UsageAuthorizationDenied):
        async with admit(c, trigger="CLIENT_EXPORT"):
            pytest.fail("A prior debit is not current action authority.")

    assert ledger(c) == original
    assert audit_count(c) == before_audits
    assert action_count(c) == before_actions


@pytest.mark.asyncio
async def test_counted_root_cannot_be_rebound_during_another_action(
    admission_case,
):
    c = admission_case
    await act(c)
    original = ledger(c)
    before_audits = audit_count(c)
    before_actions = action_count(c)

    with pytest.raises(UsageAuthorizationDenied):
        async with admit(c, trigger="CLIENT_EXPORT") as admission:
            assert admission.already_counted
            await perform(c, admission, trigger="CLIENT_EXPORT")
            c.sync.execute(update(c.documents).where(
                c.documents.c.id == c.resource.id,
            ).values(unit_id=uuid4()))

    assert ledger(c) == original
    assert audit_count(c) == before_audits
    assert action_count(c) == before_actions
    assert c.sync.scalar(select(c.documents.c.unit_id).where(
        c.documents.c.id == c.resource.id,
    )) == c.unit
