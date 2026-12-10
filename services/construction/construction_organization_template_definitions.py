"""Organization definition v1: shared question rules, both work-type sources."""
from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Literal

from pydantic import Field, StrictStr, model_serializer

from services.construction.construction_starter_template_definitions import (
    PHASES, Question, Section, Definition, StarterTemplateDefinitionError,
    _decimal, _validate_definition, normalize_survey_answer,
)


class OrganizationTemplateDefinitionError(ValueError):
    pass


class OrganizationQuestion(Question):
    work_type_source: Literal["MASTER", "ORGANIZATION"] | None = None


class OrganizationSection(Section):
    questions: tuple[OrganizationQuestion, ...] = Field(min_length=1, max_length=2000)
    after_base_phase_code: StrictStr | None = None

    def phase_rank(self):
        anchor = self.after_base_phase_code
        if anchor is None:
            return super().phase_rank()
        if anchor not in PHASES or self.work_phase_code in PHASES or self.work_phase_code != self.code:
            raise ValueError("An additional phase requires a distinct code and a base-phase anchor.")
        return 2 * PHASES.index(anchor) + 1

    @model_serializer(mode="wrap")
    def serialize_phase_anchor(self, handler):
        payload = handler(self)
        if self.after_base_phase_code is None:
            # Preserve canonical JSON and hashes of earlier publications.
            payload.pop("after_base_phase_code", None)
        return payload


class OrganizationDefinition(Definition):
    sections: tuple[OrganizationSection, ...] = Field(min_length=1, max_length=100)


class OrganizationDraftDefinition(OrganizationDefinition):
    sections: tuple[OrganizationSection, ...] = Field(max_length=100)


@dataclass(frozen=True)
class QuestionVisibility:
    code: str
    visible: bool
    required: bool


def matches_question_condition(rule, visible_answers):
    if "all" in rule:
        return all(matches_question_condition(child, visible_answers) for child in rule["all"])
    if "any" in rule:
        return any(matches_question_condition(child, visible_answers) for child in rule["any"])

    answer = visible_answers.get(rule["question_code"])
    if answer is None:
        return False
    question_type, actual = answer
    operator = rule["operator"]
    if operator == "IS_SET":
        return True
    expected = rule["value"]
    if operator == "CONTAINS":
        return isinstance(actual, (tuple, list)) and expected in actual
    options = expected if operator == "IN" else [expected]
    if question_type == "NUMBER":
        try:
            actual = _decimal(actual)
        except (ValueError, ArithmeticError):
            return False
        options = [_decimal(option) for option in options]
    elif type(actual) is not type(options[0]):
        return False
    return actual not in options if operator == "NE" else actual in options


@dataclass(frozen=True)
class ValidatedOrganizationTemplateDefinition:
    source_language: str
    canonical_json: str
    content_hash: str

    def payload(self):
        return json.loads(self.canonical_json)

    def question_visibility(self, answers: Mapping[str, object]) -> tuple[QuestionVisibility, ...]:
        """Project template visibility for the normalized answers of one survey area."""
        if not isinstance(answers, Mapping):
            raise OrganizationTemplateDefinitionError("Question answers must be keyed by code.")
        visible_answers = {}
        states = []
        for section in self.payload()["sections"]:
            gate_code = section["questions"][0]["code"]
            for question in section["questions"]:
                code = question["code"]
                condition = question["show_if"]
                phase_allows_question = (
                    code == gate_code
                    or visible_answers.get(gate_code) == ("SINGLE_CHOICE", "YES")
                )
                visible = (
                    section["active"] and question["active"] and phase_allows_question
                    and (condition is None or matches_question_condition(condition, visible_answers))
                )
                states.append(QuestionVisibility(code, visible, visible and question["required"]))
                if visible:
                    kind = question["question_type"]
                    choices = tuple(option["value"] for option in question["options"])
                    answer = normalize_survey_answer(
                        kind, answers.get(code), schemas=(question["input_schema"], question["validation_schema"]),
                        choice_values=choices,
                    )
                    if answer is not None:
                        visible_answers[code] = (kind, answer)
        return tuple(states)



def validate_organization_template_definition(value, *, source_language, allow_empty=False):
    try:
        checked = _validate_definition(
            value, source_language=source_language,
            definition_model=OrganizationDraftDefinition if allow_empty else OrganizationDefinition)
    except StarterTemplateDefinitionError:
        raise OrganizationTemplateDefinitionError(
            "Organization template definition is invalid.") from None
    return ValidatedOrganizationTemplateDefinition(
        checked.source_language, checked.canonical_json, checked.content_hash)

# CON_038_SURVEY_NUMERIC_AND_BOOLEAN_ANSWERS_V1

# CON_038_TEXT_DATE_CHOICE_ELEMENT_ANSWERS_V1

# CON_039A_VERSIONED_TEMPLATE_PHASE_V1

# CON_038_REQUIRE_PHASE_CONFIRMATION_V1
