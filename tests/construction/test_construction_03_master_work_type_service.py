'''Local authorization and version contract checks for the CON-021 settings reader.'''
from decimal import Decimal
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
    WorkTypeParameterDefinition,
)
from services.construction.construction_onboarding import ConstructionOnboardingValidationError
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
async def test_master_measurement_snapshot_keeps_exact_source_and_parameter_contract(catalog):
    c = catalog
    fact = dict(
        parameter(100, 11, "AREA", 1), unit_code="M2", source="PROJECT",
        required_rule=False,
        show_if={"question_code": "HAS_AREA", "operator": "EQ", "value": "YES"},
        validation_schema={"minimum": 0, "maximum": 100},
    )
    c.master_repository.list_parameters.return_value = [fact]
    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    snapshot = result.measurement_snapshot()
    expected = {
        "work_type_source": "MASTER", "work_type_id": WORK, "work_type_version_id": VERSION,
        "work_type_name_snapshot": "Wall coating",
        "parameter_schema_snapshot": [{
            key: value for key, value in fact.items() if key not in {"id", "work_type_version_id"}
        }],
    }
    assert snapshot.as_item_values() == expected
    assert snapshot.parameter_schema_snapshot[0]["required_rule"] is False
    snapshot.as_item_values()["parameter_schema_snapshot"][0]["validation_schema"]["minimum"] = 10
    result.parameters[0].validation_schema["minimum"] = 20
    result.parameters[0].show_if["value"] = "NO"
    assert snapshot.parameter_schema_snapshot[0]["validation_schema"] == {"minimum": 0, "maximum": 100}
    assert snapshot.parameter_schema_snapshot[0]["show_if"]["value"] == "YES"

    next_id = UUID(int=12)
    c.master_repository.get_version.return_value = row(c, version_id=12, version=2, name="Wall coating v2")
    c.master_repository.list_parameters.return_value = [parameter(101, 12, "COATS", 1)]
    newer = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=next_id)
    assert newer.measurement_snapshot().work_type_version_id == next_id
    assert newer.measurement_snapshot().parameter_schema_snapshot[0]["parameter_code"] == "COATS"
    assert snapshot.work_type_name_snapshot == "Wall coating"
    assert snapshot.parameter_schema_snapshot[0]["parameter_code"] == "AREA"
    assert c.session.commits == 0
    c.events.create_event.assert_not_awaited()


def technology_fact(code, order, **changes):
    body = parameter(100, 11, code, order)
    del body["id"], body["work_type_version_id"]
    return WorkTypeParameterDefinition.model_validate(body | changes)


@pytest.mark.asyncio
async def test_work_type_question_parameters_keep_base_and_add_only_specific_facts(catalog):
    c = catalog
    base = dict(parameter(101, 11, "AREA", 1), unit_code="M2", source="PROJECT")
    thickness = dict(parameter(102, 11, "AVERAGE_LAYER_THICKNESS", 2), unit_code="MM")
    c.master_repository.list_parameters.return_value = [base, thickness]
    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    snapshot = result.measurement_snapshot()
    original = snapshot.as_item_values()

    existing = technology_fact("AREA", 0, label="Technology area", required_rule=False)
    drain = technology_fact("DRAIN", 3, validation_schema={"minimum": 0})
    slope = technology_fact(
        "SLOPE", 5, show_if={"question_code": "DRAIN", "operator": "IS_SET"},
    )
    combined = snapshot.question_parameters((drain, existing, slope, drain))

    assert [item.parameter_code for item in combined] == [
        "AREA", "AVERAGE_LAYER_THICKNESS", "DRAIN", "SLOPE",
    ]
    assert combined[0].label == base["label"]
    assert (combined[0].unit_code, combined[0].source, combined[0].required_rule) == ("M2", "PROJECT", True)
    assert combined[1].unit_code == "MM"
    assert combined[3].show_if == slope.show_if
    combined[2].validation_schema["minimum"] = 10
    assert drain.validation_schema == {"minimum": 0}
    assert snapshot.as_item_values() == original
    assert [item.parameter_code for item in snapshot.question_parameters()] == [
        "AREA", "AVERAGE_LAYER_THICKNESS",
    ]
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_work_type_question_parameters_reject_conflicting_technology_facts(catalog):
    c = catalog
    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    snapshot = result.measurement_snapshot()
    with pytest.raises(ConstructionOnboardingValidationError, match="Conflicting"):
        snapshot.question_parameters((
            technology_fact("DRAIN", 1), technology_fact("DRAIN", 1, source="PROJECT"),
        ))
    with pytest.raises(ConstructionOnboardingValidationError, match="Typed"):
        snapshot.question_parameters(({"parameter_code": "DRAIN"},))


@pytest.mark.asyncio
@pytest.mark.parametrize(("facts", "expected"), [
    ({}, [("AREA", True), ("HAS_DRAIN", True), ("NOTES", False)]),
    ({"AREA": Decimal("0"), "HAS_DRAIN": False, "DEPTH": 0}, [("NOTES", False)]),
    ({"AREA": Decimal("18.50"), "HAS_DRAIN": True}, [("DEPTH", True), ("NOTES", True)]),
    ({"AREA": 18, "HAS_DRAIN": True, "DEPTH": "0"}, [("NOTES", True), ("SLOPE", False)]),
    ({"AREA": 18, "HAS_DRAIN": True, "DEPTH": 5, "NOTES": "Known"}, [("SLOPE", True)]),
])
async def test_work_type_questions_are_visible_and_unanswered(catalog, facts, expected):
    c = catalog
    drain_selected = {"question_code": "HAS_DRAIN", "operator": "EQ", "value": True}
    c.master_repository.list_parameters.return_value = [
        dict(parameter(101, 11, "AREA", 1), source="PROJECT", unit_code="M2"),
        dict(parameter(102, 11, "HAS_DRAIN", 2), value_type="BOOLEAN"),
        dict(parameter(103, 11, "DEPTH", 3), show_if=drain_selected, unit_code="MM"),
        dict(parameter(104, 11, "NOTES", 4), value_type="TEXT", required_rule=drain_selected),
    ]
    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    snapshot = result.measurement_snapshot()
    slope = technology_fact(
        "SLOPE", 5, show_if={"question_code": "DEPTH", "operator": "IS_SET"},
        required_rule={"question_code": "DEPTH", "operator": "NE", "value": "0.00"},
    )
    questions = snapshot.missing_questions(facts, additional_parameters=(slope,))
    assert [(item.parameter.parameter_code, item.required) for item in questions] == expected
    assert c.session.commits == 0


@pytest.mark.asyncio
async def test_work_type_choice_condition_uses_normalized_fact_values(catalog):
    c = catalog
    c.master_repository.list_parameters.return_value = [
        dict(parameter(101, 11, "OPTIONS", 1), value_type="MULTI_CHOICE"),
        dict(parameter(102, 11, "DRAIN", 2), show_if={
            "question_code": "OPTIONS", "operator": "CONTAINS", "value": "DRAIN",
        }),
    ]
    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    snapshot = result.measurement_snapshot()
    assert snapshot.missing_questions({"OPTIONS": ["OTHER"]}) == ()
    (question,) = snapshot.missing_questions({"OPTIONS": ["DRAIN"]})
    assert question.parameter.parameter_code == "DRAIN" and question.required


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", [
    {"question_code": "AREA", "operator": "UNSUPPORTED", "value": 0},
    {"question_code": "FUTURE", "operator": "IS_SET"},
    {"question_code": "AREA", "operator": "EQ", "value": False},
    1,
])
async def test_work_type_questions_reject_invalid_conditions(catalog, rule):
    c = catalog
    c.master_repository.list_parameters.return_value = [
        parameter(101, 11, "AREA", 1),
        dict(parameter(102, 11, "EXTRA", 2), required_rule=rule),
        parameter(103, 11, "FUTURE", 3),
    ]
    result = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    with pytest.raises(ConstructionOnboardingValidationError, match="parameter EXTRA"):
        result.measurement_snapshot().missing_questions({"AREA": 0})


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


@pytest.mark.asyncio
@pytest.mark.parametrize("amount,expected", [
    ("-0.0001", ["THICKNESS"]),
    ("10", ["THICKNESS"]),
    (10.0, ["THICKNESS"]),
    (False, ["THICKNESS"]),
    ("invalid", ["THICKNESS"]),
    (Decimal("Infinity"), ["THICKNESS"]),
    (0, ["DETAIL"]),
    (Decimal("9.99999999999999999999999999999"), ["DETAIL"]),
])
async def test_numeric_fact_must_pass_bounds_before_it_counts_as_answer(catalog, amount, expected):
    c = catalog
    c.master_repository.list_parameters.return_value = [
        dict(parameter(101, 11, "THICKNESS", 1), validation_schema={"minimum": "0", "exclusiveMaximum": "10"}),
        dict(parameter(102, 11, "DETAIL", 2), show_if={"question_code": "THICKNESS", "operator": "IS_SET"}),
    ]
    contract = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    missing = contract.measurement_snapshot().missing_questions({"THICKNESS": amount})
    assert [item.parameter.parameter_code for item in missing if item.required] == expected

# CON_038_SURVEY_NUMERIC_AND_BOOLEAN_ANSWERS_V1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,value,schema,expected", [
    ("SINGLE_CHOICE", "C", {"enum": ["A", "B"]}, "ANSWER"),
    ("SINGLE_CHOICE", "A", {"enum": ["A", "B"]}, "DETAIL"),
    ("MULTI_CHOICE", ["A", "C"], {"items": {"enum": ["A", "B"]}}, "ANSWER"),
    ("MULTI_CHOICE", ("A", "B"), {"items": {"enum": ["A", "B"]}, "maxItems": 2}, "DETAIL"),
    ("TEXT", "too long", {"maxLength": 4}, "ANSWER"),
    ("ELEMENT", uuid4(), {}, "DETAIL"),
    ("DOCUMENT", False, {}, "ANSWER"),
    ("DOCUMENT", "project.pdf", {}, "ANSWER"),
    ("DOCUMENT", {}, {}, "ANSWER"),
    ("DOCUMENT", [], {}, "ANSWER"),
    ("DOCUMENT", [str(UUID(int=400)), False], {}, "ANSWER"),
    ("DOCUMENT", str(UUID(int=400)), {"type": "string", "format": "uuid"}, "DETAIL"),
    ("DOCUMENT", [UUID(int=400)], {"type": "array", "items": {"format": "uuid"}}, "DETAIL"),
    ("DOCUMENT", {"file_id": str(UUID(int=400))}, {
        "type": "object", "properties": {"file_id": {"type": "string", "format": "uuid"}},
        "required": ["file_id"],
    }, "DETAIL"),
    ("DOCUMENT", {"file_id": "invalid"}, {
        "type": "object", "properties": {"file_id": {"type": "string", "format": "uuid"}},
        "required": ["file_id"],
    }, "ANSWER"),
])
async def test_typed_work_fact_must_match_declared_constraints(catalog, kind, value, schema, expected):
    c = catalog
    c.master_repository.list_parameters.return_value = [
        dict(parameter(101, 11, "ANSWER", 1), value_type=kind, validation_schema=schema),
        dict(parameter(102, 11, "DETAIL", 2), show_if={"question_code": "ANSWER", "operator": "IS_SET"}),
    ]
    contract = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    result = contract.measurement_snapshot().missing_questions({"ANSWER": value})
    assert [item.parameter.parameter_code for item in result if item.required] == [expected]

# CON_038_TEXT_DATE_CHOICE_ELEMENT_ANSWERS_V1


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "accepted"), [
    (False, False),
    (1, False),
    ("photo", False),
    ({}, False),
    ([], False),
    ([{}], False),
    ([{"width": 20}, False], False),
    (str(UUID(int=400)), True),
    ({"width": 20}, True),
    ([{"width": 20}], True),
    ((UUID(int=400),), True),
])
async def test_stair_opening_photo_requires_a_nonempty_attachment_shape(catalog, answer, accepted):
    c = catalog
    c.master_repository.list_parameters.return_value = [
        dict(parameter(101, 11, "SLAB_PHOTOS", 1), value_type="PHOTO"),
        dict(parameter(102, 11, "PHOTO_FOLLOWUP", 2), value_type="TEXT",
             show_if={"question_code": "SLAB_PHOTOS", "operator": "IS_SET"}),
    ]
    contract = await c.catalog.get_version(actor=c.actor, work_type_id=WORK, version_id=VERSION)
    missing = contract.measurement_snapshot().missing_questions({"SLAB_PHOTOS": answer})
    assert [item.parameter.parameter_code for item in missing if item.required] == [
        "PHOTO_FOLLOWUP" if accepted else "SLAB_PHOTOS",
    ]

# CON_038_PHOTO_ANSWER_SHAPE_V1

# CON_039C_DOCUMENT_ANSWER_SHAPE_V1
