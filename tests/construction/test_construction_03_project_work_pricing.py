"""CON-030B pricing from persisted selection and explicit project adjustments."""
from datetime import date
from decimal import Decimal, Inexact, Rounded, localcontext
from uuid import uuid4

import pytest
from sqlalchemy import Index, insert, select

from database.models import ConstructionPricingProfile, ConstructionProjectPricingAdjustment
from database.repositories.construction.construction_project_work_pricing import ConstructionProjectWorkPricingRepository
from services.construction.construction_permissions import ConstructionPermissionDeniedError
from services.construction.construction_price_books import PriceBookNotFoundError
from services.construction.construction_project_work_pricing import ConstructionProjectWorkPricingService
from test_construction_02_tax_profiles import LocalUTC, case
from test_construction_03_price_books import begin, books, create as create_book
from test_construction_03_project_price_book import select_book, selection_case
from test_construction_03_work_prices import LocalExactAmount, create as create_price, work_prices

AS_OF = date(2027, 6, 1)


@pytest.fixture
def sources(selection_case, work_prices):
    c = selection_case
    assert c is work_prices
    metadata = c.books.metadata
    bind = c.sync.get_bind()
    Index("uq_local_projects_tenant_id_id", c.projects.c.tenant_id, c.projects.c.id, unique=True).create(bind)
    c.profiles = ConstructionPricingProfile.__table__.to_metadata(metadata)
    c.adjustments = ConstructionProjectPricingAdjustment.__table__.to_metadata(metadata)
    for table, numbers in (
        (c.profiles, ("work_coefficient", "material_markup_percent")),
        (c.adjustments, ("coefficient",)),
    ):
        for name in numbers:
            table.c[name].type = LocalExactAmount()
        for name in ("created_at", "updated_at"):
            table.c[name].type = LocalUTC()
        for constraint in tuple(table.constraints):
            if constraint.name in {
                "ck_construction_pricing_profiles_work_coefficient",
                "ck_construction_pricing_profiles_material_markup_percent",
                "ck_construction_project_pricing_adjustments_coefficient",
            }:
                table.constraints.remove(constraint)
        table.create(bind)
    c.profile_id, c.other_profile, c.other_project = uuid4(), uuid4(), uuid4()
    c.sync.execute(insert(c.profiles), [
        dict(id=identifier, tenant_id=tenant_id, code="STANDARD",
             work_coefficient=Decimal("1.20"), material_markup_percent=Decimal("15"),
             row_version=3, created_by=c.user, created_at=c.now, updated_at=c.now)
        for identifier, tenant_id in ((c.profile_id, c.tenant), (c.other_profile, c.foreign))
    ])
    c.sync.execute(insert(c.projects), dict(
        id=c.other_project, tenant_id=c.tenant, status="active", currency="EUR", row_version=1, updated_at=c.now,
    ))
    c.sync.execute(c.projects.update().where(c.projects.c.id == c.project_id).values(country_code="PT", region="Lisboa"))
    c.sync.commit()
    repository = ConstructionProjectWorkPricingRepository(c.session)
    repository.projects, repository.books, repository.prices = c.projects, c.books, c.prices
    repository.profiles, repository.adjustments = c.profiles, c.adjustments
    c.calculator = ConstructionProjectWorkPricingService(
        session=c.session, repository=repository, access_repository=c.access, event_repository=c.events,
        serialization=c.serialization, now_provider=lambda: c.now,
    )
    return c


async def calculate(c, **options):
    begin(c)
    values = dict(
        actor=c.actor, project_id=c.project_id, work_item_id=c.item, profile_id=c.profile_id,
        quantity=Decimal("2.5"), as_of=AS_OF,
    )
    return await c.calculator.calculate_fixed_line(**(values | options))


@pytest.mark.asyncio
@pytest.mark.parametrize("pricing_model", ("FIXED_SELL_PRICE", "COST_PLUS"))
async def test_selected_regional_book_and_enabled_adjustment_apply_once(sources, pricing_model):
    c = sources
    selected = await create_book(c, region_name="Lisboa")
    other = await create_book(c, name="Different book")
    if pricing_model == "COST_PLUS":
        begin(c)
        price = (await c.price_service.create_price(
            actor=c.actor, book_id=selected.id, work_item_id=c.item,
            internal_cost_unit=Decimal("80.09876"), markup_percent=Decimal("25"),
        )).price
    else:
        price = (await create_price(c, selected, Decimal("100.12345"))).price
    assert price.base_sell_price == Decimal("100.12345")
    await create_price(c, other, Decimal("999"))
    await select_book(c, selected.id)
    applied, disabled, unrelated = uuid4(), uuid4(), uuid4()
    c.sync.execute(insert(c.adjustments), [
        dict(id=identifier, tenant_id=c.tenant, project_id=project, name=name, coefficient=Decimal(coefficient),
             enabled=enabled, row_version=4, created_by=c.user, created_at=c.now, updated_at=c.now)
        for identifier, project, name, coefficient, enabled in (
            (applied, c.project_id, "Urgency", "1.10", True),
            (disabled, c.project_id, "Disabled correction", "10", False),
            (unrelated, c.other_project, "Other project", "99", True),
        )
    ])
    c.sync.commit()
    c.grant.role = "ESTIMATOR"
    c.grant.scope_type, c.grant.scope_id = "project", c.project_id
    commits = c.session.commits
    audit_count = len(c.sync.execute(select(c.audits)).all())
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = context.traps[Rounded] = True
        result = await calculate(c)
    assert result.price_book.id == selected.id and result.work_price.id == price.id
    assert {"internal_cost_unit", "markup_percent"}.isdisjoint(result.work_price.model_dump())
    assert result.pricing.work_multiplier == Decimal("1.32")
    assert result.pricing.effective_unit_price == Decimal("132.162954")
    assert result.line_subtotal == Decimal("330.407385")
    assert result.pricing.applied_adjustment_ids == (applied,)
    assert {item.id for item in result.pricing.adjustments} == {applied, disabled}
    snapshot = result.as_snapshot()
    assert snapshot["price_book_id"] == str(selected.id)
    assert snapshot["pricing"]["pricing_profile"]["row_version"] == 3
    assert all(item["row_version"] == 4 for item in snapshot["pricing"]["adjustments"])
    assert c.session.commits == commits and len(c.sync.execute(select(c.audits)).all()) == audit_count


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["unselected", "missing_price", "inactive", "expired", "currency", "foreign_profile"])
async def test_missing_or_ineligible_sources_never_look_up_another_price(sources, scenario):
    c = sources
    selected = await create_book(c, region_name="Lisboa")
    other = await create_book(c, name="Other")
    await create_price(c, other, Decimal("1"))
    if scenario != "missing_price":
        await create_price(c, selected, Decimal("10"))
    if scenario != "unselected":
        await select_book(c, selected.id)
    if scenario == "inactive":
        c.sync.execute(c.books.update().where(c.books.c.id == selected.id).values(active=False))
    if scenario == "currency":
        c.sync.execute(c.projects.update().where(c.projects.c.id == c.project_id).values(currency="USD"))
    c.sync.commit()

    with pytest.raises(PriceBookNotFoundError):
        await calculate(
            c, as_of=date(2030, 1, 1) if scenario == "expired" else AS_OF,
            profile_id=c.other_profile if scenario == "foreign_profile" else c.profile_id,
        )


@pytest.mark.asyncio
async def test_authority_is_rechecked_before_returning_amounts(sources, monkeypatch):
    c = sources
    selected = await create_book(c)
    await create_price(c, selected, Decimal("10"))
    await select_book(c, selected.id)
    read = c.calculator.repository.get_fixed_sources

    async def revoked(**kwargs):
        result = await read(**kwargs)
        c.membership = False
        return result

    monkeypatch.setattr(c.calculator.repository, "get_fixed_sources", revoked)
    with pytest.raises(ConstructionPermissionDeniedError):
        await calculate(c)
