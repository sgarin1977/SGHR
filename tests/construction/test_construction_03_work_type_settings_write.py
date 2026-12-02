"""Local transaction checks for tenant work-type preference updates."""
from uuid import uuid4

import pytest
from sqlalchemy import Column, DefaultClause, Table, Uuid, insert, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from database.models import ConstructionOrganizationWorkTypeSetting
from database.repositories.construction.construction_organization_work_type_settings import (
    ConstructionOrganizationWorkTypeSettingsRepository,
)
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_master_work_types import (
    ConstructionMasterWorkTypeNotFoundError,
    ConstructionMasterWorkTypeValidationError,
)
from services.construction.construction_onboarding import ConstructionOnboardingOperationError
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from test_construction_02_onboarding_progress import onboarding
from test_construction_02_tax_profiles import case
from test_construction_03_master_work_type_service import WORK, catalog


@pytest.fixture
def settings(catalog):
    c = catalog
    c.sync.rollback()
    bind = c.sync.get_bind()
    master = Table("master_work_types", c.table.metadata, Column("id", Uuid, primary_key=True))
    master.create(bind)
    table = ConstructionOrganizationWorkTypeSetting.__table__.to_metadata(c.table.metadata)
    for name in ("created_at", "updated_at"):
        table.c[name].server_default = DefaultClause(text("CURRENT_TIMESTAMP"))
    for constraint in tuple(table.constraints):
        if constraint.name == "ck_con_021_work_type_setting_times":
            table.constraints.remove(constraint)
    table.create(bind)

    class LocalSettings(ConstructionOrganizationWorkTypeSettingsRepository):
        def _insert(self):
            return sqlite_insert(self.table)

    c.settings_repo = LocalSettings(c.session)
    c.settings_repo.table = table
    c.catalog.settings_repository = c.settings_repo
    c.sync.execute(insert(master).values(id=WORK))
    c.sync.execute(insert(table).values(
        id=uuid4(), tenant_id=c.foreign, master_work_type_id=WORK,
        enabled=True, label_override="Other company", created_by=c.user,
    ))
    c.sync.commit()
    return c


async def save(c, version, **fields):
    if not c.sync.in_transaction():
        c.sync.begin()
    return await c.catalog.update_preference(
        actor=c.actor, work_type_id=WORK, expected_row_version=version, fields=fields,
        trace_id="work-type-settings",
    )


def records(c):
    settings_rows = c.sync.execute(
        select(c.settings_repo.table).where(c.settings_repo.table.c.tenant_id == c.tenant)
    ).mappings().all()
    audits = c.sync.execute(select(c.audits)).mappings().all()
    return settings_rows, audits


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_write_updates_only_tenant_preferences_and_audits(settings, role):
    c = settings
    c.grant.role = role
    result = await save(c, None, enabled=False, label_override="Company work", display_order=7)
    assert result.changed and result.preference.row_version == 1
    created, = records(c)[0]
    assert created["enabled"] is False and created["created_by"] == c.user

    result = await save(c, 1, label_override=None, preferred=True)
    assert result.changed and result.preference.row_version == 2
    saved, = records(c)[0]
    assert saved["id"] == created["id"] and saved["display_order"] == 7
    assert saved["enabled"] is False and saved["preferred"] is True and saved["label_override"] is None
    audits = records(c)[1]
    audit = next(item for item in audits if item["payload"]["row_version"] == 2)
    assert len(audits) == 2 and c.session.commits == 2
    assert audit["tenant_id"] == c.tenant and audit["entity_id"] == saved["id"]
    assert audit["event_type"] == "construction_work_type_settings_updated"
    assert audit["trace_id"] == "work-type-settings"
    assert audit["payload"]["changes"] == [
        {"field": "preferred", "old_value": None, "new_value": True},
        {"field": "label_override", "old_value": "Company work", "new_value": None},
    ]
    foreign = c.sync.execute(select(c.settings_repo.table).where(
        c.settings_repo.table.c.tenant_id == c.foreign,
    )).mappings().one()
    assert foreign["label_override"] == "Other company" and foreign["row_version"] == 1
    page = await c.catalog.list_latest(actor=c.actor)
    assert page.items[0].name == "Wall coating"
    assert page.preferences[WORK] == result.preference


@pytest.mark.asyncio
async def test_current_and_stale_noops_are_distinct(settings):
    c = settings
    assert not (await save(c, None, enabled=True)).changed
    assert not any(records(c))
    await save(c, None, preferred=True)
    assert not (await save(c, 1, preferred=True)).changed
    with pytest.raises(ConstructionRowVersionConflictError):
        await save(c, None, preferred=True)
    assert c.session.commits == 3 and len(records(c)[1]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "membership", "commit"])
async def test_change_and_audit_roll_back_together(settings, failure):
    c = settings
    c.fail_audit = failure == "audit"
    c.session.fail_commit = failure == "commit"
    if failure == "membership":
        def revoke():
            c.membership = False

        c.after_audit = revoke
    error = ConstructionPermissionDeniedError if failure == "membership" else ConstructionOnboardingOperationError
    with pytest.raises(error):
        await save(c, None, enabled=False)
    assert c.session.rollbacks >= 1 and c.session.commits == 0
    assert not any(records(c))


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"enabled": None}, {"label_override": " "}, {"display_order": 2**31}])
async def test_invalid_fields_do_not_touch_catalog(settings, fields):
    c = settings
    with pytest.raises(ConstructionMasterWorkTypeValidationError):
        await save(c, None, **fields)
    c.master_repository.get_latest_version.assert_not_awaited()
    c.events.create_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_unpublished_target_cannot_create_preferences(settings):
    c = settings
    c.master_repository.get_latest_version.return_value = None
    with pytest.raises(ConstructionMasterWorkTypeNotFoundError):
        await save(c, None, enabled=False)
    assert not any(records(c))


@pytest.mark.asyncio
async def test_denied_member_cannot_reach_catalog(settings):
    c = settings
    c.membership = False
    with pytest.raises(ConstructionPermissionDeniedError):
        await save(c, None, enabled=False)
    c.master_repository.get_latest_version.assert_not_awaited()
    assert not any(records(c))


@pytest.mark.asyncio
async def test_lost_create_race_has_no_audit(settings, monkeypatch):
    c = settings

    async def already_inserted(**values):
        return None

    monkeypatch.setattr(c.settings_repo, "create_setting", already_inserted)
    with pytest.raises(ConstructionRowVersionConflictError):
        await save(c, None, enabled=False)
    assert c.session.commits == 0 and not any(records(c))
