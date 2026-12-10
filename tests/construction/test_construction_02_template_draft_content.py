"""Draft reads and header edits with local SQLite and mandatory audit."""
import asyncio
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from database.repositories.construction.construction_template_draft_content import (
    ConstructionTemplateDraftContentRepository as Repository,
)
from services.construction.construction_template_draft_content import (
    ConstructionTemplateDraftContentService as Service,
    build_construction_template_draft_content_service,
)
from services.construction.construction_template_drafts import (
    ConstructionTemplateDraftNotFound as NotFound,
)
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_onboarding import (
    ConstructionOnboardingOperationError as Operation,
    ConstructionOnboardingValidationError as Validation,
    ConstructionOnboardingStateConflictError as Conflict,
)
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
)
from services.construction.construction_organization_template_definitions import (
    validate_organization_template_definition,
)
from test_construction_02_starter_template_catalog import definition
from test_construction_02_template_drafts import (
    case, onboarding, catalog_case, copy_case, read_case, drafts,
    begin, create, create_copy, snapshot,
)


@pytest.mark.parametrize(("answers", "area_visible", "detail_visible"), [
    ({"DEMO_GATE": "YES", "AREA": 0, "FLAG": False}, True, True),
    ({"DEMO_GATE": "YES", "AREA": "1.2500", "FLAG": False}, True, True),
    ({"DEMO_GATE": "YES", "AREA": "2", "PICK": ["A"], "FLAG": False}, True, True),
    ({"DEMO_GATE": "YES", "AREA": "3", "PICK": ["A"], "FLAG": False}, True, False),
    ({"DEMO_GATE": "YES", "AREA": "0", "FLAG": 0}, True, False),
    ({"DEMO_GATE": "YES"}, True, False),
    ({"DEMO_GATE": "NO", "AREA": "0", "PICK": ["A"], "FLAG": False}, False, False),
    ({"DEMO_GATE": "NEEDS_CLARIFICATION", "AREA": "0", "FLAG": False}, False, False),
])
def test_conditional_visibility_controls_required_flags(answers, area_visible, detail_visible):
    raw = definition()
    raw["labels"]["en"].update(pick="Pick", flag="Flag", detail="Detail", option_a="Option A")
    checks = (
        ("PICK", "MULTI_CHOICE", {"question_code": "AREA", "operator": "IS_SET"}),
        ("FLAG", "BOOLEAN", {"any": [
            {"question_code": "AREA", "operator": "IN", "value": ["0.000", "1.25"]},
            {"question_code": "PICK", "operator": "CONTAINS", "value": "A"},
        ]}),
        ("DETAIL", "TEXT", {"all": [
            {"question_code": "FLAG", "operator": "EQ", "value": False},
            {"question_code": "AREA", "operator": "NE", "value": "3"},
        ]}),
    )
    for order, (code, kind, rule) in enumerate(checks, start=30):
        body = dict(code=code, question_type=kind, label_key=code.lower(),
                    required=True, active=True, sort_order=order, show_if=rule)
        if code == "PICK":
            body["options"] = [{"value": "A", "label_key": "option_a"}]
        raw["sections"][0]["questions"].append(body)

    template = validate_organization_template_definition(raw, source_language="en")
    states = {item.code: item for item in template.question_visibility(answers)}
    assert states["AREA"].visible is states["AREA"].required is area_visible
    assert states["DETAIL"].visible is states["DETAIL"].required is detail_visible
    assert states["DEMO_GATE"].visible is states["DEMO_GATE"].required is True

    raw["sections"][0]["active"] = False
    disabled = validate_organization_template_definition(raw, source_language="en")
    states = {item.code: item for item in disabled.question_visibility(answers)}
    assert all(not states[code].visible and not states[code].required
               for code in ("DEMO_GATE", "AREA", "PICK", "FLAG", "DETAIL"))


@pytest.fixture
async def editable(drafts):
    c = drafts
    c.base = await create_copy(c)
    c.draft = await create(c, c.base)
    repository = Repository(c.session)
    for name in ("templates", "versions", "sections", "questions"):
        setattr(repository, name, getattr(c.draft_repo, name))
    c.content_repo = repository
    c.content = Service(
        session=c.session, repository=repository, draft_service=c.drafts)
    yield c


async def read(c, **options):
    begin(c)
    return await c.content.read_draft(**(
        dict(actor=c.actor, template_id=c.base.template_id,
             version_id=c.draft.version_id) | options))


async def edit(c, state, fields, **options):
    begin(c)
    return await c.content.edit_header(**(
        dict(actor=c.actor, template_id=c.base.template_id,
             version_id=c.draft.version_id,
             expected_row_version=state.version_row_version,
             fields=fields, trace_id="draft-header-test") | options))


def renamed(state):
    labels = deepcopy(state.definition.payload()["labels"])
    labels[state.source_language]["title"] = "Organization template"
    return {"labels": labels}


async def create_own_template(c, **options):
    begin(c)
    return await c.content.create_template(**({
        "actor": c.actor, "code": "OWN_SURVEY", "source_language": "uk",
        "title": "Own survey template", "description": "Organization survey",
        "trace_id": "own-template-test",
    } | options))


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_create_own_template_uses_first_empty_draft(editable, monkeypatch, role):
    c = editable
    c.grant.role = role
    monkeypatch.setattr(c.content_repo, "_identity_insert", c.copy_repo._identity_insert)
    before, commits = snapshot(c), c.session.commits
    created = await create_own_template(c)
    assert created.tenant_id == c.tenant and created.created_by == c.user
    assert created.version == created.version_row_version == created.template_row_version == 1
    assert created.status == "DRAFT" and created.source_starter_version_id is None
    assert created.title == "Own survey template" and created.description == "Organization survey"
    assert created.sections == () and c.session.commits == commits + 1
    actual = await read(c, template_id=created.template_id, version_id=created.version_id)
    assert actual == created
    after = snapshot(c)
    assert len(after[0]) == len(before[0]) + 1 and len(after[1]) == len(before[1]) + 1
    assert after[2:7] == before[2:7] and len(after[-1]) == len(before[-1]) + 1
    audit = c.events.create_event.await_args.kwargs
    assert audit["entity_id"] == created.template_id
    assert audit["payload"]["operation"] == "create_template"
    assert audit["payload"]["template_version_id"] == str(created.version_id)

    with pytest.raises(Conflict):
        await create_own_template(c)
    assert snapshot(c) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "revoked", "forbidden", "title"])
async def test_create_own_template_rolls_back_on_failure(editable, monkeypatch, failure):
    c = editable
    monkeypatch.setattr(c.content_repo, "_identity_insert", c.copy_repo._identity_insert)
    before, commits = snapshot(c), c.session.commits
    options = {}
    if failure == "audit":
        c.fail_audit = True
        error = Operation
    elif failure == "revoked":
        c.after_audit = lambda: setattr(c, "membership", False)
        error = (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)
    elif failure == "forbidden":
        c.grant.role, c.grant.scope_type = "OBSERVER", "project"
        error = (ConstructionPermissionDeniedError, ConstructionScopeDeniedError)
    else:
        options["title"] = ""
        error = Validation
    with pytest.raises(error):
        await create_own_template(c, **options)
    assert snapshot(c) == before and c.session.commits == commits


@pytest.mark.asyncio
async def test_read_returns_draft_definition_and_local_references_without_writes(editable):
    c = editable
    before, commits = snapshot(c), c.session.commits
    events = c.events.create_event.await_count
    state = await read(c)
    assert state.status == "DRAFT" and state.version_row_version == 1
    assert state.version_id == c.draft.version_id
    assert state.source_starter_version_id == c.base.source_starter_version_id
    assert len(state.sections) == 2
    assert sum(len(section.questions) for section in state.sections) == 3
    assert state.definition.payload()["labels"]["en"]["title"] == "Starter"
    assert snapshot(c) == before and c.session.commits == commits
    assert c.events.create_event.await_count == events


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
async def test_header_edit_preserves_published_content_references_and_root(editable, role):
    c = editable
    c.grant.role = role
    state = await read(c)
    before, commits = snapshot(c), c.session.commits
    result = await edit(c, state, renamed(state))
    assert result.changed and result.draft.title == "Organization template"
    assert result.draft.version_row_version == 2
    assert result.draft.sections == state.sections
    assert result.draft.version == state.version
    assert result.draft.created_at == state.created_at
    assert result.draft.created_by == state.created_by
    assert c.session.commits == commits + 1
    after = snapshot(c)
    assert after[0] == before[0]
    assert after[2:7] == before[2:7]
    old_base = next(row for row in before[1] if row["id"] == c.base.template_version_id)
    new_base = next(row for row in after[1] if row["id"] == c.base.template_version_id)
    assert new_base == old_base
    event = c.events.create_event.await_args.kwargs
    assert event["event_type"] == "construction_measurement_template_draft_updated"
    assert event["entity_id"] == c.base.template_id
    assert event["trace_id"] == "draft-header-test"
    assert event["payload"]["operation"] == "edit_draft_header"
    assert event["payload"]["template_version_id"] == str(c.draft.version_id)
    assert [change["field"] for change in event["payload"]["changes"]] == ["labels"]
    assert (await read(c)) == result.draft


@pytest.mark.asyncio
async def test_explicit_source_language_uses_supplied_labels_without_translation(editable):
    c = editable
    state = await read(c)
    labels = state.definition.payload()["labels"]
    labels["uk"] = dict(labels["en"])
    labels["uk"]["title"] = "Шаблон організації"
    result = await edit(c, state, {"source_language": "uk", "labels": labels})
    assert result.draft.source_language == "uk"
    assert result.draft.title == "Шаблон організації"
    assert result.draft.sections == state.sections


@pytest.mark.asyncio
async def test_description_can_be_removed_with_coherent_source_labels(editable):
    c = editable
    state = await read(c)
    labels = state.definition.payload()["labels"]
    labels["en"].pop("description")
    result = await edit(c, state, {"description_key": None, "labels": labels})
    assert result.changed and result.draft.description is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["empty", "same_labels", "same_language"])
async def test_current_noop_has_no_version_increment_or_new_audit(editable, kind):
    c = editable
    state = await read(c)
    fields = {}
    if kind == "same_labels":
        fields = {"labels": state.definition.payload()["labels"]}
    elif kind == "same_language":
        fields = {"source_language": state.source_language}
    before = snapshot(c)
    events = c.events.create_event.await_count
    result = await edit(c, state, fields)
    assert not result.changed and result.draft == state
    assert snapshot(c) == before and c.events.create_event.await_count == events


@pytest.mark.asyncio
async def test_stale_noop_is_a_conflict(editable):
    c = editable
    old = await read(c)
    await edit(c, old, renamed(old))
    before = snapshot(c)
    with pytest.raises(ConstructionRowVersionConflictError):
        await edit(c, old, {})
    assert snapshot(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"status": "PUBLISHED"},
    {"tenant_id": "foreign"},
    {"content_hash": "0" * 64},
    {"row_version": 99},
    {"sections": []},
    {"labels": {"en": {"title": "Incomplete"}}},
    {"source_language": "uk"},
    {"title_key": "missing_title"},
])
async def test_invalid_fields_or_incomplete_labels_do_not_write(editable, fields):
    c = editable
    state = await read(c)
    before = snapshot(c)
    with pytest.raises(Validation):
        await edit(c, state, fields)
    assert snapshot(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["missing_template", "missing_version", "published"])
async def test_unavailable_draft_has_safe_not_found(editable, target):
    c = editable
    options = {}
    if target == "missing_template":
        options["template_id"] = uuid4()
    elif target == "missing_version":
        options["version_id"] = uuid4()
    else:
        options["version_id"] = c.base.template_version_id
    before = snapshot(c)
    with pytest.raises(NotFound, match="Organization draft is unavailable"):
        await read(c, **options)
    assert snapshot(c) == before


@pytest.mark.asyncio
async def test_edit_cannot_modify_published_version(editable):
    c = editable
    state = await read(c)
    before = snapshot(c)
    with pytest.raises(NotFound):
        await edit(c, state, renamed(state), version_id=c.base.template_version_id)
    assert snapshot(c) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["audit", "commit", "cancel"])
async def test_header_and_audit_roll_back_together(editable, failure):
    c = editable
    state = await read(c)
    before, commits = snapshot(c), c.session.commits
    if failure == "audit":
        c.fail_audit = True
    elif failure == "commit":
        c.session.fail_commit = True
    else:
        original = c.events.create_event.side_effect
        async def cancelled(**values):
            await original(**values)
            raise asyncio.CancelledError()
        c.events.create_event.side_effect = cancelled
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else Operation):
        await edit(c, state, renamed(state))
    assert snapshot(c) == before and c.session.commits == commits


@pytest.mark.asyncio
async def test_caller_owned_transaction_can_rollback_header_and_audit(editable):
    c = editable
    state = await read(c)
    before, commits = snapshot(c), c.session.commits
    result = await edit(c, state, renamed(state), manage_transaction=False)
    assert result.changed and c.session.commits == commits
    await c.session.rollback()
    assert snapshot(c) == before


@pytest.mark.asyncio
async def test_revocation_after_update_audit_rolls_back_header(editable):
    c = editable
    state = await read(c)
    c.after_audit = lambda: setattr(c, "membership", False)
    before = snapshot(c)
    with pytest.raises((ConstructionPermissionDeniedError, ConstructionScopeDeniedError)):
        await edit(c, state, renamed(state))
    assert snapshot(c) == before


@pytest.mark.asyncio
async def test_zero_conditional_update_is_conflict_without_audit(editable):
    c = editable
    state = await read(c)
    c.content_repo.update_header = AsyncMock(return_value=None)
    before = snapshot(c)
    events = c.events.create_event.await_count
    with pytest.raises(ConstructionRowVersionConflictError):
        await edit(c, state, renamed(state))
    assert snapshot(c) == before
    assert c.events.create_event.await_count == events


@pytest.mark.asyncio
async def test_repository_lock_modes_and_update_predicates():
    statements = []
    class Capture:
        async def execute(self, statement):
            statements.append(statement)
            return NS(mappings=lambda: NS(one_or_none=lambda: None))
    repo = Repository(Capture())
    tenant, template, version = uuid4(), uuid4(), uuid4()
    for write in (False, True):
        await repo.lock_template(tenant_id=tenant, template_id=template, write=write)
        await repo.lock_draft(
            tenant_id=tenant, template_id=template,
            version_id=version, write=write)
    from datetime import datetime, timezone
    await repo.update_header(
        tenant_id=tenant, template_id=template, version_id=version,
        expected_row_version=7, fields={"title_key": "newTitle"},
        as_of=datetime(2026, 11, 6, tzinfo=timezone.utc))
    queries = [q.compile(dialect=postgresql.dialect()) for q in statements]
    assert "FOR SHARE" in str(queries[0]) and "FOR SHARE" in str(queries[1])
    assert "FOR UPDATE" in str(queries[2]) and "FOR UPDATE" in str(queries[3])
    for query in queries:
        assert tenant in query.params.values()
        assert template in query.params.values()
    update_query = queries[-1]
    assert version in update_query.params.values()
    assert "DRAFT" in update_query.params.values()
    assert 7 in update_query.params.values()
    assert "row_version +" in str(update_query)


def test_factory_binds_one_session_without_opening_connections(editable):
    c = editable
    service = build_construction_template_draft_content_service(
        session=c.session, now_provider=lambda: c.now)
    assert service.session is c.session
    assert service.repository.session is c.session
    assert service.authorizer.session is c.session
    assert service.authorizer.verifier is None


@pytest.mark.parametrize("area,flag,expected", [
    ("0", False, False),
    ("5.0000000000000000000000000001", False, False),
    ("5", 0, False),
    (True, False, False),
    (Decimal("NaN"), False, False),
    (Decimal("0.0000000000000000000000000001"), False, True),
    ("5.0000", True, True),
])
def test_invalid_numeric_and_boolean_answers_do_not_trigger_template_conditions(area, flag, expected):
    raw = definition()
    section = raw["sections"][0]
    section["questions"][1]["input_schema"]["exclusiveMinimum"] = "0"
    section["questions"][1]["validation_schema"]["maximum"] = "5"
    section["questions"].extend((
        dict(code="FLAG", question_type="BOOLEAN", label_key="gate", active=True, required=False, sort_order=30),
        dict(code="FOLLOWUP", question_type="TEXT", label_key="area", active=True, required=True, sort_order=40,
             show_if={"all": [
                 {"question_code": "AREA", "operator": "IS_SET"},
                 {"question_code": "FLAG", "operator": "IS_SET"},
             ]}),
    ))
    template = validate_organization_template_definition(raw, source_language="en")
    visibility = {item.code: item for item in template.question_visibility({
        "DEMO_GATE": "YES", "AREA": area, "FLAG": flag,
    })}
    assert visibility["AREA"].required
    assert visibility["FOLLOWUP"].visible is visibility["FOLLOWUP"].required is expected

# CON_038_SURVEY_NUMERIC_AND_BOOLEAN_ANSWERS_V1


@pytest.mark.parametrize("kind,value,options,schema,expected", [
    ("TEXT", "A1234", (), {"maxLength": 4}, False),
    ("TEXT", "ABCD", (), {"pattern": "^[A-Z]+$", "maxLength": 4}, True),
    ("TEXT", "AB1", (), {"pattern": "^[A-Z]+$"}, False),
    ("TEXT", "AB", (), {"pattern": "("}, False),
    ("TEXT", "  ", (), {}, False),
    ("SINGLE_CHOICE", "WRONG", ("A", "B"), {}, False),
    ("SINGLE_CHOICE", "A", ("A", "B"), {}, True),
    ("MULTI_CHOICE", ["A", "WRONG"], ("A", "B"), {}, False),
    ("MULTI_CHOICE", ["A", "A"], ("A", "B"), {}, False),
    ("MULTI_CHOICE", [], ("A", "B"), {}, False),
    ("MULTI_CHOICE", ["A", "B"], ("A", "B"), {"minItems": 2, "maxItems": 2}, True),
    ("MULTI_CHOICE", ["A"], ("A", "B"), {"minItems": 2}, False),
    ("DATE", "2026-02-29", (), {}, False),
    ("DATE", "2028-02-29", (), {}, True),
    ("ELEMENT", "WALL", (), {}, False),
    ("ELEMENT", uuid4(), (), {}, True),
])
def test_template_conditions_use_only_valid_typed_answers(kind, value, options, schema, expected):
    raw = definition()
    raw["sections"][0]["questions"].extend((
        dict(code="TYPED_ANSWER", question_type=kind, label_key="area",
             active=True, required=False, sort_order=30, validation_schema=schema,
             options=[{"value": option, "label_key": "yes"} for option in options]),
        dict(code="FOLLOWUP", question_type="TEXT", label_key="area",
             active=True, required=True, sort_order=40,
             show_if={"question_code": "TYPED_ANSWER", "operator": "IS_SET"}),
    ))
    template = validate_organization_template_definition(raw, source_language="en")
    result = {item.code: item for item in template.question_visibility({
        "DEMO_GATE": "YES", "TYPED_ANSWER": value,
    })}
    assert result["FOLLOWUP"].visible is result["FOLLOWUP"].required is expected

# CON_038_TEXT_DATE_CHOICE_ELEMENT_ANSWERS_V1


@pytest.mark.parametrize("kind,value,schema,photo_policy,expected", [
    ("NUMBER", "5.2500000000000000001", {"type": "string", "format": "decimal"}, "NONE", True),
    ("NUMBER", "5", {"type": "integer"}, "NONE", True),
    ("NUMBER", "5.25", {"type": "integer"}, "NONE", False),
    ("TEXT", "2026-12-09T10:00:00", {"format": "date-time"}, "NONE", False),
    ("TEXT", "2026-12-09T10:00:00Z", {"format": "date-time"}, "NONE", True),
    ("TEXT", "2026-12-09 10:00:00Z", {"format": "date-time"}, "NONE", False),
    ("TEXT", "not an id", {"format": "uuid"}, "NONE", False),
    ("PHOTO", False, {}, "OPTIONAL", False),
    ("PHOTO", "unverified text", {}, "OPTIONAL", False),
    ("PHOTO", [], {}, "OPTIONAL", False),
    ("PHOTO", str(UUID(int=400)), {"type": "string", "format": "uuid"}, "OPTIONAL", True),
    ("PHOTO", {"width": 1, "extra": True}, {
        "type": "object", "properties": {"width": {"type": "integer", "minimum": 1}},
        "required": ["width"], "additionalProperties": False,
    }, "OPTIONAL", False),
    ("PHOTO", {}, {
        "type": "object", "properties": {"width": {"type": "integer"}},
        "required": ["width"],
    }, "OPTIONAL", False),
    ("PHOTO", {"width": False}, {
        "type": "object", "properties": {"width": {"type": "integer"}},
        "required": ["width"],
    }, "OPTIONAL", False),
    ("PHOTO", [{"width": 0}], {
        "type": "array", "items": {
            "type": "object", "properties": {"width": {"type": "integer", "minimum": 1}},
            "required": ["width"], "additionalProperties": False,
        },
    }, "OPTIONAL", False),
    ("PHOTO", [{"width": 2}], {
        "type": "array", "items": {
            "type": "object", "properties": {"width": {"type": "integer", "minimum": 1}},
            "required": ["width"], "additionalProperties": False,
        },
    }, "OPTIONAL", True),
])
def test_template_answer_schema_applies_type_format_and_nested_properties(kind, value, schema, photo_policy, expected):
    raw = definition()
    raw["sections"][0]["questions"].extend((
        dict(code="SCHEMA_ANSWER", question_type=kind, label_key="area",
             active=True, required=False, sort_order=30, validation_schema=schema, photo_policy=photo_policy),
        dict(code="SCHEMA_FOLLOWUP", question_type="TEXT", label_key="area",
             active=True, required=True, sort_order=40,
             show_if={"question_code": "SCHEMA_ANSWER", "operator": "IS_SET"}),
    ))
    template = validate_organization_template_definition(raw, source_language="en")
    result = {item.code: item for item in template.question_visibility({
        "DEMO_GATE": "YES", "SCHEMA_ANSWER": value,
    })}
    assert result["SCHEMA_FOLLOWUP"].visible is result["SCHEMA_FOLLOWUP"].required is expected

# CON_038_ANSWER_SCHEMA_SHAPE_AND_FORMAT_V1


@pytest.mark.parametrize(("gate_answer", "shows_fields"), [
    ("YES", True),
    ("NO", False),
    ("NEEDS_CLARIFICATION", False),
    (None, False),
    ("UNKNOWN", False),
    (True, False),
])
def test_phase_confirmation_controls_unconditional_fields_and_hides_stale_answers(
    gate_answer, shows_fields,
):
    raw = definition()
    demolition, painting = raw["sections"]
    demolition["questions"].append(dict(
        code="DEMOLITION_FACT", question_type="TEXT", label_key="area",
        required=True, active=True, sort_order=30,
    ))
    painting["questions"].extend((
        dict(
            code="PAINT_FACT", question_type="TEXT", label_key="area",
            required=True, active=True, sort_order=20,
        ),
        dict(
            code="PAINT_FOLLOWUP", question_type="TEXT", label_key="area",
            required=True, active=True, sort_order=30,
            show_if={"question_code": "DEMOLITION_FACT", "operator": "IS_SET"},
        ),
    ))

    template = validate_organization_template_definition(raw, source_language="en")
    answers = {"DEMOLITION_FACT": "Previously entered detail", "PAINT_GATE": "YES"}
    if gate_answer is not None:
        answers["DEMO_GATE"] = gate_answer
    states = {item.code: item for item in template.question_visibility(answers)}

    assert states["DEMO_GATE"].visible is states["DEMO_GATE"].required is True
    assert states["PAINT_GATE"].visible is states["PAINT_GATE"].required is True
    assert states["DEMOLITION_FACT"].visible is states["DEMOLITION_FACT"].required is shows_fields
    assert states["AREA"].visible is states["AREA"].required is shows_fields
    assert states["PAINT_FACT"].visible is states["PAINT_FACT"].required is True
    assert states["PAINT_FOLLOWUP"].visible is states["PAINT_FOLLOWUP"].required is shows_fields

# CON_038_REQUIRE_PHASE_CONFIRMATION_V1

# CON_038_PHOTO_ANSWER_SHAPE_V1
