'''Local authorization and version contract checks for the CON-021 settings reader.'''
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from services.construction.construction_master_work_types import (
    ConstructionMasterWorkTypeNotFoundError,
    ConstructionMasterWorkTypeOperationError,
    ConstructionMasterWorkTypeService,
    ConstructionMasterWorkTypeValidationError,
    MasterWorkTypeCursor,
)
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
)
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_types import parameter, revision

WORK = UUID(int=1)
VERSION = UUID(int=11)


def row(c, root=1, version_id=11, **changes):
    row = revision(version_id, root, 1, published_at=c.now)
    row["work_type_id"] = row.pop("master_work_type_id")
    row["version_id"] = row.pop("id")
    del row["status"]
    return {**row, "code": f"WORK_{root}", "active": True, **changes}


@pytest.fixture
def catalog(onboarding):
    c = onboarding
    c.master_repository = NS(
        session=c.session, list_latest=AsyncMock(return_value=[row(c), row(c, 2, 21)]),
        get_version=AsyncMock(return_value=row(c, active=False)),
        get_latest_version=AsyncMock(return_value=row(c, 1, 12, version=2)),
        list_parameters=AsyncMock(return_value=[parameter(100, 11, "LENGTH", 1)]),
    )
    c.master_settings = NS(session=c.session, list_settings=AsyncMock(return_value=()))
    c.catalog = ConstructionMasterWorkTypeService(
        session=c.session, repository=c.master_repository,
        settings_repository=c.master_settings, authorizer=c.progress,
    )
    return c


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_settings_roles_read_current_page_and_exact_historical_contract(catalog, role):
    c = catalog
    c.grant.role = role
    page = await c.catalog.list_latest(actor=c.actor, limit=1)
    assert [item.work_type_id for item in page.items] == [WORK]
    assert page.next_cursor == MasterWorkTypeCursor(c.tenant, c.user, WORK)
    c.master_repository.list_latest.assert_awaited_once_with(
        limit=2, as_of=c.now, after_work_type_id=None,
    )

    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    assert result.version.version_id == VERSION and result.version.active is False
    assert [item.parameter_code for item in result.parameters] == ["LENGTH"]
    c.master_repository.list_parameters.assert_awaited_once_with(
        work_type_id=WORK, version_id=VERSION, as_of=c.now,
    )
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case_name", ["membership", "grant", "scope"])
async def test_unavailable_tenant_authority_never_reaches_catalog(catalog, case_name):
    c = catalog
    if case_name == "membership":
        c.membership = False
    elif case_name == "grant":
        c.grant.status = "revoked"
    else:
        c.grant.role, c.grant.scope_type = "OBSERVER", "project"
    with pytest.raises((ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    c.master_repository.get_version.assert_not_awaited()
    c.master_repository.list_parameters.assert_not_awaited()


@pytest.mark.asyncio
async def test_cursor_is_not_authority_for_another_tenant(catalog):
    c = catalog
    with pytest.raises(ConstructionMasterWorkTypeValidationError):
        await c.catalog.list_latest(actor=c.actor, after=MasterWorkTypeCursor(c.foreign, c.user, WORK))
    c.master_repository.list_latest.assert_not_awaited()


@pytest.mark.asyncio
async def test_fresh_membership_is_required_after_reading_parameters(catalog):
    c = catalog

    async def revoked(**kwargs):
        c.membership = False
        return [parameter(100, 11, "LENGTH", 1)]

    c.master_repository.list_parameters.side_effect = revoked
    with pytest.raises(ConstructionPermissionDeniedError):
        await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    assert c.session.rollbacks >= 1 and c.session.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["version", "parameter", "unit", "duplicate"])
async def test_invalid_contract_never_reaches_a_caller(catalog, failure):
    c = catalog
    if failure == "version":
        c.master_repository.get_version.return_value = row(c, version_id=13)
    elif failure == "parameter":
        c.master_repository.list_parameters.return_value = [parameter(100, 13, "LENGTH", 1)]
    elif failure == "unit":
        c.master_repository.list_parameters.return_value = [
            {**parameter(100, 11, "LENGTH", 1), "unit_code": "EUR"},
        ]
    else:
        c.master_repository.list_parameters.return_value = [
            parameter(100, 11, "LENGTH", 1), parameter(101, 11, "LENGTH", 2),
        ]
    with pytest.raises(ConstructionMasterWorkTypeOperationError):
        await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    if failure == "version":
        c.master_repository.list_parameters.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_published_version_does_not_read_parameters(catalog):
    catalog.master_repository.get_version.return_value = None
    with pytest.raises(ConstructionMasterWorkTypeNotFoundError):
        await catalog.catalog.get_version(actor=catalog.actor, work_type_id=WORK, version_id=uuid4())
    catalog.master_repository.list_parameters.assert_not_awaited()



@pytest.mark.asyncio
@pytest.mark.parametrize("policy,selected_version", [("CURRENT_PUBLISHED", 12), ("PINNED", 11)])
async def test_binding_reads_parameters_from_resolved_version(catalog, policy, selected_version):
    c = catalog
    identifier = UUID(int=selected_version)
    c.master_repository.get_version.return_value = row(c)
    c.master_repository.list_parameters.return_value = [parameter(100, selected_version, "LENGTH", 1)]
    contract = await c.catalog.resolve_binding(
        actor=c.actor, work_type_source="MASTER", work_type_id=WORK,
        work_type_version_policy=policy, pinned_work_type_version_id=VERSION if policy == "PINNED" else None,
    )
    assert contract.version.version_id == identifier
    assert contract.parameters[0].work_type_version_id == identifier
    c.master_repository.list_parameters.assert_awaited_once_with(
        work_type_id=WORK, version_id=identifier, as_of=c.now,
    )
    if policy == "PINNED":
        c.master_repository.get_latest_version.assert_not_awaited()
        c.master_repository.get_version.assert_awaited_once_with(work_type_id=WORK, version_id=VERSION, as_of=c.now)
    else:
        c.master_repository.get_version.assert_not_awaited()
        c.master_repository.get_latest_version.assert_awaited_once_with(work_type_id=WORK, as_of=c.now)


@pytest.mark.asyncio
@pytest.mark.parametrize("source,policy,pin", [
    ("ORGANIZATION", "CURRENT_PUBLISHED", None),
    ("MASTER", "CURRENT_PUBLISHED", VERSION),
    ("MASTER", "PINNED", None),
    ("MASTER", "PINNED", str(VERSION)),
    ("MASTER", "LATEST", None),
])
async def test_incoherent_master_binding_is_rejected_before_catalog_read(catalog, source, policy, pin):
    c = catalog
    with pytest.raises(ConstructionMasterWorkTypeValidationError):
        await c.catalog.resolve_binding(
            actor=c.actor, work_type_source=source, work_type_id=WORK,
            work_type_version_policy=policy, pinned_work_type_version_id=pin,
        )
    c.master_repository.get_version.assert_not_awaited()
    c.master_repository.get_latest_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_unavailable_pin_does_not_fall_back_to_current(catalog, missing):
    c = catalog
    # Fixture returns an inactive historical type if present.
    if missing:
        c.master_repository.get_version.return_value = None
    with pytest.raises(ConstructionMasterWorkTypeNotFoundError):
        await c.catalog.resolve_binding(
            actor=c.actor, work_type_source="MASTER", work_type_id=WORK,
            work_type_version_policy="PINNED", pinned_work_type_version_id=VERSION,
        )
    c.master_repository.get_latest_version.assert_not_awaited()
    c.master_repository.list_parameters.assert_not_awaited()



def organization_preference(c, **values):
    return {
        "tenant_id": c.tenant, "master_work_type_id": WORK,
        "enabled": False, "display_order": 3, "preferred": True,
        "label_override": "Company work", "row_version": 2,
        **values,
    }


@pytest.mark.asyncio
async def test_administration_keeps_disabled_types_and_loads_only_visible_page_settings(catalog):
    c = catalog
    c.master_settings.list_settings.return_value = [organization_preference(c)]
    result = await c.catalog.list_latest(actor=c.actor, limit=1)
    assert [item.work_type_id for item in result.items] == [WORK]
    assert result.items[0].name == "Wall coating"
    saved = result.preferences[WORK]
    assert saved.enabled is False and saved.label_override == "Company work"
    assert saved.display_order == 3 and saved.preferred is True and saved.row_version == 2
    c.master_settings.list_settings.assert_awaited_once_with(tenant_id=c.tenant, work_type_ids=(WORK,))
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_organization_preference_blocks_new_binding_but_preserves_history(catalog):
    c = catalog
    c.master_settings.list_settings.return_value = [organization_preference(c)]
    with pytest.raises(ConstructionMasterWorkTypeNotFoundError):
        await c.catalog.resolve_binding(
            actor=c.actor, work_type_source="MASTER", work_type_id=WORK,
            work_type_version_policy="CURRENT_PUBLISHED",
        )
    c.master_repository.list_parameters.assert_not_awaited()

    c.sync.begin()
    saved = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    assert saved.version.version_id == VERSION
    assert c.master_settings.list_settings.await_count == 1


@pytest.mark.asyncio
async def test_foreign_organization_preference_is_not_returned(catalog):
    c = catalog
    c.master_settings.list_settings.return_value = [organization_preference(c, tenant_id=c.foreign)]
    with pytest.raises(ConstructionMasterWorkTypeOperationError):
        await c.catalog.list_latest(actor=c.actor)
