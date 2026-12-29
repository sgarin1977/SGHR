"""Read organization work through the existing Construction HTTP contract."""
import json
import re
from decimal import Decimal, DecimalException
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictStr, model_validator

from api.routes.construction_calculation_settings import DecimalText
from api.routes.construction_organization_work_items import (
    WorkItemListEnvelope, WorkItemLocalizedListMeta, WorkItemReadEnvelope,
    WorkItemPatchRequest, WorkItemTranslatedNameData, WorkItemWriteEnvelope, decode_cursor, encode_cursor,
)
from api.routes.construction_master_work_types import (
    MasterWorkTypeListEnvelope, MasterWorkTypeUkrainianFields, MasterWorkTypeVersionEnvelope,
    MasterWorkTypeSettingsPatch, MasterWorkTypeSettingsWriteData,
    decode_cursor as decode_master_cursor, encode_cursor as encode_master_cursor,
)
from api.routes.construction_price_books import (
    PriceBookCreate, PriceBookEnvelope, PriceBookListEnvelope, PriceBookPatch,
    PriceBookPlacePageMeta, PriceBookWriteEnvelope,
    cursor_for, cursor_position,
)
from api.routes.construction_organization_work_types import (
    OrganizationWorkTypeCatalogEnvelope, OrganizationWorkTypeDraftData,
    OrganizationWorkTypeCreateRequest, OrganizationWorkTypeCreatedData,
    OrganizationWorkTypeDefinitionPatchRequest, OrganizationWorkTypeDefinitionEditData,
    OrganizationWorkTypeRevisionRequest, OrganizationWorkTypeRevisionData,
    OrganizationWorkTypePublicationRequest, OrganizationWorkTypePublicationData,
    OrganizationWorkTypeParameterWriteRequest, OrganizationWorkTypeParameterWriteData,
    OrganizationWorkTypeEnvelope, OrganizationWorkTypePublishedData,
    decode_catalog_cursor as decode_org_type_cursor, encode_catalog_cursor as encode_org_type_cursor,
)
from api.routes.construction_work_prices import (
    WorkCostPlusCreateRequest, WorkCostPlusUpdateRequest, WorkCostUpdateRequest,
    WorkFixedPriceUpdateRequest, WorkPriceCreateRequest, WorkPriceEnvelope, WorkPriceListEnvelope,
    WorkPriceUpdateRequest, WorkPriceWriteEnvelope,
    cursor_for as work_price_cursor_for, cursor_position as work_price_cursor_position,
)
from services.api_idempotency import hash_request_payload
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_currency_bot_api import ConstructionCurrencyBotApi
from services.construction.construction_language_bot_api import ConstructionLanguageBotApi, problem
from services.construction.construction_master_work_types import (
    ConstructionMasterWorkTypeValidationError, MasterWorkTypeCursor,
    MasterWorkTypePreference, WorkTypeVersionDefinition,
)
from services.construction.construction_onboarding import ConstructionOnboardingValidationError
from services.construction.construction_organization_work_items import WorkItemDefinition
from services.construction.construction_organization_work_types import (
    OrganizationWorkTypeDraftVersionState, OrganizationWorkTypeParameterInput,
)
from services.construction.construction_price_books import PriceBookGeography
from services.construction.construction_unit_catalog_bot_api import ConstructionUnitCatalogBotApi
from services.construction.construction_work_pricing import calculate_cost_plus_base_price
from ui.construction_unit_catalog import unit_text


PATH = "construction/settings/work-items"
PRICE_BOOK_PATH = "construction/settings/price-books"
MASTER_TYPES_PATH = "construction/settings/master-work-types"
MASTER_PREFERENCE_FIELDS = {"enabled", "preferred", "display_order", "label_override"}
ORG_TYPES_PATH = "construction/settings/organization-work-types"
PAGE_SIZE = 6


def cost_plus_sale(cost, markup):
    return calculate_cost_plus_base_price(internal_unit_cost=Decimal(cost), markup_percent=Decimal(markup))


class LocalizedWorkType(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: StrictStr
    name: StrictStr | None
    parameters: dict[str, StrictStr]


def localized_type(meta, language, params, *, master=False):
    if not meta:
        return {}
    if master and language == "uk" and set(meta) == {"ukrainian"}:
        labels = MasterWorkTypeUkrainianFields.model_validate(meta["ukrainian"])
    elif set(meta) == {"localized"}:
        labels = LocalizedWorkType.model_validate(meta["localized"])
        if labels.language != language:
            raise ValueError("Work type language differs.")
    else:
        raise ValueError("Unexpected work type metadata.")
    if not labels.parameters.keys() <= {row.parameter_code for row in params}:
        raise ValueError("Work type parameter labels differ.")
    if (labels.name is not None and not labels.name.strip()) or any(
        not label.strip() for label in labels.parameters.values()
    ):
        raise ValueError("Empty work type translation.")
    return {"localized_name": labels.name, "localized_parameters": labels.parameters}


class WorkPriceCostDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pricing_model: Literal["FIXED_SELL_PRICE", "COST_PLUS"]
    internal_cost_unit: DecimalText | None
    markup_percent: DecimalText | None

    @model_validator(mode="after")
    def coherent(self):
        if self.pricing_model == "COST_PLUS":
            if self.internal_cost_unit is None or self.markup_percent is None:
                raise ValueError("Cost-plus requires cost and markup.")
        elif self.markup_percent is not None:
            raise ValueError("Fixed sales price cannot have a markup.")
        return self


class WorkCatalogBotApi(ConstructionLanguageBotApi):
    async def context(self, **binding):
        session, home = await self._session(**binding)
        language = home.get("language")
        if not isinstance(language, str) or not language.strip():
            raise problem()
        return session, {
            "actor_user_id": str(session.user_id), "language": language,
            "can_edit": home.get("can_edit_pricing_profiles") is True,
            "can_edit_cost": home.get("can_edit_work_costs") is True,
        }

    async def list_master_types(self, *, cursor=None, **binding):
        session, context = await self.context(**binding)
        try:
            after = decode_master_cursor(cursor, actor=session)
        except ConstructionMasterWorkTypeValidationError:
            raise problem(422, "validation_error") from None
        params = {"limit": PAGE_SIZE}
        if cursor is not None:
            params["cursor"] = cursor
        params["include_translations"] = "true"
        result = await self.entry.api.construction._request(
            "GET", MASTER_TYPES_PATH, session=session, params=params,
        )
        try:
            page = MasterWorkTypeListEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            ids = [item.work_type_id for item in page.data]
            if page.meta.ukrainian_names is not None and (
                context["language"] != "uk" or page.meta.localized_names is not None
            ):
                raise ValueError("Master catalog language differs.")
            names = page.meta.ukrainian_names or page.meta.localized_names or {}
            if not names.keys() <= {item.version_id for item in page.data} or any(
                not name.strip() for name in names.values()
            ):
                raise ValueError("Master catalog labels differ.")
            following = page.meta.pagination.next_cursor
            if (
                len(ids) > PAGE_SIZE or ids != sorted(set(ids))
                or any(not item.work_type_id.int or not item.version_id.int or not item.name.strip()
                       or item.version < 1 for item in page.data)
                or after is not None and ids and ids[0] <= after.after_work_type_id
                or following is not None and (
                    len(ids) != PAGE_SIZE or following != encode_master_cursor(
                        MasterWorkTypeCursor(session.tenant_id, session.user_id, ids[-1]), actor=session,
                    )
                )
            ):
                raise ValueError("Master catalog page differs.")
        except (TypeError, ValueError, AttributeError):
            raise problem() from None
        return {
            **context, "next_cursor": following,
            "items": [
                {**item.model_dump(mode="json"), "localized_name": names.get(item.version_id)}
                for item in page.data
            ],
        }

    async def update_master_settings(self, *, work_type_id, current, fields, **binding):
        try:
            if not isinstance(work_type_id, UUID) or not work_type_id.int:
                raise ValueError("Invalid master work type.")
            if not fields or not fields.keys() <= MASTER_PREFERENCE_FIELDS:
                raise ValueError("Invalid preference fields.")
            before = MasterWorkTypePreference.model_validate(current)
            desired = MasterWorkTypePreference.model_validate(before.model_dump() | fields)
            changed = before != desired
            version = (before.row_version or 0) + 1 if changed else before.row_version
            body = MasterWorkTypeSettingsPatch(expected_row_version=before.row_version, **fields)
        except (TypeError, ValueError, AttributeError):
            raise problem(422, "validation_error") from None
        session, context = await self.context(**binding)
        if context["can_edit"] is not True:
            raise problem(403, "forbidden")
        result = await self.entry.api.construction._request(
            "PATCH", f"{MASTER_TYPES_PATH}/{work_type_id}/settings", session=session,
            json_body=body.model_dump(mode="json", exclude_unset=True),
        )
        try:
            receipt = MasterWorkTypeSettingsWriteData.model_validate_json(json.dumps(result.data, allow_nan=False))
            if (
                result.meta != {} or receipt.work_type_id != work_type_id
                or type(result.data["changed"]) is not bool or receipt.changed is not changed
                or receipt.settings.model_dump() != (desired.model_dump() | {"row_version": version})
            ):
                raise ValueError("Master preference receipt differs.")
        except (TypeError, ValueError, AttributeError, KeyError):
            raise problem() from None
        return {**context, "settings": receipt.settings.model_dump(mode="json")}

    async def get_master_type(self, *, work_type_id, version_id, **binding):
        if any(not isinstance(value, UUID) or not value.int for value in (work_type_id, version_id)):
            raise problem(422, "validation_error")
        session, context = await self.context(**binding)
        options = {"params": {"include_translations": "true"}}
        result = await self.entry.api.construction._request(
            "GET", f"{MASTER_TYPES_PATH}/{work_type_id}/versions/{version_id}", session=session, **options,
        )
        try:
            envelope = MasterWorkTypeVersionEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            detail = envelope.data
            params = detail.parameters
            if (
                (detail.version.work_type_id, detail.version.version_id) != (work_type_id, version_id)
                or any(item.work_type_version_id != version_id for item in params)
                or len({item.id for item in params}) != len(params)
                or len({item.parameter_code for item in params}) != len(params)
                or [item.sort_order for item in params] != sorted(item.sort_order for item in params)
            ):
                raise ValueError("Work type version differs.")
            localized = localized_type(envelope.meta, context["language"], params, master=True)
        except (TypeError, ValueError, AttributeError):
            raise problem() from None
        return {**context, **detail.model_dump(mode="json"), **localized}

    async def list_org_types(
        self, *, cursor=None, published_only=False, include_classification=False, **binding,
    ):
        if type(published_only) is not bool or type(include_classification) is not bool:
            raise problem(422, "validation_error")
        session, context = await self.context(**binding)
        try:
            after = decode_org_type_cursor(cursor, actor=session)
        except ConstructionOnboardingValidationError:
            raise problem(422, "validation_error") from None
        params = {"limit": PAGE_SIZE}
        if cursor is not None:
            params["cursor"] = cursor
        params["include_translations"] = "true"
        if published_only:
            params["published_only"] = "true"
        if include_classification:
            params["include_classification"] = "true"
        result = await self.entry.api.construction._request(
            "GET", ORG_TYPES_PATH, session=session, params=params,
        )
        try:
            page = OrganizationWorkTypeCatalogEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            if published_only and any(
                not item.work_type.active or item.latest_version is None
                or item.latest_version.status != "PUBLISHED" for item in page.data
            ):
                raise ValueError("Published organization work-type scope differs.")
            names = page.meta.localized_names or {}
            classifications = page.meta.classifications or {}
            version_ids = {
                item.latest_version.version_id for item in page.data if item.latest_version is not None
            }
            if include_classification and set(classifications) != version_ids:
                raise ValueError("Organization work-type classification differs.")
            if not include_classification and classifications:
                raise ValueError("Unexpected organization work-type classification.")
            published_ids = {
                item.latest_version.version_id for item in page.data
                if item.latest_version is not None and item.latest_version.status == "PUBLISHED"
            }
            if not names.keys() <= published_ids or any(not name.strip() for name in names.values()):
                raise ValueError("Organization work type translations differ.")
            ids = [item.work_type.id for item in page.data]
            following = page.meta.pagination.next_cursor
            if (
                len(ids) > PAGE_SIZE or ids != sorted(set(ids)) or any(not value.int for value in ids)
                or after is not None and ids and ids[0] <= after
                or following is not None and (
                    len(ids) != PAGE_SIZE or following != encode_org_type_cursor(ids[-1], actor=session)
                )
            ):
                raise ValueError("Organization work-type page differs.")
        except (TypeError, ValueError, AttributeError):
            raise problem() from None
        return {
            **context, "next_cursor": following,
            "items": [
                {
                    **item.model_dump(mode="json"),
                    "localized_name": names.get(item.latest_version.version_id) if item.latest_version else None,
                    **(
                        classifications[item.latest_version.version_id].model_dump(mode="json")
                        if include_classification and item.latest_version is not None else {}
                    ),
                }
                for item in page.data
            ],
        }

    async def get_org_type(self, *, work_type_id, version_id, status, **binding):
        if (
            any(not isinstance(value, UUID) or not value.int for value in (work_type_id, version_id))
            or status not in ("DRAFT", "PUBLISHED")
        ):
            raise problem(422, "validation_error")
        session, context = await self.context(**binding)
        section = "drafts" if status == "DRAFT" else "versions"
        schema = OrganizationWorkTypeDraftData if status == "DRAFT" else OrganizationWorkTypePublishedData
        result = await self.entry.api.construction._request(
            "GET", f"{ORG_TYPES_PATH}/{work_type_id}/{section}/{version_id}", session=session,
            **({"params": {"include_translations": "true"}} if status == "PUBLISHED" else {}),
        )
        try:
            envelope = OrganizationWorkTypeEnvelope[schema].model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            detail = envelope.data
            params = detail.parameters
            if (
                (status == "DRAFT" and envelope.meta != {})
                or detail.work_type.id != work_type_id or detail.version.id != version_id
                or len({item.id for item in params}) != len(params)
                or len({item.parameter_code for item in params}) != len(params)
            ):
                raise ValueError("Organization work-type version differs.")
            localized = localized_type(envelope.meta, context["language"], params)
        except (TypeError, ValueError, AttributeError):
            raise problem() from None
        return {**context, **detail.model_dump(mode="json"), **localized}

    async def org_type_seed(self, *, work_type_id, version_id, **binding):
        result = await self.get_master_type(work_type_id=work_type_id, version_id=version_id, **binding)
        try:
            version = result["version"]
            fields = WorkTypeVersionDefinition.model_fields
            parameter_fields = OrganizationWorkTypeParameterInput.model_fields
            seed = {
                "source_master_work_type_id": str(work_type_id),
                "version": {key: version[key] for key in fields},
                "parameters": [{key: row[key] for key in parameter_fields} for row in result["parameters"]],
            }
        except (KeyError, TypeError, AttributeError):
            raise problem() from None
        return {"language": result["language"], "source_version": version["version"], "seed": seed}

    async def create_org_type(self, *, payload, key, **binding):
        if not isinstance(key, UUID) or not key.int:
            raise problem(422, "validation_error")
        try:
            body = OrganizationWorkTypeCreateRequest.model_validate(payload)
        except ValueError:
            raise problem(422, "validation_error") from None
        session, context = await self.context(**binding)
        result = await self.entry.api.construction._request(
            "POST", ORG_TYPES_PATH, session=session, idempotency_key=str(key),
            json_body=body.model_dump(mode="json"),
        )
        try:
            envelope = OrganizationWorkTypeEnvelope[OrganizationWorkTypeCreatedData].model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            receipt = envelope.data
            if (
                envelope.meta != {} or not receipt.work_type_id.int or not receipt.version_id.int
                or any(type(result.data[key]) is not int for key in ("version", "work_type_row_version", "version_row_version"))
            ):
                raise ValueError("Organization draft creation receipt differs.")
        except (TypeError, ValueError, AttributeError, KeyError):
            raise problem() from None
        return {**context, **receipt.model_dump(mode="json")}

    async def create_org_revision(self, *, work_type_id, base_version_id, base_version,
                                  expected_work_type_row_version, key, **binding):
        if any(not isinstance(v, UUID) or not v.int for v in (work_type_id, base_version_id, key)):
            raise problem(422, "validation_error")
        if type(base_version) is not int or base_version < 1:
            raise problem(422, "validation_error")
        body = OrganizationWorkTypeRevisionRequest(
            base_version_id=base_version_id, expected_work_type_row_version=expected_work_type_row_version,
        )
        session, context = await self.context(**binding)
        result = await self.entry.api.construction._request(
            "POST", f"{ORG_TYPES_PATH}/{work_type_id}/drafts",
            session=session, idempotency_key=str(key), json_body=body.model_dump(mode="json"),
        )
        try:
            envelope = OrganizationWorkTypeEnvelope[OrganizationWorkTypeRevisionData].model_validate_json(
                json.dumps({"data": result.data, "meta": result.meta, "request_id": result.request_id})
            )
            receipt = envelope.data
            if (
                envelope.meta or result.data.get("status") != "DRAFT"
                or (receipt.work_type_id, receipt.base_version_id) != (work_type_id, base_version_id)
                or not receipt.version_id.int or receipt.version_id in (work_type_id, base_version_id)
                or receipt.version <= base_version or receipt.work_type_row_version != expected_work_type_row_version
                or type(result.data.get("version_row_version")) is not int
            ):
                raise ValueError("Revision receipt differs.")
        except (TypeError, ValueError, AttributeError):
            raise problem() from None
        return {**context, **receipt.model_dump(mode="json")}

    async def publish_org_type(self, *, work_type_id, version_id, version, expected_row_version, key, **binding):
        if any(not isinstance(v, UUID) or not v.int for v in (work_type_id, version_id, key)):
            raise problem(422, "validation_error")
        if type(version) is not int or version < 1:
            raise problem(422, "validation_error")
        body = OrganizationWorkTypePublicationRequest(expected_row_version=expected_row_version)
        session, context = await self.context(**binding)
        result = await self.entry.api.construction._request(
            "POST", f"{ORG_TYPES_PATH}/{work_type_id}/drafts/{version_id}/publish",
            session=session, idempotency_key=str(key), json_body=body.model_dump(mode="json"),
        )
        try:
            envelope = OrganizationWorkTypeEnvelope[OrganizationWorkTypePublicationData].model_validate_json(
                json.dumps({"data": result.data, "meta": result.meta, "request_id": result.request_id})
            )
            receipt = envelope.data
            if (
                envelope.meta or result.data.get("status") != "PUBLISHED"
                or (receipt.work_type_id, receipt.version_id) != (work_type_id, version_id)
                or receipt.version != version or receipt.row_version != expected_row_version + 1
            ):
                raise ValueError("Publication receipt differs.")
        except (TypeError, ValueError, AttributeError):
            raise problem() from None
        return {**context, **receipt.model_dump(mode="json")}

    async def save_org_parameter(self, *, work_type_id, version_id, parameter_id,
                                 expected_row_version, definition, key, **binding):
        identities = (work_type_id, version_id, key) + (() if parameter_id is None else (parameter_id,))
        if any(not isinstance(value, UUID) or not value.int for value in identities):
            raise problem(422, "validation_error")
        try:
            body = OrganizationWorkTypeParameterWriteRequest(
                expected_row_version=expected_row_version, definition=definition,
            )
        except ValueError:
            raise problem(422, "validation_error") from None
        session, context = await self.context(**binding)
        path = f"{ORG_TYPES_PATH}/{work_type_id}/drafts/{version_id}/parameters"
        creating = parameter_id is None
        result = await self.entry.api.construction._request(
            "POST" if creating else "PUT", path if creating else f"{path}/{parameter_id}",
            session=session, idempotency_key=str(key), json_body=body.model_dump(mode="json"),
        )
        try:
            envelope = OrganizationWorkTypeEnvelope[OrganizationWorkTypeParameterWriteData].model_validate_json(
                json.dumps({"data": result.data, "meta": result.meta, "request_id": result.request_id},
                           allow_nan=False)
            )
            receipt = envelope.data
            if (
                envelope.meta or receipt.work_type_id != work_type_id or receipt.version_id != version_id
                or receipt.created != creating or (creating and not receipt.changed)
                or not receipt.parameter.id.int or (not creating and receipt.parameter.id != parameter_id)
                or receipt.row_version != expected_row_version + int(receipt.changed)
                or hash_request_payload(receipt.parameter.model_dump(mode="json", exclude={"id"}))
                != hash_request_payload(body.definition.model_dump(mode="json"))
            ):
                raise ValueError("Parameter receipt differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, **receipt.model_dump(mode="json")}

    async def edit_org_definition(self, *, work_type_id, current, fields, key, **binding):
        if (
            any(not isinstance(value, UUID) or not value.int for value in (work_type_id, key))
            or not isinstance(fields, dict) or not fields or not fields.keys() <= set(WorkTypeVersionDefinition.model_fields)
        ):
            raise problem(422, "validation_error")
        try:
            before = OrganizationWorkTypeDraftVersionState.model_validate_json(json.dumps(current, allow_nan=False))
            if not before.id.int:
                raise ValueError("Draft UUID is required.")
            body = OrganizationWorkTypeDefinitionPatchRequest(expected_row_version=before.row_version, **fields)
            expected = before.model_dump(mode="json") | fields
            desired = OrganizationWorkTypeDraftVersionState.model_validate_json(json.dumps(expected, allow_nan=False))
            changed = hash_request_payload(before.model_dump(mode="json")) != hash_request_payload(desired.model_dump(mode="json"))
        except (TypeError, ValueError):
            raise problem(422, "validation_error") from None
        session, context = await self.context(**binding)
        result = await self.entry.api.construction._request(
            "PATCH", f"{ORG_TYPES_PATH}/{work_type_id}/drafts/{before.id}",
            session=session, idempotency_key=str(key), json_body=body.model_dump(mode="json", exclude_unset=True),
        )
        try:
            envelope = OrganizationWorkTypeEnvelope[OrganizationWorkTypeDefinitionEditData].model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            receipt = envelope.data
            expected = desired.model_copy(update={"row_version": before.row_version + int(changed)})
            if (
                envelope.meta != {} or receipt.work_type_id != work_type_id
                or result.data["changed"] is not changed
                or hash_request_payload(receipt.version.model_dump(mode="json")) != hash_request_payload(expected.model_dump(mode="json"))
            ):
                raise ValueError("Organization draft edit receipt differs.")
        except (TypeError, ValueError, AttributeError, KeyError):
            raise problem() from None
        return {**context, "version": receipt.version.model_dump(mode="json"), "changed": changed}

    async def read_localized(self, path, *, session, params):
        try:
            result = await self.entry.api.construction._request(
                "GET", path, session=session, params={**params, "include_translations": "true"},
            )
            return result, False
        except ConstructionApiClientError as error:
            if (error.status_code, error.code) != (503, "TRANSLATION_UNAVAILABLE"):
                raise
        return await self.entry.api.construction._request(
            "GET", path, session=session, params=params,
        ), True

    @staticmethod
    def display_name(item, label):
        if (
            label.item_id != item.id or label.source_version != item.row_version
            or label.source_language != item.source_language or not label.display_text.strip()
        ):
            raise ValueError("Work translation context differs.")
        return label.display_text

    async def list_items(self, *, cursor=None, **binding):
        session, context = await self.context(**binding)
        after = decode_cursor(cursor, actor=session)
        params = {"limit": PAGE_SIZE}
        if cursor is not None:
            params["cursor"] = cursor
        result, original = await self.read_localized(PATH, session=session, params=params)
        try:
            page = WorkItemListEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            ids = [item.id for item in page.data]
            following = page.meta.pagination.next_cursor
            if (
                len(ids) > PAGE_SIZE or ids != sorted(set(ids))
                or after is not None and ids and ids[0] <= after
                or following is not None and (
                    len(ids) != PAGE_SIZE or following != encode_cursor(ids[-1], actor=session)
                )
            ):
                raise ValueError("Work catalog page differs.")
            if original:
                if isinstance(page.meta, WorkItemLocalizedListMeta):
                    raise ValueError("Original-name response differs.")
                labels = [item.name for item in page.data]
            else:
                if not isinstance(page.meta, WorkItemLocalizedListMeta):
                    raise ValueError("Localized work catalog is missing.")
                names = page.meta.translations
                if names.target_language != context["language"]:
                    raise problem(409, "LANGUAGE_CONTEXT_CHANGED")
                if len(names.names) != len(page.data):
                    raise ValueError("Work catalog translations differ.")
                labels = [self.display_name(item, label) for item, label in zip(page.data, names.names)]
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {
            **context, "original": original, "next_cursor": following,
            "items": [{"id": str(item.id), "name": label} for item, label in zip(page.data, labels)],
        }

    async def read_work_item_label(self, *, item_id, session, context):
        if not isinstance(item_id, UUID) or not item_id.int:
            raise ValueError("An exact work item UUID is required.")
        result, original = await self.read_localized(PATH + "/" + str(item_id), session=session, params={})
        try:
            envelope = WorkItemReadEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            item = envelope.data
            if item.id != item_id:
                raise ValueError("Work item identity differs.")
            name = item.name
            if original:
                if envelope.meta:
                    raise ValueError("Original work item response differs.")
            else:
                if set(envelope.meta) != {"translations"} or set(envelope.meta["translations"]) != {"name"}:
                    raise ValueError("Work item translation is missing.")
                translated = dict(envelope.meta["translations"]["name"])
                if translated.pop("target_language") != context["language"]:
                    raise problem(409, "LANGUAGE_CONTEXT_CHANGED")
                label = WorkItemTranslatedNameData.model_validate({**translated, "item_id": item.id})
                name = self.display_name(item, label)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise problem() from None

        return item, name, original

    async def read_item_unit(self, item, context, **binding):
        units = await self.catalog_units(context, **binding)
        unit = next((unit for unit in units if unit["code"] == item.unit_code), None)
        if unit is None:
            raise problem()
        return unit_text(unit)

    async def get_item(self, *, item_id, **binding):
        session, context = await self.context(**binding)
        item, name, original = await self.read_work_item_label(item_id=item_id, session=session, context=context)
        unit = await self.read_item_unit(item, context, **binding)
        return {
            **context, "name": name, "active": item.active, "unit": unit,
            "original": original, "item": item.model_dump(mode="json"),
        }

    async def list_books(self, *, cursor=None, active_only=False, **binding):
        session, context = await self.context(**binding)
        try:
            after = cursor_position(session, cursor)
        except ValueError:
            raise problem(422, "validation_error") from None
        params = {"limit": PAGE_SIZE}
        if cursor is not None:
            params["cursor"] = cursor
        result = await self.entry.api.construction._request(
            "GET", PRICE_BOOK_PATH, session=session, params=params,
        )
        try:
            page = PriceBookListEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            ids = [item.id for item in page.data]
            following = page.meta.pagination.next_cursor
            if (
                len(ids) > PAGE_SIZE or any(not book_id.int for book_id in ids)
                or ids != sorted(set(ids))
                or after is not None and ids and ids[0] <= after
                or following is not None and (
                    len(ids) != PAGE_SIZE or following != cursor_for(session, ids[-1])
                )
            ):
                raise ValueError("Price book page differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {
            **context, "next_cursor": following,
            "items": [
                {"id": str(item.id), "name": item.name, "currency": item.currency}
                for item in page.data if not active_only or item.active
            ],
        }

    async def get_book(self, *, book_id, **binding):
        if not isinstance(book_id, UUID) or not book_id.int:
            raise ValueError("An exact price book UUID is required.")
        session, context = await self.context(**binding)
        result = await self.entry.api.construction._request(
            "GET", PRICE_BOOK_PATH + "/" + str(book_id), session=session,
            params={"include_geography": "true"},
        )
        try:
            envelope = PriceBookEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            if set(envelope.meta) != {"geography"} or envelope.data.id != book_id:
                raise ValueError("Price book context differs.")
            geography = envelope.meta["geography"]
            if geography is not None:
                geography = PriceBookGeography.model_validate_json(json.dumps(geography, allow_nan=False))
                if not geography.matches(envelope.data):
                    raise ValueError("Price book geography differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {
            **context, "item": envelope.data.model_dump(mode="json"),
            "geography": geography.model_dump(mode="json") if geography is not None else None,
        }

    @staticmethod
    def work_price_path(book_id):
        if not isinstance(book_id, UUID) or not book_id.int:
            raise ValueError("An exact price book UUID is required.")
        return f"{PRICE_BOOK_PATH}/{book_id}/work-prices"

    @staticmethod
    def validate_work_price(item, book_id):
        if (
            item.price_book_id != book_id or not item.id.int or not item.organization_work_item_id.int
            or re.fullmatch(r"[A-Z]{3}", item.currency) is None
        ):
            raise ValueError("Work price identity differs.")

    async def list_work_prices(self, *, book_id, cursor=None, **binding):
        path = self.work_price_path(book_id)
        session, context = await self.context(**binding)
        try:
            after = work_price_cursor_position(session, book_id, cursor)
        except ValueError:
            raise problem(422, "validation_error") from None
        params = {"limit": PAGE_SIZE}
        if cursor is not None:
            params["cursor"] = cursor
        result = await self.entry.api.construction._request("GET", path, session=session, params=params)
        try:
            page = WorkPriceListEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            ids = [item.id for item in page.data]
            following = page.meta.pagination.next_cursor
            if (
                len(ids) > PAGE_SIZE or ids != sorted(set(ids))
                or len({item.organization_work_item_id for item in page.data}) != len(ids)
                or len({item.currency for item in page.data}) > 1
                or after is not None and ids and ids[0] <= after
                or following is not None and (
                    len(ids) != PAGE_SIZE or following != work_price_cursor_for(session, book_id, ids[-1])
                )
            ):
                raise ValueError("Work price page differs.")
            for item in page.data:
                self.validate_work_price(item, book_id)
        except (ValueError, TypeError, AttributeError):
            raise problem() from None

        items, original = [], False
        for price in page.data:
            _, name, source = await self.read_work_item_label(
                item_id=price.organization_work_item_id, session=session, context=context,
            )
            items.append({"id": str(price.id), "name": name, "price": price.base_sell_price, "currency": price.currency})
            original = original or source
        return {**context, "items": items, "next_cursor": following, "original": original}

    async def get_work_price(self, *, book_id, price_id, **binding):
        if not isinstance(price_id, UUID) or not price_id.int:
            raise ValueError("An exact work price UUID is required.")
        path = self.work_price_path(book_id) + "/" + str(price_id)
        session, context = await self.context(**binding)
        with_cost = True
        try:
            result = await self.entry.api.construction._request(
                "GET", path, session=session, params={"include_cost": "true"},
            )
        except ConstructionApiClientError as error:
            if (error.status_code, error.code) != (403, "forbidden"):
                raise
            with_cost = False
            result = await self.entry.api.construction._request("GET", path, session=session)
        try:
            envelope = WorkPriceEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            item = envelope.data
            self.validate_work_price(item, book_id)
            if item.id != price_id or set(envelope.meta) != ({"cost"} if with_cost else set()):
                raise ValueError("Work price details differ.")
            cost = WorkPriceCostDetails.model_validate(envelope.meta["cost"]) if with_cost else None
        except (ValueError, TypeError, AttributeError):
            raise problem() from None

        work, name, original = await self.read_work_item_label(
            item_id=item.organization_work_item_id, session=session, context=context,
        )
        unit = await self.read_item_unit(work, context, **binding)
        return {
            **context, "item": item.model_dump(mode="json"), "name": name, "unit": unit, "original": original,
            "cost": cost.model_dump() if cost is not None else None,
        }

    async def write_work_price(self, *, request, **binding):
        if not isinstance(request, dict) or set(request) != {"book_id", "item_id", "work_item_id", "body", "key"}:
            raise ValueError("Invalid fixed price request.")
        book_id = UUID(request["book_id"])
        work_id = UUID(request["work_item_id"])
        price_id = UUID(request["item_id"]) if request["item_id"] is not None else None
        key = request["key"]
        path = self.work_price_path(book_id)
        if not work_id.int or price_id is not None and not price_id.int or not isinstance(key, str) or not key.strip() or len(key) > 255:
            raise ValueError("Invalid fixed price identity.")
        payload = request["body"]
        model = payload.get("pricing_model")
        cost_plus = model == "COST_PLUS"
        editing_cost = "internal_cost_unit" in payload or model == "FIXED_SELL_PRICE"
        if price_id is None:
            schema = WorkCostPlusCreateRequest if cost_plus else WorkPriceCreateRequest
            method = "POST"
        else:
            if cost_plus:
                schema = WorkCostPlusUpdateRequest
            elif model == "FIXED_SELL_PRICE":
                schema = WorkFixedPriceUpdateRequest
            else:
                schema = WorkCostUpdateRequest if editing_cost else WorkPriceUpdateRequest
            method = "PATCH"
            path += "/" + str(price_id)
        body = schema.model_validate(payload).model_dump(mode="json", exclude_unset=True)
        if price_id is None and body["organization_work_item_id"] != str(work_id):
            raise ValueError("Invalid work selection.")
        if body.get("expected_currency") is None:
            raise ValueError("The reviewed currency is required.")
        sale = None
        if cost_plus:
            sale = cost_plus_sale(body["internal_cost_unit"], body["markup_percent"])
        elif "base_sell_price" in body:
            sale = Decimal(body["base_sell_price"])

        session, context = await self.context(**binding)
        if not context["can_edit"] or editing_cost and not context["can_edit_cost"]:
            raise problem(403, "permission_required")
        result = await self.entry.api.construction._request(
            method, path, session=session, json_body=body, idempotency_key=key,
        )
        try:
            envelope = WorkPriceWriteEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            item = envelope.data
            self.validate_work_price(item, book_id)
            if (
                envelope.meta or item.organization_work_item_id != work_id
                or item.currency != body["expected_currency"]
                or sale is not None and Decimal(item.base_sell_price) != sale
                or price_id is None and (not item.changed or item.row_version != 1)
                or price_id is not None and (
                    item.id != price_id or item.row_version != body["expected_row_version"] + int(item.changed)
                )
            ):
                raise ValueError("Fixed price confirmation differs.")
        except (ValueError, TypeError, AttributeError, DecimalException):
            raise problem() from None
        return {**context, "changed": item.changed}

    async def book_place_options(self, *, kind, country_id=None, query=None, page=0, **binding):
        if (
            kind not in ("countries", "cities") or type(page) is not int or page < 0
            or (kind == "countries" and country_id is not None)
            or (kind == "cities" and (not isinstance(country_id, UUID) or not country_id.int))
        ):
            raise ValueError("Invalid price book place selector.")
        session, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        params = {"place_catalog": kind, "page": page, "limit": PAGE_SIZE}
        if country_id is not None:
            params["country_id"] = str(country_id)
        if query is not None:
            params["q"] = query
        result = await self.entry.api.construction._request(
            "GET", PRICE_BOOK_PATH, session=session, params=params,
        )
        try:
            envelope = PriceBookListEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            if not isinstance(envelope.meta, PriceBookPlacePageMeta):
                raise ValueError("Price book place options are missing.")
            options = envelope.meta.place_options
            if (
                options.kind != kind or options.country_id != country_id
                or len(options.items) > PAGE_SIZE or len({item.id for item in options.items}) != len(options.items)
                or options.next_page is not None and (options.next_page != page + 1 or len(options.items) != PAGE_SIZE)
            ):
                raise ValueError("Price book place context differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, **options.model_dump(mode="json")}

    async def currency_options(self, **binding):
        _, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        catalog = await ConstructionCurrencyBotApi(self.entry).catalog(**binding)
        if any(catalog[key] != context[key] for key in ("actor_user_id", "language")):
            raise problem(409, "LANGUAGE_CONTEXT_CHANGED")
        return {**context, "currencies": catalog["item"]["currencies"]}

    async def create_book(self, *, request, **binding):
        if not isinstance(request, dict) or set(request) != {"item_id", "body", "key"} or request["item_id"] is not None:
            raise ValueError("Invalid price book creation.")
        key = request["key"]
        if not isinstance(key, str) or not 1 <= len(key) <= 255 or not key.strip():
            raise ValueError("Invalid price book creation key.")
        body = PriceBookCreate.model_validate(request["body"]).model_dump(mode="json")
        session, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        result = await self.entry.api.construction._request(
            "POST", PRICE_BOOK_PATH, session=session, json_body=body, idempotency_key=key,
        )
        try:
            envelope = PriceBookWriteEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            saved = envelope.data
            values = saved.model_dump(mode="json")
            if (
                envelope.meta or not saved.id.int or not saved.changed or saved.row_version != 1
                or any(values[field] != value for field, value in body.items())
            ):
                raise ValueError("Price book creation confirmation differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "changed": True}

    async def update_book(self, *, request, **binding):
        if not isinstance(request, dict) or set(request) != {"item_id", "body", "key"}:
            raise ValueError("Invalid price book update.")
        book_id = UUID(request["item_id"])
        key = request["key"]
        if str(book_id) != request["item_id"] or not book_id.int or not isinstance(key, str) or not 1 <= len(key) <= 255:
            raise ValueError("Invalid price book update identity.")
        body = PriceBookPatch.model_validate(request["body"]).model_dump(mode="json", exclude_unset=True)
        version = body["expected_row_version"]
        fields = {field: value for field, value in body.items() if field != "expected_row_version"}
        scope_fields = {"country_id", "region_name", "city_id"}
        if fields.keys() != scope_fields and (
            set(fields) not in ({"name"}, {"active"}, {"currency"}, {"valid_from", "valid_until"})
            or None in fields.values()
        ):
            raise ValueError("Invalid editable price book fields.")

        session, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        result = await self.entry.api.construction._request(
            "PATCH", PRICE_BOOK_PATH + "/" + str(book_id), session=session, json_body=body, idempotency_key=key,
        )
        try:
            envelope = PriceBookWriteEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            saved = envelope.data
            values = saved.model_dump(mode="json")
            if (
                envelope.meta or saved.id != book_id or saved.row_version != version + int(saved.changed)
                or any(values[field] != value for field, value in fields.items())
            ):
                raise ValueError("Price book write confirmation differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "changed": saved.changed}

    async def update_item(self, *, request, **binding):
        if not isinstance(request, dict) or set(request) != {"item_id", "body", "key"}:
            raise ValueError("Invalid work item update.")
        item_id = UUID(request["item_id"])
        key = request["key"]
        if str(item_id) != request["item_id"] or not isinstance(key, str) or not 1 <= len(key) <= 255:
            raise ValueError("Invalid work item update identity.")
        body = WorkItemPatchRequest.model_validate(request["body"]).model_dump(exclude_unset=True)
        fields = {name: value for name, value in body.items() if name != "expected_row_version"}
        if len(fields) != 1 or not fields.keys() <= {"name", "active", "unit_code", "work_phase_code"}:
            raise ValueError("An exact editable work field is required.")

        session, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        result = await self.entry.api.construction._request(
            "PATCH", PATH + "/" + str(item_id), session=session, json_body=body, idempotency_key=key,
        )
        try:
            envelope = WorkItemWriteEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            saved = envelope.data
            if (
                envelope.meta or saved.id != item_id
                or saved.row_version != body["expected_row_version"] + int(saved.changed)
                or any(getattr(saved, name) != value for name, value in fields.items())
            ):
                raise ValueError("Work item write confirmation differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "changed": saved.changed}

    async def catalog_units(self, context, **binding):
        catalog = await ConstructionUnitCatalogBotApi(self.entry).read(**binding)
        if catalog["language"] != context["language"] or catalog["actor_user_id"] != context["actor_user_id"]:
            raise problem(409, "LANGUAGE_CONTEXT_CHANGED")
        return catalog["item"]["units"]

    async def unit_options(self, **binding):
        _, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        units = await self.catalog_units(context, **binding)
        return {**context, "options": [(unit["code"], unit_text(unit)) for unit in units]}

    async def creation_options(self, **binding):
        _, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        languages = await self.read(**binding)
        if any(languages[key] != context[key] for key in ("actor_user_id", "language")):
            raise problem(409, "LANGUAGE_CONTEXT_CHANGED")
        units = await self.catalog_units(context, **binding)
        return {
            **context,
            "options": {
                "source_language": [
                    (option["code"], option["native_name"] or option["label"])
                    for option in languages["item"]["languages"]
                ],
                "unit_code": [(unit["code"], unit_text(unit)) for unit in units],
            },
        }

    async def create_item(self, *, request, **binding):
        if not isinstance(request, dict) or set(request) != {"item_id", "body", "key"} or request["item_id"] is not None:
            raise ValueError("Invalid work item creation.")
        key = request["key"]
        if not isinstance(key, str) or not 1 <= len(key) <= 255 or not key.strip():
            raise ValueError("Invalid work item creation key.")
        body = WorkItemDefinition.model_validate(request["body"]).model_dump()
        session, context = await self.context(**binding)
        if not context["can_edit"]:
            raise problem(403, "permission_required")
        result = await self.entry.api.construction._request(
            "POST", PATH, session=session, json_body=body, idempotency_key=key,
        )
        try:
            envelope = WorkItemWriteEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            saved = envelope.data
            if (
                envelope.meta or not saved.id.int or saved.row_version != 1
                or not saved.changed or any(getattr(saved, name) != value for name, value in body.items())
            ):
                raise ValueError("Work item creation confirmation differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "changed": True}

# CON_039_TELEGRAM_QUESTION_BINDING_V1

# CON_039F_TELEGRAM_MASTER_PREFERENCES_V1
