"""Local transactions for CON-021 organization work-type draft creation."""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import CheckConstraint, Column, DefaultClause, JSON, Table, Uuid, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from database.repositories.construction.construction_organization_work_types import (
    ConstructionOrganizationWorkTypeRepository,
)
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError, ConstructionOnboardingValidationError,
)
from services.construction.construction_organization_work_types import (
    ConstructionOrganizationWorkTypeService, OrganizationWorkTypeCodeConflict,
    OrganizationWorkTypeSourceUnavailable,
)
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_type_service import WORK, catalog
from test_construction_03_master_work_types import parameter, revision


@pytest.fixture
def organization(catalog):
    c = catalog
    c.sync.rollback()
    metadata = c.table.metadata
    bind = c.sync.get_bind()
    master = Table("master_work_types", metadata, Column("id", Uuid, primary_key=True))
    master.create(bind)

    class LocalRepository(ConstructionOrganizationWorkTypeRepository):
        def _insert(self, table):
            return sqlite_insert(table)

    c.org_repo = LocalRepository(c.session)
    for name in ("work_types", "versions", "parameters"):
        table = getattr(c.org_repo, name).to_metadata(metadata)
        for column in table.c:
            if isinstance(column.type, JSONB):
                column.type = JSON(none_as_null=True)
            if column.name in ("created_at", "updated_at"):
                column.server_default = DefaultClause(text("CURRENT_TIMESTAMP"))
        for constraint in tuple(table.constraints):
            if isinstance(constraint, CheckConstraint) and any(
                expression in str(constraint.sqltext) for expression in ("isfinite(", " ~ ", "jsonb_typeof(", "::jsonb")
            ):
                table.constraints.remove(constraint)
        table.create(bind)
        setattr(c.org_repo, name, table)

    async def execute(statement, parameters=None):
        return c.sync.execute(statement, parameters)

    c.session.execute = execute
    c.org_service = ConstructionOrganizationWorkTypeService(
        repository=c.org_repo, master_repository=c.master_repository, authorizer=c.progress,
    )
    c.sync.connection().connection.driver_connection.create_function(
        "btrim", 1, lambda value: None if value is None else value.strip(" "),
    )
    c.sync.execute(insert(master).values(id=WORK))
    c.sync.commit()
    return c


def payload(**overrides):
    version = revision(11, 1, 1)
    for field in ("id", "master_work_type_id", "version", "status", "published_at"):
        del version[field]
    fact = parameter(101, 11, "LENGTH", 1)
    del fact["id"], fact["work_type_version_id"]
    return {"code": "WALL_FINISH", "active": True, "version": version, "parameters": [fact], **overrides}


async def create(c, data, **options):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.org_service.create_draft(
        actor=c.actor, payload=data, trace_id="organization-work-type-test", **options,
    )


def rows(c):
    return [
        c.sync.execute(select(table)).mappings().all()
        for table in (c.org_repo.work_types, c.org_repo.versions, c.org_repo.parameters, c.audits)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("role,source", [("OWNER", None), ("ADMIN", WORK)])
async def test_initial_draft_carries_exact_tenant_and_parameter_contract(organization, role, source):
    c = organization
    c.grant.role = role
    result = await create(c, payload(source_master_work_type_id=source))
    (root,), (version,), (fact,), (audit,) = rows(c)
    assert root["id"] == result.work_type_id and root["source_master_work_type_id"] == source
    assert root["created_by"] == version["created_by"] == c.user
    assert root["tenant_id"] == version["tenant_id"] == fact["tenant_id"] == audit["tenant_id"] == c.tenant
    assert version["organization_work_type_id"] == root["id"]
    assert fact["organization_work_type_version_id"] == version["id"] == result.version_id
    assert version["status"] == "DRAFT" and version["published_at"] is None
    assert version["version"] == root["row_version"] == version["row_version"] == 1
    assert fact["parameter_code"] == "LENGTH" and fact["required_rule"] is True
    assert fact["unit_code"] is None
    assert audit["entity_id"] == root["id"] and audit["trace_id"] == "organization-work-type-test"
    assert audit["event_type"] == "construction_organization_work_type_draft_created"
    assert audit["payload"]["version_id"] == str(version["id"]) and c.session.commits == 1


@pytest.mark.asyncio
async def test_duplicate_code_is_scoped_to_current_tenant(organization):
    c = organization
    c.sync.execute(insert(c.org_repo.work_types).values(
        id=uuid4(), tenant_id=c.foreign, created_by=c.user, code="WALL_FINISH", active=True,
    ))
    c.sync.commit()
    await create(c, payload())
    with pytest.raises(OrganizationWorkTypeCodeConflict):
        await create(c, payload())
    roots, versions, facts, audits = rows(c)
    assert {root["tenant_id"] for root in roots} == {c.tenant, c.foreign}
    assert len(versions) == len(facts) == len(audits) == c.session.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["audit", "commit", "membership"])
async def test_draft_and_audit_roll_back_together(organization, fail_at):
    c = organization
    c.fail_audit = fail_at == "audit"
    c.session.fail_commit = fail_at == "commit"
    commit = AsyncMock(wraps=c.session.commit)
    c.session.commit = commit
    if fail_at == "membership":
        c.after_audit = lambda: setattr(c, "membership", False)
    error = ConstructionPermissionDeniedError if fail_at == "membership" else ConstructionOnboardingOperationError
    with pytest.raises(error):
        await create(c, payload())
    c.events.create_event.assert_awaited_once()
    assert commit.await_count == int(fail_at == "commit")
    assert not any(rows(c))
    assert c.session.rollbacks >= 1 and c.session.commits == 0


@pytest.mark.asyncio
async def test_outer_transaction_controls_draft_and_audit(organization):
    c = organization
    await create(c, payload(parameters=[]), manage_transaction=False)
    root, version, parameters, audits = rows(c)
    assert root and version and audits and not parameters
    await c.session.rollback()
    assert not any(rows(c)) and c.session.commits == 0


@pytest.mark.asyncio
async def test_invalid_parameters_and_tenant_override_stop_before_write(organization):
    c = organization
    valid = payload()
    for invalid in (
        payload(tenant_id=c.foreign),
        payload(parameters=valid["parameters"] * 2),
        payload(parameters=[dict(valid["parameters"][0], unit_code="EUR")]),
        payload(version=dict(valid["version"], status="PUBLISHED")),
    ):
        with pytest.raises(ConstructionOnboardingValidationError):
            await create(c, invalid)
    c.serialization.lock_member.assert_not_awaited()
    assert not any(rows(c))


@pytest.mark.asyncio
async def test_unavailable_master_reference_and_membership_create_no_rows(organization):
    c = organization
    c.master_repository.get_latest_version.return_value = None
    with pytest.raises(OrganizationWorkTypeSourceUnavailable):
        await create(c, payload(source_master_work_type_id=WORK))
    c.membership = False
    with pytest.raises(ConstructionPermissionDeniedError):
        await create(c, payload())
    assert not any(rows(c))
