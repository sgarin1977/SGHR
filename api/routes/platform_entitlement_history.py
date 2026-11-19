"""Privileged Platform entitlement history with scoped continuation."""
# CON_B018_ENTITLEMENT_HISTORY_HTTP_V1
import base64
import json
import re
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field,
    StrictInt, StrictStr, model_validator,
)

from api.auth import (
    get_current_actor, require_super_admin_actor, require_admin_api_rate_limit,
)
from api.dependencies import get_api_session
from api.errors import ApiHttpError
from api.responses import success_envelope
from api.routes.platform_module_entitlements import ModuleCode
from services.api_identity import ApiIdentityAccessError
from services.platform_entitlement_history import (
    AFTER_FIELDS, BEFORE_FIELDS, EVENT_TYPES, BOOTSTRAP_EVENT,
    EntitlementHistoryItem, EntitlementHistoryPage,
    EntitlementHistoryValidationError, EntitlementHistoryUnavailable,
    build_platform_entitlement_history_service, recorded_value,
)
from services.platform_subscription_admin import SubscriptionAdminDenied

MAX_CURSOR_LENGTH = 1024
CURSOR_KIND = "platform.entitlement_history"
RecordedValue = StrictStr | StrictInt | None


def private_headers():
    return {"Cache-Control": "private, no-store", "Pragma": "no-cache"}


def http_error(status, code, message):
    return ApiHttpError(
        status_code=status, code=code, message=message,
        headers=private_headers(),
    )


def canonical_json(value):
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("ascii")


def base64url(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def cursor_context(
    after_id, *, actor, module_code, tenant_id, entitlement_id,
):
    if (
        any(not isinstance(value, UUID) for value in (
            after_id, actor.user_id, actor.tenant_id, tenant_id,
        ))
        or entitlement_id is not None and not isinstance(entitlement_id, UUID)
        or module_code != "CONSTRUCTION"
    ):
        raise ValueError("A canonical history continuation context is required.")
    return {
        "v": 1,
        "kind": CURSOR_KIND,
        "viewer_user_id": str(actor.user_id),
        "viewer_session_tenant_id": str(actor.tenant_id),
        "tenant_id": str(tenant_id),
        "module_code": module_code,
        "entitlement_id": (
            str(entitlement_id) if entitlement_id is not None else None
        ),
        "after_id": str(after_id),
    }


def encode_cursor(after_id, **context):
    if after_id is None:
        return None
    value = base64url(canonical_json(cursor_context(after_id, **context)))
    if len(value) > MAX_CURSOR_LENGTH:
        raise ValueError("History continuation is too long.")
    return value


def decode_cursor(value, **context):
    if value is None:
        return None
    try:
        if (
            type(value) is not str or not 1 <= len(value) <= MAX_CURSOR_LENGTH
            or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None
        ):
            raise ValueError
        raw = base64.b64decode(
            (value + "=" * (-len(value) % 4)).encode("ascii"),
            altchars=b"-_", validate=True,
        )
        if base64url(raw) != value:
            raise ValueError
        record = json.loads(raw.decode("ascii"))
        if (
            type(record) is not dict
            or type(record.get("v")) is not int or record["v"] != 1
            or type(record.get("after_id")) is not str
        ):
            raise ValueError
        after_id = UUID(record["after_id"])
        expected = cursor_context(after_id, **context)
        if record != expected or canonical_json(expected) != raw:
            raise ValueError
        return after_id
    except Exception:
        raise EntitlementHistoryValidationError("History cursor is invalid.") from None


class EntitlementHistoryData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    tenant_id: UUID
    entitlement_id: UUID
    module_code: Literal["CONSTRUCTION"]
    module_id: UUID | None
    actor_user_id: UUID | None
    occurred_at: AwareDatetime
    event_type: StrictStr = Field(min_length=1, max_length=120)
    origin: StrictStr | None = Field(max_length=32)
    reason: StrictStr | None = Field(max_length=4000)
    recorded_before: dict[str, RecordedValue]
    recorded_after: dict[str, RecordedValue]

    @model_validator(mode="after")
    def recorded_fields_only(self):
        if self.event_type not in (*EVENT_TYPES, BOOTSTRAP_EVENT):
            raise ValueError("History event type differs.")
        if not set(self.recorded_before) <= set(BEFORE_FIELDS.values()):
            raise ValueError("Unsupported recorded previous field.")
        if not set(self.recorded_after) <= set(AFTER_FIELDS):
            raise ValueError("Unsupported recorded current field.")
        for values in (self.recorded_before, self.recorded_after):
            for name, value in values.items():
                recorded_value(name, value)
        if self.reason is not None and not self.reason.strip():
            raise ValueError("Recorded reason is invalid.")
        return self


class EntitlementHistoryPagination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_cursor: StrictStr | None = Field(max_length=MAX_CURSOR_LENGTH)


class EntitlementHistoryMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    module_code: Literal["CONSTRUCTION"]
    module_id: UUID
    entitlement_id: UUID | None
    pagination: EntitlementHistoryPagination


class EntitlementHistoryEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: list[EntitlementHistoryData]
    meta: EntitlementHistoryMeta
    request_id: StrictStr = Field(min_length=1)


async def get_entitlement_history_reader(
    session=Depends(get_api_session),
    _actor=Depends(require_super_admin_actor),
):
    try:
        reader = build_platform_entitlement_history_service(session)
        if not session.in_transaction():
            await session.begin()
        return reader
    except ValueError:
        raise http_error(
            503, "service_unavailable", "Entitlement history is unavailable.",
        ) from None


def public_page(
    page, *, actor, module_code, tenant_id, entitlement_id, limit, after_id,
):
    if (
        type(page) is not EntitlementHistoryPage
        or page.tenant_id != tenant_id
        or page.user_id != actor.user_id
        or page.module_code != module_code
        or not isinstance(page.module_id, UUID)
        or page.entitlement_id != entitlement_id
        or type(page.items) is not tuple or len(page.items) > limit
        or page.next_after_id is not None and not isinstance(page.next_after_id, UUID)
    ):
        raise ValueError("History page context differs.")
    data = []
    seen = set()
    previous_key = None
    for item in page.items:
        if (
            type(item) is not EntitlementHistoryItem
            or any(not isinstance(value, UUID) for value in (
                item.id, item.tenant_id, item.entitlement_id,
            ))
            or item.tenant_id != tenant_id
            or item.module_code != module_code
            or entitlement_id is not None and item.entitlement_id != entitlement_id
            or item.actor_user_id is not None and not isinstance(item.actor_user_id, UUID)
            or item.event_type == BOOTSTRAP_EVENT and item.module_id is not None
            or item.event_type != BOOTSTRAP_EVENT and item.module_id != page.module_id
            or item.id in seen or item.id == after_id
        ):
            raise ValueError("History item context differs.")
        selected = EntitlementHistoryData.model_validate(asdict(item))
        key = (selected.occurred_at, selected.id.int)
        if previous_key is not None and key >= previous_key:
            raise ValueError("History response ordering differs.")
        seen.add(selected.id)
        previous_key = key
        data.append(selected.model_dump(mode="python"))
    if page.next_after_id is not None and (
        not data or page.next_after_id != page.items[-1].id
    ):
        raise ValueError("History response continuation differs.")
    continuation = encode_cursor(
        page.next_after_id, actor=actor, module_code=module_code,
        tenant_id=tenant_id, entitlement_id=entitlement_id,
    )
    meta = EntitlementHistoryMeta(
        tenant_id=tenant_id, module_code=module_code,
        module_id=page.module_id, entitlement_id=entitlement_id,
        pagination=EntitlementHistoryPagination(next_cursor=continuation),
    )
    return data, meta.model_dump(mode="python")


router = APIRouter(
    prefix="/platform/entitlements",
    dependencies=[
        Depends(get_current_actor),
        Depends(require_super_admin_actor),
        Depends(require_admin_api_rate_limit()),
    ],
)


@router.get(
    "/{module_code}/history",
    response_model=EntitlementHistoryEnvelope,
    openapi_extra={
        "x-required-platform-role": "super_admin",
        "x-idempotency-key-required": False,
    },
    description=(
        "Read recorded entitlement changes for an explicitly selected organization. "
        "Canonical Platform super-admin authority is rechecked on every page. "
        "The optional entitlement UUID filters recorded history without joining its "
        "current resource. Missing historical values remain absent. Continuation "
        "is bound to the authenticated user, session organization and query scope; "
        "it is not authorization. No entitlement, payment, usage or replay receipt "
        "is created by the history reader."
    ),
    responses={
        401: {"description": "Platform Bearer authentication required."},
        403: {"description": "super_admin_role_required or forbidden."},
        404: {"description": "not_found: organization history unavailable."},
        422: {"description": "validation_error: invalid selectors or continuation."},
        429: {"description": "RATE_LIMIT_EXCEEDED"},
        500: {"description": "Sanitized history read failure."},
        503: {"description": "service_unavailable: reader unavailable."},
    },
)
async def list_entitlement_history(
    module_code: ModuleCode,
    request: Request, response: Response,
    tenant_id: Annotated[UUID, Query()],
    actor=Depends(require_super_admin_actor),
    reader=Depends(get_entitlement_history_reader),
    entitlement_id: Annotated[UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(
        min_length=1, max_length=MAX_CURSOR_LENGTH,
    )] = None,
):
    allowed = {"tenant_id", "entitlement_id", "limit", "cursor"}
    if (
        not set(request.query_params) <= allowed
        or any(len(request.query_params.getlist(name)) != 1
               for name in request.query_params)
    ):
        raise http_error(422, "validation_error", "History selectors are invalid.")
    if module_code != "CONSTRUCTION":
        raise http_error(403, "forbidden", "Module history is unavailable.")
    try:
        after_id = decode_cursor(
            cursor, actor=actor, module_code=module_code,
            tenant_id=tenant_id, entitlement_id=entitlement_id,
        )
        page = await reader.read(
            actor=actor, tenant_id=tenant_id, entitlement_id=entitlement_id,
            after_id=after_id, limit=limit,
        )
        data, meta = public_page(
            page, actor=actor, module_code=module_code, tenant_id=tenant_id,
            entitlement_id=entitlement_id, limit=limit, after_id=after_id,
        )
    except (SubscriptionAdminDenied, ApiIdentityAccessError):
        raise http_error(403, "forbidden", "History read is not permitted.") from None
    except EntitlementHistoryUnavailable:
        raise http_error(404, "not_found", "Organization history is unavailable.") from None
    except EntitlementHistoryValidationError:
        raise http_error(422, "validation_error", "History selectors or cursor are invalid.") from None
    except Exception:
        raise http_error(500, "internal_error", "Entitlement history read failed.") from None
    response.headers.update(private_headers())
    return success_envelope(
        data=data, meta=meta, request_id=request.state.request_id,
    )
