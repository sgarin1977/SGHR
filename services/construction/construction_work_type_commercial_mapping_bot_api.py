"""Scoped Telegram reads and idempotent creation of base commercial mappings."""
import asyncio
import json
from uuid import UUID

from api.routes.construction_work_type_commercial_mappings import (
    CommercialMappingCreatedData, CommercialMappingCreateRequest,
    CommercialMappingListEnvelope, CommercialMappingPatchRequest, CommercialMappingReadData,
    CommercialMappingUpdatedData,
)
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_language_bot_api import problem
from services.construction.construction_work_catalog_bot_api import PAGE_SIZE, WorkCatalogBotApi

PATH = "construction/settings/work-type-commercial-mappings"


MAPPING_FIELDS = set(CommercialMappingReadData.model_fields) - {"id", "row_version"}


def prepare_mapping_patch(original, fields):
    before = CommercialMappingReadData.model_validate_json(json.dumps({
        name: original[name] for name in CommercialMappingReadData.model_fields
    }, allow_nan=False))
    patch = CommercialMappingPatchRequest.model_validate({
        "expected_row_version": before.row_version, **fields,
    }).model_dump(mode="json", exclude_unset=True)
    current = before.model_dump(mode="json", include=MAPPING_FIELDS)
    changed_fields = {name: value for name, value in patch.items() if name != "expected_row_version"}
    desired = CommercialMappingCreateRequest.model_validate(current | changed_fields).model_dump(mode="json")
    return patch, desired, desired != current


class CommercialMappingBotApi(WorkCatalogBotApi):
    async def mapping_context(self, **binding):
        session, context = await self.context(**binding)
        if context["can_edit"] is not True:
            raise problem(403, "forbidden")
        return session, context

    async def target_name(self, *, item_id, session, context):
        try:
            _, name, _ = await self.read_work_item_label(item_id=item_id, session=session, context=context)
        except ConstructionApiClientError as error:
            if error.status_code != 404:
                raise
            return None
        return name

    async def list_mappings(self, *, source, version_id, after_id=None, **binding):
        session, context = await self.mapping_context(**binding)
        params = {"work_type_source": source, "work_type_version_id": str(version_id), "limit": PAGE_SIZE}
        if after_id is not None:
            params["after_id"] = str(after_id)
        result = await self.entry.api.construction._request("GET", PATH, session=session, params=params)
        try:
            page = CommercialMappingListEnvelope.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }, allow_nan=False))
            ids = [item.id for item in page.data]
            following = page.meta["pagination"]["next_after_id"]
            if (
                set(page.meta) != {"pagination"} or set(page.meta["pagination"]) != {"next_after_id"}
                or len(ids) > PAGE_SIZE or ids != sorted(set(ids))
                or after_id is not None and ids and ids[0] <= after_id
                or following is not None and (len(ids) != PAGE_SIZE or following != str(ids[-1]))
                or any(
                    item.work_type_source != source or item.work_type_version_id != version_id
                    or type(raw.get("row_version")) is not int
                    for item, raw in zip(page.data, result.data, strict=True)
                )
            ):
                raise ValueError("Commercial mapping page differs.")
        except (ValueError, TypeError, KeyError, AttributeError):
            raise problem() from None
        targets = dict.fromkeys(item.organization_work_item_id for item in page.data)
        names = await asyncio.gather(*(
            self.target_name(item_id=identity, session=session, context=context) for identity in targets
        ))
        labels = dict(zip(targets, names))
        items = [
            {**item.model_dump(mode="json"), "target_name": labels[item.organization_work_item_id]}
            for item in page.data
        ]
        return {**context, "items": items, "next_after_id": following}

    async def read_mapping(self, *, mapping_id, source, version_id, **binding):
        session, context = await self.mapping_context(**binding)
        result = await self.entry.api.construction._request("GET", f"{PATH}/{mapping_id}", session=session)
        try:
            item = CommercialMappingReadData.model_validate_json(json.dumps(result.data, allow_nan=False))
            if (
                result.meta != {} or type(result.data.get("row_version")) is not int
                or item.id != mapping_id or item.work_type_source != source or item.work_type_version_id != version_id
            ):
                raise ValueError("Commercial mapping context differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        target = await self.target_name(item_id=item.organization_work_item_id, session=session, context=context)
        return {**context, "item": {**item.model_dump(mode="json"), "target_name": target}}

    async def select_target(self, *, item_id, **binding):
        session, context = await self.mapping_context(**binding)
        item, name, _ = await self.read_work_item_label(item_id=item_id, session=session, context=context)
        if not item.active:
            raise problem(422, "validation_error")
        return {**context, "name": name}

    async def update_mapping(self, *, request, **binding):
        original = request["before"]
        mapping_id = UUID(original["id"])
        fields = {key: value for key, value in request["body"].items() if key != "expected_row_version"}
        body, desired, changed = prepare_mapping_patch(original, fields)
        if body != request["body"]:
            raise ValueError("Prepared mapping patch differs.")
        session, context = await self.mapping_context(**binding)
        result = await self.entry.api.construction._request(
            "PATCH", f"{PATH}/{mapping_id}", session=session,
            json_body=body, idempotency_key=request["key"],
        )
        try:
            item = CommercialMappingUpdatedData.model_validate_json(json.dumps(result.data, allow_nan=False))
            if (
                result.meta != {} or item.id != mapping_id or item.changed is not changed
                or type(result.data.get("row_version")) is not int
                or item.row_version != original["row_version"] + int(changed)
                or item.model_dump(mode="json", include=MAPPING_FIELDS) != desired
            ):
                raise ValueError("Commercial mapping update receipt differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "item": item.model_dump(mode="json")}

    async def create_mapping(self, *, request, **binding):
        body = CommercialMappingCreateRequest.model_validate(request["body"]).model_dump(mode="json")
        session, context = await self.mapping_context(**binding)
        result = await self.entry.api.construction._request(
            "POST", PATH, session=session, json_body=body, idempotency_key=request["key"],
        )
        try:
            item = CommercialMappingCreatedData.model_validate_json(json.dumps(result.data, allow_nan=False))
            if (
                result.meta != {} or type(result.data.get("row_version")) is not int or not item.id.int
                or item.model_dump(mode="json", exclude={"id", "row_version"}) != body
            ):
                raise ValueError("Commercial mapping creation receipt differs.")
        except (ValueError, TypeError, AttributeError):
            raise problem() from None
        return {**context, "item": item.model_dump(mode="json")}

# CON_039H_TELEGRAM_BASE_MAPPINGS_V1

# CON_039H_TELEGRAM_BASE_MAPPING_EDITS_V1
