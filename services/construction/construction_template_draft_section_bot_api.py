"""Prepare and verify a keyed addition of a base-phase section."""
from copy import deepcopy
from uuid import UUID, uuid4

from api.routes.construction_template_versions import (
    TemplateDraftAppendData, TemplateDraftQuestionCreateRequest,
    TemplateDraftSectionCreateRequest, TemplateDraftSectionPatchRequest,
)
from services.construction.construction_language_bot_api import problem
from services.construction.construction_organization_template_definitions import (
    validate_organization_template_definition,
)
from services.construction.construction_starter_template_definitions import FORMULAS, GATE_VALUES, PHASES
from services.construction.construction_template_draft_bot_api import PATH, TemplateDraftBotApi
from services.construction.construction_template_draft_header_bot_api import text_value
from services.construction.construction_template_draft_label_bot_api import locate
from services.construction.construction_units import require_construction_unit
from ui.construction_template_draft_section import gate_labels


SIMPLE_QUESTION_TYPES = ("TEXT", "NUMBER", "BOOLEAN", "DATE")
CHOICE_QUESTION_TYPES = ("SINGLE_CHOICE", "MULTI_CHOICE")
AUTHORABLE_QUESTION_TYPES = SIMPLE_QUESTION_TYPES + CHOICE_QUESTION_TYPES + ("PHOTO", "ELEMENT", "CALCULATED")
PHOTO_POLICIES = ("OPTIONAL", "REQUIRED")
CALCULATED_FORMULA_TYPES = tuple(sorted(FORMULAS))
MAX_CHOICE_OPTIONS = 128


def append_request(item, candidate, *, field, body, section_id=None):
    is_section = field == "section"
    model = TemplateDraftSectionCreateRequest if is_section else TemplateDraftQuestionCreateRequest
    checked = validate_organization_template_definition(candidate, source_language=item["source_language"])
    payload = model.model_validate({
        "expected_row_version": item["version_row_version"], field: body,
        "labels": candidate["labels"],
    }).model_dump(mode="json", exclude_unset=True)
    expected = {
        name: item[name] for name in (
            "template_id", "version_id", "version", "template_row_version", "source_language",
            "title", "description", "code", "active", "source_starter_version_id", "created_by",
        )
    }
    return {
        "operation": "append_" + field, "body": payload,
        "template_id": item["template_id"], "version_id": item["version_id"],
        **({} if is_section else {"section_id": str(section_id)}),
        "expected": {
            **expected, "section_count": item["section_count"] + int(is_section),
            "question_count": item["question_count"] + (len(body["questions"]) if is_section else 1),
            "definition_hash": checked.content_hash,
        },
    }


def prepare_question_request(
    item, *, section_id, question_type, required, title, options=(),
    photo_policy=None, formula_type=None, unit_code=None,
):
    if question_type not in AUTHORABLE_QUESTION_TYPES or type(required) is not bool:
        raise ValueError("Invalid question type or required flag.")
    if (
        (question_type == "PHOTO") != (photo_policy is not None)
        or photo_policy not in (None, *PHOTO_POLICIES)
    ):
        raise ValueError("Photo questions require an explicit photo policy.")
    if (
        (question_type == "CALCULATED") != (formula_type is not None)
        or formula_type not in (None, *CALCULATED_FORMULA_TYPES)
    ):
        raise ValueError("Calculated questions require a supported formula.")
    choice = question_type in CHOICE_QUESTION_TYPES
    if (
        not isinstance(options, (list, tuple)) or len(options) > MAX_CHOICE_OPTIONS
        or bool(options) != choice
    ):
        raise ValueError("Choice questions require explicit options.")
    options = [text_value("title", label) for label in options]
    title = text_value("title", title)
    candidate = deepcopy(item["definition"])
    target = locate({**item, "definition": candidate}, "SECTION", section_id)
    last = target["questions"][-1]["sort_order"]
    if last >= 2**31 - 1:
        raise problem(422, "TEMPLATE_ORDER_INVALID")

    suffix = uuid4().hex
    label_key = "question_" + suffix
    question = {
        "code": "QUESTION_" + suffix.upper(), "label_key": label_key,
        "question_type": question_type, "required": required, "active": True,
        "sort_order": min(last + 10, 2**31 - 1), "work_phase_code": target["work_phase_code"],
    }
    if unit_code is not None:
        if question_type not in ("NUMBER", "CALCULATED"):
            raise ValueError("Units belong to numeric questions.")
        question["unit_code"] = require_construction_unit(unit_code).code.value
    if photo_policy is not None:
        question["photo_policy"] = photo_policy
    if formula_type is not None:
        question["formula_type"] = formula_type
    labels = candidate["labels"][item["source_language"]]
    labels[label_key] = title
    if choice:
        question["options"] = []
        for index, label in enumerate(options, 1):
            key = f"{label_key}_option_{index}"
            labels[key] = label
            question["options"].append({"value": f"OPTION_{index}", "label_key": key})
    target["questions"].append(question)
    request = append_request(item, candidate, field="question", body=question, section_id=section_id)
    return request, labels[target["label_key"]]


def section_order(sections, phase, *, after_base=False):
    rank = 2 * PHASES.index(phase) + int(after_base)
    ranks = [
        2 * PHASES.index(section["after_base_phase_code"]) + 1
        if section.get("after_base_phase_code") is not None
        else 2 * PHASES.index(section["work_phase_code"])
        for section in sections
    ]
    index = next((index for index, value in enumerate(ranks) if value > rank), len(sections))
    lower = sections[index - 1]["sort_order"] if index else -1
    upper = sections[index]["sort_order"] if index < len(sections) else 2**31
    if upper - lower <= 1:
        raise problem(422, "TEMPLATE_ORDER_INVALID")
    return min(lower + 10, lower + (upper - lower) // 2)


def prepare_request(item, *, phase, title, custom=False):
    title = text_value("title", title)
    candidate = deepcopy(item["definition"])
    source = item["source_language"]
    section_order_value = section_order(candidate["sections"], phase, after_base=custom)
    variants = gate_labels(source)
    if variants is None:
        if custom:
            raise problem(422, "TEMPLATE_GATE_LANGUAGE_UNAVAILABLE")
        # Existing templates can supply the original texts for an unlisted locale.
        same_phase = next(
            (row for row in candidate["sections"] if row["work_phase_code"] == phase), None,
        )
        if same_phase is None:
            raise problem(422, "TEMPLATE_GATE_LANGUAGE_UNAVAILABLE")
        first = same_phase["questions"][0]
        labels = candidate["labels"][source]
        variants = (labels[first["label_key"]], *(labels[row["label_key"]] for row in first["options"]))
    gate_title, *option_titles = variants
    suffix = uuid4().hex
    section_key, gate_key = "section_" + suffix, "phase_gate_" + suffix
    code = "SECTION_" + suffix.upper()
    work_phase = code if custom else phase
    options = [
        {"value": value, "label_key": gate_key + "_" + value.lower()}
        for value in GATE_VALUES
    ]
    section = {
        "code": code,
        "label_key": section_key,
        "work_phase_code": work_phase,
        **({"after_base_phase_code": phase} if custom else {}),
        "sort_order": section_order_value,
        "active": True,
        "questions": [{
            "code": "GATE_" + suffix.upper(), "label_key": gate_key,
            "question_type": "SINGLE_CHOICE", "required": True, "active": True,
            "sort_order": 0, "work_phase_code": work_phase, "options": options,
        }],
    }
    candidate["labels"][source].update({
        section_key: title,
        gate_key: gate_title,
        **{option["label_key"]: label for option, label in zip(options, option_titles)},
    })
    candidate["sections"].append(section)
    candidate["sections"].sort(key=lambda row: row["sort_order"])
    return append_request(item, candidate, field="section", body=section), variants


def section_move_request(item, *, section_id, phase):
    candidate = deepcopy(item["definition"])
    section = locate({**item, "definition": candidate}, "SECTION", section_id)
    original = section.get("after_base_phase_code")
    if original not in PHASES or phase not in PHASES:
        raise problem(422, "TEMPLATE_ORDER_INVALID")
    if phase != original:
        others = [row for row in candidate["sections"] if row is not section]
        section["sort_order"] = section_order(others, phase, after_base=True)
        section["after_base_phase_code"] = phase
        candidate["sections"].sort(key=lambda row: row["sort_order"])
    try:
        checked = validate_organization_template_definition(candidate, source_language=item["source_language"])
    except ValueError:
        raise problem(422, "TEMPLATE_ORDER_INVALID") from None

    body = TemplateDraftSectionPatchRequest.model_validate({
        "expected_row_version": item["version_row_version"],
        "fields": {"after_base_phase_code": phase, "sort_order": section["sort_order"]},
    })
    body.normalized_values("SECTION")
    request = {
        "template_id": item["template_id"], "version_id": item["version_id"],
        "kind": "SECTION", "item_id": str(section_id),
        "body": body.model_dump(mode="json", exclude_unset=True),
        "version": item["version"], "source_language": item["source_language"],
        "expected_title": item["title"], "expected_description": item["description"],
        "definition_hash": checked.content_hash,
        "section_count": item["section_count"], "question_count": item["question_count"],
    }
    label = candidate["labels"][item["source_language"]][section["label_key"]]
    return {"request": request, "label": label, "original": original}


class TemplateDraftSectionBotApi(TemplateDraftBotApi):
    async def prepare_section(
        self, *, template_id, version_id, expected_row_version, expected_definition_hash,
        phase, title, custom=False, **binding,
    ):
        result = await self.read_draft(
            template_id=template_id, version_id=version_id, include_content=True, **binding,
        )
        item = result["item"]
        if (
            item["version_row_version"] != expected_row_version
            or item["definition_hash"] != expected_definition_hash
        ):
            raise problem(409, "ROW_VERSION_CONFLICT")
        request, gate = prepare_request(item, phase=phase, title=title, custom=custom)
        return {**result, "request": request, "gate": gate}

    async def prepare_section_move(
        self, *, template_id, version_id, expected_row_version, expected_definition_hash,
        section_id, phase, **binding,
    ):
        result = await self.read_draft(
            template_id=template_id, version_id=version_id, include_content=True, **binding,
        )
        item = result["item"]
        if (
            item["version_row_version"] != expected_row_version
            or item["definition_hash"] != expected_definition_hash
        ):
            raise problem(409, "ROW_VERSION_CONFLICT")
        return {**result, **section_move_request(item, section_id=section_id, phase=phase)}

    async def prepare_question(
        self, *, template_id, version_id, expected_row_version, expected_definition_hash,
        section_id, question_type, required, title, options=(),
        photo_policy=None, formula_type=None, unit_code=None, **binding,
    ):
        result = await self.read_draft(
            template_id=template_id, version_id=version_id, include_content=True, **binding,
        )
        item = result["item"]
        if (
            item["version_row_version"] != expected_row_version
            or item["definition_hash"] != expected_definition_hash
        ):
            raise problem(409, "ROW_VERSION_CONFLICT")
        request, section_label = prepare_question_request(
            item, section_id=section_id, question_type=question_type, required=required,
            title=title, options=options, photo_policy=photo_policy, formula_type=formula_type,
            unit_code=unit_code,
        )
        return {**result, "request": request, "section_label": section_label}

    async def append_section(self, *, request, **binding):
        return await self._append(request=request, kind="SECTION", **binding)

    async def append_question(self, *, request, **binding):
        return await self._append(request=request, kind="QUESTION", **binding)

    async def _append(self, *, request, kind, **binding):
        is_section = kind == "SECTION"
        expected = request["expected"]
        template_id, version_id = UUID(request["template_id"]), UUID(request["version_id"])
        path = f"{PATH}/{template_id}/drafts/{version_id}/sections"
        parent = None
        if is_section:
            body = TemplateDraftSectionCreateRequest.model_validate(request["body"])
        else:
            parent = UUID(request["section_id"])
            path += f"/{parent}/questions"
            body = TemplateDraftQuestionCreateRequest.model_validate(request["body"])
        session, context = await self.context(**binding)
        result = await self.entry.api.construction._request(
            "POST", path, session=session,
            json_body=body.model_dump(mode="json", exclude_unset=True), idempotency_key=request["key"],
        )
        try:
            raw_draft = result.data["draft"]
            counters = (
                "version", "version_row_version", "template_row_version", "definition_schema_version",
                "section_count", "question_count",
            )
            if any(type(raw_draft.get(key)) is not int for key in counters):
                raise ValueError("Append receipt counters differ.")
            receipt = TemplateDraftAppendData.model_validate(result.data)
            draft = receipt.draft
            saved = draft.model_dump(mode="json")
            identities = receipt.section_ids + receipt.question_ids
            reserved = {session.tenant_id, session.user_id, template_id, version_id, draft.created_by,
                        draft.source_starter_version_id, parent}
            if (
                result.meta != {} or receipt.kind != kind or receipt.parent_section_id != parent
                or len(receipt.section_ids) != int(is_section) or len(receipt.question_ids) != 1
                or len(set(identities)) != len(identities) or set(identities).intersection(reserved)
                or draft.tenant_id != session.tenant_id or draft.changed is not True
                or draft.version_row_version != body.expected_row_version + 1
                or any(saved[key] != value for key, value in expected.items())
            ):
                raise ValueError("Append receipt differs.")
        except (ValueError, TypeError, KeyError, AttributeError):
            raise problem() from None
        result = {**context, "item": saved}
        if is_section:
            return {**result, "section_id": str(receipt.section_ids[0])}
        return {**result, "section_id": str(parent), "question_id": str(receipt.question_ids[0])}

# CON_032_TELEGRAM_ADD_BASE_SECTION_V1

# CON_033_TELEGRAM_ADD_SIMPLE_QUESTION_V1

# CON_033_TELEGRAM_CHOICE_QUESTIONS_V1

# CON_033_TELEGRAM_EXTENDED_QUESTION_TYPES_V1

# CON_037_TELEGRAM_QUESTION_UNIT_V1

# CON_039A_TELEGRAM_CUSTOM_PHASES_V1
