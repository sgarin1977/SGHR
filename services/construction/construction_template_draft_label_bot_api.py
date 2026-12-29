"""Original section/question labels through the existing atomic item PATCH."""
from copy import deepcopy
import re
from uuid import UUID, uuid4

from api.routes.construction_organization_templates import OrganizationDefinition
from api.routes.construction_template_versions import (
    TemplateDraftSectionPatchRequest, TemplateDraftQuestionPatchRequest,
    TemplateDraftItemWriteData,
)
from services.construction.construction_template_draft_bot_api import PATH
from services.construction.construction_template_draft_header_bot_api import (
    TemplateDraftHeaderBotApi, digest, used_keys, text_value,
)
from services.construction.construction_language_bot_api import problem
from services.construction.construction_starter_template_definitions import (
    PHASES, _decimal, validate_survey_schema_for_publication,
)


def locate(item, kind, item_id):
    if kind not in ("SECTION", "QUESTION"):
        raise ValueError("Unknown draft item kind.")
    identity = str(UUID(str(item_id)))
    if isinstance(item_id, str) and identity != item_id:
        raise ValueError("A canonical item UUID is required.")
    for section, reference in zip(
        item["definition"]["sections"], item["section_references"],
    ):
        if kind == "SECTION" and reference["id"] == identity:
            return section
        if kind == "QUESTION":
            for question, child in zip(section["questions"], reference["questions"]):
                if child["id"] == identity:
                    return question
    raise problem(404, "not_found")


def label_fields(item, kind, item_id, value):
    value = text_value("title", value)
    candidate = deepcopy(item["definition"])
    target = locate({**item, "definition": candidate}, kind, item_id)
    language = item["source_language"]
    labels = candidate["labels"]
    old_key = target["label_key"]
    original = labels[language][old_key]
    if original == value:
        return {"fields": {"label_key": old_key}}, candidate, original

    # Temporarily detach this reference to detect every other use of the key.
    existing = set().union(*(set(values) for values in labels.values()))
    fresh_key = "item_label_" + uuid4().hex
    while fresh_key in existing:
        fresh_key = "item_label_" + uuid4().hex
    target["label_key"] = fresh_key
    key = fresh_key if old_key in used_keys(candidate) else old_key
    target["label_key"] = key
    labels[language][key] = value
    for code, values in labels.items():
        if code != language:
            values.pop(key, None)

    candidate = OrganizationDefinition.model_validate(candidate).model_dump(mode="json")
    if set(candidate["labels"][language]) != used_keys(candidate):
        raise ValueError("Original labels are incomplete.")
    return {
        "fields": {"label_key": key},
        "labels": deepcopy(candidate["labels"]),
    }, candidate, original


QUESTION_SETTINGS = ("unit_code", "formula_type", "photo_policy")


def question_setting_request(item, question_id, field, value):
    if field not in QUESTION_SETTINGS or (value is not None and not isinstance(value, str)):
        raise ValueError("Invalid question setting.")
    candidate = deepcopy(item["definition"])
    question, _ = question_rule_context({**item, "definition": candidate}, question_id)
    if field in ("unit_code", "formula_type") and question["question_type"] not in ("NUMBER", "CALCULATED"):
        raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
    question[field] = value
    return question_patch_request(item, question_id, candidate, {field: value})


def option_request(item, question_id, index, value):
    candidate = deepcopy(item["definition"])
    question, _ = question_rule_context({**item, "definition": candidate}, question_id)
    if question["question_type"] not in ("SINGLE_CHOICE", "MULTI_CHOICE"):
        raise ValueError("A choice question is required.")
    options = question["options"]
    if type(index) is not int or not 0 <= index <= len(options):
        raise ValueError("Invalid option index.")
    labels = candidate["labels"]
    language = item["source_language"]
    if value is not None:
        value = text_value("title", value)
    if index == len(options):
        if value is None or len(options) >= 128:
            raise ValueError("Invalid new option.")
        suffix = uuid4().hex
        key = "option_" + suffix
        options.append({"value": "OPTION_" + suffix.upper(), "label_key": key})
        labels[language][key] = value
    else:
        option = options[index]
        key = option["label_key"]
        if value != labels[language][key]:
            options.pop(index)
            if key in used_keys(candidate):
                key = "option_" + uuid4().hex
            else:
                for translations in labels.values():
                    translations.pop(key, None)
            if value is not None:
                labels[language][key] = value
                options.insert(index, {**option, "label_key": key})
    return question_patch_request(item, question_id, candidate, {"options": options})


def condition_context(item, question_id):
    identity = str(UUID(str(question_id)))
    payload = item["definition"]
    labels = payload["labels"][item["source_language"]]
    sources = {}
    for section, reference in zip(payload["sections"], item["section_references"], strict=True):
        pairs = zip(section["questions"], reference["questions"], strict=True)
        for index, (question, row) in enumerate(pairs):
            if row["id"] == identity:
                if index == 0:
                    raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
                # The current phase already gates later questions on YES.
                own_gate = sources[reference["questions"][0]["id"]]
                own_gate["answers"] = [(value, label) for value, label in own_gate["answers"] if value == "YES"]
                return question, labels[question["label_key"]], sources
            kind = question["question_type"]
            if kind == "BOOLEAN":
                answers = [(False, None), (True, None)]
            elif kind == "SINGLE_CHOICE":
                answers = [(option["value"], labels[option["label_key"]]) for option in question["options"]]
            else:
                continue
            sources[row["id"]] = {
                "code": question["code"], "label": labels[question["label_key"]],
                "section": labels[section["label_key"]], "answers": answers,
            }
    raise problem(404, "not_found")


def question_patch_request(item, question_id, candidate, fields):
    try:
        candidate = OrganizationDefinition.model_validate(candidate).model_dump(mode="json")
    except ValueError:
        raise problem(422, "TEMPLATE_STRUCTURE_INVALID") from None
    if set(candidate["labels"][item["source_language"]]) != used_keys(candidate):
        raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
    body = TemplateDraftQuestionPatchRequest.model_validate({
        "expected_row_version": item["version_row_version"], "fields": fields,
        **({"labels": candidate["labels"]} if candidate["labels"] != item["definition"]["labels"] else {}),
    })
    body.normalized_values("QUESTION")
    request = {
        "template_id": item["template_id"], "version_id": item["version_id"],
        "kind": "QUESTION", "item_id": str(question_id),
        "body": body.model_dump(mode="json", exclude_unset=True),
        "version": item["version"], "source_language": item["source_language"],
        "expected_title": item["title"], "expected_description": item["description"],
        "definition_hash": digest(candidate), "section_count": item["section_count"],
        "question_count": item["question_count"],
    }
    return request


NUMERIC_BOUND_FIELDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")


def decimal_text(value):
    if not isinstance(value, str):
        raise ValueError("A decimal value is required.")
    value = value.strip().replace(",", ".")
    try:
        _decimal(value)
    except (ValueError, ArithmeticError):
        raise ValueError("An exact decimal value is required.") from None
    return value


def numeric_bound_target(item, question_id):
    target = locate(item, "QUESTION", question_id)
    if target["question_type"] not in ("NUMBER", "CALCULATED"):
        raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
    return target


def check_numeric_bounds(*schemas):
    lower, upper = [], []
    for schema in schemas:
        for name, bounds in (("minimum", lower), ("maximum", upper)):
            if name in schema:
                bounds.append((_decimal(schema[name]), False))
            exclusive = "exclusive" + name.capitalize()
            if exclusive in schema:
                bounds.append((_decimal(schema[exclusive]), True))
    if any(a > b or (a == b and (strict_a or strict_b))
           for a, strict_a in lower for b, strict_b in upper):
        raise problem(422, "TEMPLATE_BOUNDS_CONFLICT")


def numeric_bound_request(item, question_id, *, field, value):
    if field not in NUMERIC_BOUND_FIELDS:
        raise ValueError("Unknown numeric bound.")
    value = None if value is None else decimal_text(value)
    candidate = deepcopy(item["definition"])
    target = numeric_bound_target({**item, "definition": candidate}, question_id)
    schema = target["validation_schema"]
    original = schema.get(field)
    if value is None:
        schema.pop(field, None)
    elif original is not None and _decimal(original) == _decimal(value):
        value = original
    else:
        schema[field] = value
        check_numeric_bounds(target["input_schema"], schema)
    request = question_patch_request(item, question_id, candidate, {"validation_schema": schema})
    return {"request": request, "field": field, "original": original, "value": value}


def condition_request(item, question_id, *, source_id=None, value=None):
    target, label, sources = condition_context(item, question_id)
    source = None if source_id is None else sources.get(str(source_id))
    if source_id is None and value is None:
        rule = None
        answer_label = None
    else:
        if source is None:
            raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
        matching = [(answer, text) for answer, text in source["answers"]
                    if type(answer) is type(value) and answer == value]
        if len(matching) != 1:
            raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
        rule = {"question_code": source["code"], "operator": "EQ", "value": value}
        answer_label = matching[0][1]
    candidate = deepcopy(item["definition"])
    locate({**item, "definition": candidate}, "QUESTION", question_id)["show_if"] = rule
    request = question_patch_request(item, question_id, candidate, {"show_if": rule})
    return {
        "request": request, "label": label, "original": target["show_if"], "source": source,
        "answer_label": answer_label, "answer": value,
    }


QUESTION_RULE_FIELDS = ("show_if", "input_schema", "validation_schema")


def question_rule_context(item, question_id):
    preceding = []
    identity = str(question_id)
    definition = item["definition"]
    labels = definition["labels"][item["source_language"]]
    for section, reference in zip(definition["sections"], item["section_references"], strict=True):
        for index, (question, row) in enumerate(zip(section["questions"], reference["questions"], strict=True)):
            if row["id"] == identity:
                if not index:
                    raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
                return question, preceding
            preceding.append((question["code"], labels[question["label_key"]]))
    raise problem(404, "not_found")


def question_rule_request(item, question_id, field, value):
    if field not in QUESTION_RULE_FIELDS or not (
        isinstance(value, dict) or (field == "show_if" and value is None)
    ):
        raise problem(422, "TEMPLATE_STRUCTURE_INVALID")
    candidate = deepcopy(item["definition"])
    question, _ = question_rule_context({**item, "definition": candidate}, question_id)
    original = question[field]
    question[field] = value
    if field != "show_if":
        try:
            validate_survey_schema_for_publication(value)
            if original != value and question["question_type"] in ("NUMBER", "CALCULATED"):
                check_numeric_bounds(question["input_schema"], question["validation_schema"])
        except (ValueError, ArithmeticError):
            raise problem(422, "TEMPLATE_STRUCTURE_INVALID") from None
    return question_patch_request(item, question_id, candidate, {field: value})


DEFAULT_SOURCES = ("ORG_CONSTANT", "PROJECT_VALUE")
QUESTION_DETAILS = (*DEFAULT_SOURCES, "help_text", "help_media_ref")


def detail_value(item, question, field):
    if field == "help_text":
        key = question["help_text_key"]
        return item["definition"]["labels"][item["source_language"]][key] if key else None
    return question["help_media_ref"]


def question_detail_request(item, question_id, field, value):
    if field not in QUESTION_DETAILS or (value is not None and not isinstance(value, str)):
        raise ValueError("Invalid detail.")
    candidate = deepcopy(item["definition"])
    question = locate({**item, "definition": candidate}, "QUESTION", question_id)
    if field in DEFAULT_SOURCES:
        fields = {
            "default_source": field if value is not None else "NONE",
            "default_value": {"field": value} if value is not None else None,
        }
    elif field == "help_media_ref":
        fields = {field: value}
    else:
        language = item["source_language"]
        labels = candidate["labels"]
        old = question["help_text_key"]
        if value is not None:
            value = text_value("title", value)
        key = old
        if value != detail_value(item, question, field):
            question["help_text_key"] = None
            shared = old in used_keys(candidate)
            if old and not shared:
                for translations in labels.values():
                    translations.pop(old, None)
            key = None
            if value is not None:
                key = old if old and not shared else "help_" + uuid4().hex
                if key in used_keys(candidate):
                    raise ValueError("Duplicate help key.")
                labels[language][key] = value
        fields = {"help_text_key": key}
    question.update(fields)
    return question_patch_request(item, question_id, candidate, fields)


WORK_TYPE_BINDING_FIELDS = (
    "work_type_source", "work_type_id", "work_type_version_policy", "pinned_work_type_version_id",
)


def work_type_binding_request(item, question_id, *, choice, policy):
    fields = dict.fromkeys(WORK_TYPE_BINDING_FIELDS)
    if choice is None:
        if policy is not None:
            raise ValueError("An empty binding has no version policy.")
    else:
        source = choice["source"]
        if source not in ("MASTER", "ORGANIZATION") or policy not in ("CURRENT_PUBLISHED", "PINNED"):
            raise ValueError("A supported work type and version policy are required.")
        identity, version = UUID(choice["id"]), UUID(choice["version_id"])
        if not identity.int or not version.int or identity == version:
            raise ValueError("Invalid published work-type identity.")
        fields.update(
            work_type_source=source, work_type_id=str(identity), work_type_version_policy=policy,
            pinned_work_type_version_id=str(version) if policy == "PINNED" else None,
        )
    candidate = deepcopy(item["definition"])
    question, _ = question_rule_context({**item, "definition": candidate}, question_id)
    question.update(fields)
    return question_patch_request(item, question_id, candidate, fields)


def body_model(kind):
    if kind == "SECTION":
        return TemplateDraftSectionPatchRequest
    if kind == "QUESTION":
        return TemplateDraftQuestionPatchRequest
    raise ValueError("Unknown draft item kind.")


def editable_fields(kind, body):
    fields = body["fields"]
    keys = set(fields)
    if keys == {"label_key"}:
        return True
    if kind == "QUESTION" and keys == {"default_source", "default_value"}:
        source, value = fields["default_source"], fields["default_value"]
        return "labels" not in body and (
            (source == "NONE" and value is None)
            or (source in DEFAULT_SOURCES and isinstance(value, dict)
                and set(value) == {"field"} and isinstance(value["field"], str))
        )
    if kind == "QUESTION" and keys == {"help_text_key"}:
        return fields["help_text_key"] is None or isinstance(fields["help_text_key"], str)
    if kind == "QUESTION" and keys == {"help_media_ref"}:
        return "labels" not in body and (
            fields["help_media_ref"] is None or isinstance(fields["help_media_ref"], str)
        )
    if len(keys) == 1 and keys.issubset(QUESTION_SETTINGS):
        value = fields[next(iter(keys))]
        return kind == "QUESTION" and "labels" not in body and (
            value is None or isinstance(value, str)
        )
    if keys == {"options"}:
        return kind == "QUESTION" and isinstance(fields["options"], list) and bool(fields["options"])
    if keys == set(WORK_TYPE_BINDING_FIELDS):
        return kind == "QUESTION" and "labels" not in body
    if len(keys) == 1 and keys.issubset(QUESTION_RULE_FIELDS):
        field = next(iter(keys))
        value = fields[field]
        return kind == "QUESTION" and "labels" not in body and (
            isinstance(value, dict) or (field == "show_if" and value is None)
        )
    if keys == {"after_base_phase_code", "sort_order"}:
        order = fields["sort_order"]
        return (
            kind == "SECTION" and "labels" not in body and fields["after_base_phase_code"] in PHASES
            and type(order) is int and 0 <= order <= 2**31 - 1
        )
    if keys == {"sort_order"}:
        value = fields["sort_order"]
        return "labels" not in body and type(value) is int and 0 <= value <= 2147483647
    allowed = {"active", "required"} if kind == "QUESTION" else {"active"}
    return (
        len(keys) == 1 and keys.issubset(allowed)
        and "labels" not in body
        and all(type(value) is bool for value in fields.values())
    )


def flag_fields(item, kind, item_id, field, value):
    allowed = {"active", "required"} if kind == "QUESTION" else {"active"}
    if kind not in ("SECTION", "QUESTION") or field not in allowed or type(value) is not bool:
        raise ValueError("An explicit supported Boolean field is required.")
    candidate = deepcopy(item["definition"])
    target = locate({**item, "definition": candidate}, kind, item_id)
    original = target[field]
    if type(original) is not bool:
        raise problem()
    target[field] = value
    try:
        candidate = OrganizationDefinition.model_validate(candidate).model_dump(mode="json")
    except ValueError:
        raise problem(422, "TEMPLATE_STRUCTURE_INVALID") from None
    return {"fields": {field: value}}, candidate, original


def order_value(value):
    if isinstance(value, str):
        value = value.strip()
        if not value or len(value) > 10 or not value.isascii() or not value.isdecimal():
            raise ValueError("A nonnegative integer is required.")
        value = int(value)
    if type(value) is not int or not 0 <= value <= 2147483647:
        raise ValueError("Order must fit the existing PostgreSQL integer column.")
    return value


def order_fields(item, kind, item_id, value):
    value = order_value(value)
    candidate = deepcopy(item["definition"])
    target = locate({**item, "definition": candidate}, kind, item_id)
    original = target["sort_order"]
    target["sort_order"] = value
    # Match the existing server normalization before checking the whole draft.
    for section in candidate["sections"]:
        section["questions"].sort(key=lambda row: row["sort_order"])
    candidate["sections"].sort(key=lambda row: row["sort_order"])
    try:
        candidate = OrganizationDefinition.model_validate(candidate).model_dump(mode="json")
    except ValueError:
        raise problem(422, "TEMPLATE_ORDER_INVALID") from None
    return {"fields": {"sort_order": value}}, candidate, original


class TemplateDraftLabelBotApi(TemplateDraftHeaderBotApi):
    async def prepare_label(
        self, *, template_id, version_id, expected_row_version,
        expected_definition_hash, kind, item_id, value, **binding,
    ):
        value = text_value("title", value)
        model = body_model(kind)
        model(expected_row_version=expected_row_version)
        result = await self.read_draft(
            template_id=template_id, version_id=version_id,
            include_content=True, **binding,
        )
        item = result["item"]
        if (
            item["version_row_version"] != expected_row_version
            or item["definition_hash"] != expected_definition_hash
        ):
            raise problem(409, "ROW_VERSION_CONFLICT")
        fields, candidate, original = label_fields(item, kind, item_id, value)
        body = model.model_validate({
            "expected_row_version": expected_row_version, **fields,
        })
        body.normalized_values(kind)
        request = {
            "template_id": str(template_id), "version_id": str(version_id),
            "kind": kind, "item_id": str(UUID(str(item_id))),
            "body": body.model_dump(mode="json", exclude_unset=True),
            "version": item["version"], "source_language": item["source_language"],
            "expected_title": item["title"],
            "expected_description": item["description"],
            "definition_hash": digest(candidate),
            "section_count": item["section_count"],
            "question_count": item["question_count"],
        }
        return {
            **result, "request": request, "field": "label",
            "original": original, "value": value,
        }

    async def prepare_flag(
        self, *, template_id, version_id, expected_row_version,
        expected_definition_hash, kind, item_id, field, **binding,
    ):
        allowed = {"active", "required"} if kind == "QUESTION" else {"active"}
        if kind not in ("SECTION", "QUESTION") or field not in allowed:
            raise ValueError("Unsupported Boolean field.")
        model = body_model(kind)
        model(expected_row_version=expected_row_version)
        result = await self.read_draft(
            template_id=template_id, version_id=version_id,
            include_content=True, **binding,
        )
        item = result["item"]
        if (
            item["version_row_version"] != expected_row_version
            or item["definition_hash"] != expected_definition_hash
        ):
            raise problem(409, "ROW_VERSION_CONFLICT")
        original = locate(item, kind, item_id)[field]
        if type(original) is not bool:
            raise problem()
        value = not original
        fields, candidate, original = flag_fields(item, kind, item_id, field, value)
        body = model.model_validate({
            "expected_row_version": expected_row_version, **fields,
        })
        body.normalized_values(kind)
        target = locate(item, kind, item_id)
        request = {
            "template_id": str(template_id), "version_id": str(version_id),
            "kind": kind, "item_id": str(UUID(str(item_id))),
            "body": body.model_dump(mode="json", exclude_unset=True),
            "version": item["version"], "source_language": item["source_language"],
            "expected_title": item["title"],
            "expected_description": item["description"],
            "definition_hash": digest(candidate),
            "section_count": item["section_count"],
            "question_count": item["question_count"],
        }
        return {
            **result, "request": request, "field": field,
            "original": original, "value": value,
            "label": item["definition"]["labels"][item["source_language"]][target["label_key"]],
        }

    async def prepare_order(
        self, *, template_id, version_id, expected_row_version,
        expected_definition_hash, kind, item_id, value, **binding,
    ):
        value = order_value(value)
        model = body_model(kind)
        model(expected_row_version=expected_row_version)
        result = await self.read_draft(
            template_id=template_id, version_id=version_id,
            include_content=True, **binding,
        )
        item = result["item"]
        if (
            item["version_row_version"] != expected_row_version
            or item["definition_hash"] != expected_definition_hash
        ):
            raise problem(409, "ROW_VERSION_CONFLICT")
        fields, candidate, original = order_fields(item, kind, item_id, value)
        body = model.model_validate({
            "expected_row_version": expected_row_version, **fields,
        })
        body.normalized_values(kind)
        request = {
            "template_id": str(template_id), "version_id": str(version_id),
            "kind": kind, "item_id": str(UUID(str(item_id))),
            "body": body.model_dump(mode="json", exclude_unset=True),
            "version": item["version"], "source_language": item["source_language"],
            "expected_title": item["title"],
            "expected_description": item["description"],
            "definition_hash": digest(candidate),
            "section_count": item["section_count"],
            "question_count": item["question_count"],
        }
        return {
            **result, "request": request, "field": "sort_order",
            "original": original, "value": value,
        }

    async def prepare_bound(
        self, *, template_id, version_id, expected_row_version, expected_definition_hash,
        item_id, field, value, **binding,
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
        return {**result, **numeric_bound_request(item, item_id, field=field, value=value)}

    async def write_label(self, *, request, **binding):
        names = {
            "template_id", "version_id", "kind", "item_id", "body",
            "version", "source_language", "expected_title",
            "expected_description", "definition_hash",
            "section_count", "question_count", "key",
        }
        if not isinstance(request, dict) or set(request) != names:
            raise ValueError("Invalid label operation.")
        identities = {}
        for name in ("template_id", "version_id", "item_id"):
            identities[name] = UUID(request[name])
            if str(identities[name]) != request[name]:
                raise ValueError("Noncanonical label operation identity.")
        kind, key = request["kind"], request["key"]
        model = body_model(kind)
        raw = request["body"]
        if (
            not isinstance(key, str) or not 1 <= len(key) <= 255
            or any(not 33 <= ord(char) <= 126 for char in key)
            or not isinstance(raw, dict)
            or not {"expected_row_version", "fields"}.issubset(raw)
            or not set(raw).issubset({"expected_row_version", "fields", "labels"})
            or not isinstance(raw["fields"], dict)
            or not editable_fields(kind, raw)
            or any(
                type(request[name]) is not int or request[name] < 1
                for name in ("version", "section_count", "question_count")
            )
            or not isinstance(request["definition_hash"], str)
            or re.fullmatch(r"[0-9a-f]{64}", request["definition_hash"]) is None
        ):
            raise ValueError("Invalid label operation metadata.")
        body = model.model_validate(raw)
        body.normalized_values(kind)
        session, context = await self.context(**binding)
        segment = "sections" if kind == "SECTION" else "questions"
        result = await self.entry.api.construction._request(
            "PATCH",
            PATH + "/" + request["template_id"] + "/drafts/"
            + request["version_id"] + "/" + segment + "/" + request["item_id"],
            session=session,
            json_body=body.model_dump(mode="json", exclude_unset=True),
            idempotency_key=key,
        )
        try:
            counters = (
                "template_row_version", "version", "version_row_version",
                "definition_schema_version", "section_count", "question_count",
            )
            if (
                not isinstance(result.data, dict)
                or not isinstance(result.data.get("draft"), dict)
                or any(type(result.data["draft"].get(name)) is not int for name in counters)
            ):
                raise ValueError("Label response counters differ.")
            receipt = TemplateDraftItemWriteData.model_validate(result.data)
            item = receipt.draft
            if (
                result.meta != {} or receipt.kind != kind
                or receipt.item_id != identities["item_id"]
                or item.tenant_id != session.tenant_id
                or item.template_id != identities["template_id"]
                or item.version_id != identities["version_id"]
                or item.version != request["version"]
                or item.version_row_version != body.expected_row_version + int(item.changed)
                or item.source_language != request["source_language"]
                or item.title != request["expected_title"]
                or item.description != request["expected_description"]
                or item.definition_hash != request["definition_hash"]
                or item.section_count != request["section_count"]
                or item.question_count != request["question_count"]
            ):
                raise ValueError("Label write receipt differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "item": item.model_dump(mode="json")}

# CON_038_TELEGRAM_DISPLAY_CONDITION_V1

# CON_038_TELEGRAM_NUMERIC_BOUNDS_V1

# CON_038_TELEGRAM_ADVANCED_RULES_V1

# CON_039_TELEGRAM_QUESTION_BINDING_V1

# CON_039A_TELEGRAM_CUSTOM_PHASES_V1
