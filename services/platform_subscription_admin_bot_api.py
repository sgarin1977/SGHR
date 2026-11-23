"""Telegram transport for the authorized Platform organization selector."""
from uuid import UUID

from services.construction.construction_api_client import (
    ConstructionApiClientError, PlatformApiClientSession,
)

PAGE_SIZE = 8


async def _admin_session(entry, *, telegram_user_id, user_id, session_tenant_id):
    entry._identity(telegram_user_id)
    session = await entry.sessions.get(
        api=entry.api, context=entry.context, tenant_id=session_tenant_id,
    )
    if (
        not isinstance(session, PlatformApiClientSession)
        or (session.user_id, session.tenant_id) != (user_id, session_tenant_id)
    ):
        raise ConstructionApiClientError(status_code=403, code="account_unavailable")
    return session


async def read_bank_transfer_plans(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    cursor: str | None = None,
):
    from services.construction.construction_subscription_bot_api import read_catalog_page

    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    return await read_catalog_page(
        entry.api.construction, session=session,
        path="platform/entitlements/CONSTRUCTION/bank-transfer/plans", cursor=cursor,
    )


async def read_organizations(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    after_id: UUID | None,
):
    from api.routes.platform_manual_module_access import ManualAccessOrganizationsEnvelope

    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    params = {"limit": PAGE_SIZE}
    if after_id is not None:
        params["cursor"] = str(after_id)
    result = await entry.api.construction._request(
        "GET", "platform/entitlements/CONSTRUCTION/organizations",
        session=session, params=params,
    )
    try:
        envelope = ManualAccessOrganizationsEnvelope.model_validate({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        })
        ids = [row.id for row in envelope.data]
        cursor = envelope.meta.pagination.next_cursor
        if (
            len(ids) > PAGE_SIZE or ids != sorted(set(ids))
            or after_id is not None and ids and ids[0] <= after_id
            or cursor is not None and (len(ids) != PAGE_SIZE or cursor != ids[-1])
        ):
            raise ValueError("Organization page does not match.")
    except (TypeError, ValueError, AttributeError):
        raise ConstructionApiClientError(status_code=502, code="invalid_api_response") from None

    return (
        [row.model_dump(mode="json") for row in envelope.data],
        str(cursor) if cursor is not None else None,
    )


def prepare_manual_access(target_tenant_id: UUID, fields: dict) -> dict:
    """Create the payload shown at review and then sent by the confirmation action."""
    from api.routes.platform_manual_module_access import ManualModuleAccessBody

    if not isinstance(target_tenant_id, UUID) or type(fields) is not dict or "tenant_id" in fields:
        raise ValueError("A separately selected organization is required.")
    values = {**fields, "tenant_id": target_tenant_id}
    if isinstance(values.get("reason"), str):
        values["reason"] = values["reason"].strip()
    return ManualModuleAccessBody.model_validate(values).model_dump(mode="json")


async def grant_manual_access(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    target_tenant_id: UUID, payload: dict, idempotency_key: str,
):
    from api.routes.platform_manual_module_access import (
        ManualModuleAccessBody, ManualModuleAccessEnvelope,
    )

    if (
        not isinstance(target_tenant_id, UUID) or type(payload) is not dict
        or payload.get("tenant_id") != str(target_tenant_id)
        or type(idempotency_key) is not str or not 1 <= len(idempotency_key) <= 255
        or not idempotency_key.strip()
    ):
        raise ValueError("A confirmed organization and an idempotency key are required.")
    body = ManualModuleAccessBody.model_validate(payload)
    if payload != body.model_dump(mode="json"):
        raise ValueError("The confirmed payload is not canonical.")

    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    result = await entry.api.construction._request(
        "POST", "platform/entitlements/CONSTRUCTION", session=session,
        json_body=payload, idempotency_key=idempotency_key,
    )
    try:
        envelope = ManualModuleAccessEnvelope.model_validate({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        })
        item = envelope.data
        if (
            item.tenant_id != target_tenant_id or item.module_code != "CONSTRUCTION"
            or item.source_type != body.source_type or item.status != "ACTIVE"
            or item.plan_id is not None or item.row_version != 1
            or item.valid_from != body.valid_from or item.valid_until != body.valid_until
            or item.quota_override != body.quota_limit
            or item.post_expiry_policy != body.post_expiry_policy
            or envelope.meta.quota_mode != body.quota_mode
        ):
            raise ValueError("Manual access response does not match the confirmed selection.")
    except (TypeError, ValueError, AttributeError):
        raise ConstructionApiClientError(status_code=502, code="invalid_api_response") from None
    return envelope.model_dump(mode="json")


HISTORY_PAGE_SIZE = 4


async def read_access_history(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    target_tenant_id: UUID, cursor: str | None = None,
):
    from api.routes.platform_entitlement_history import (
        BOOTSTRAP_EVENT, MAX_CURSOR_LENGTH, EntitlementHistoryEnvelope,
    )

    if (
        not isinstance(target_tenant_id, UUID)
        or cursor is not None and (
            type(cursor) is not str or not 1 <= len(cursor) <= MAX_CURSOR_LENGTH
            or not cursor.isascii()
            or not all(char.isalnum() or char in "-_" for char in cursor)
        )
    ):
        raise ValueError("Invalid history selection.")

    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    params = {"tenant_id": str(target_tenant_id), "limit": HISTORY_PAGE_SIZE}
    if cursor is not None:
        params["cursor"] = cursor
    result = await entry.api.construction._request(
        "GET", "platform/entitlements/CONSTRUCTION/history", session=session, params=params,
    )
    try:
        envelope = EntitlementHistoryEnvelope.model_validate({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        })
        meta = envelope.meta
        items = envelope.data
        next_cursor = meta.pagination.next_cursor
        keys = [(item.occurred_at, item.id.int) for item in items]
        if (
            meta.tenant_id != target_tenant_id or meta.entitlement_id is not None
            or len(items) > HISTORY_PAGE_SIZE or len({item.id for item in items}) != len(items)
            or keys != sorted(keys, reverse=True)
            or any(
                item.tenant_id != target_tenant_id
                or item.module_id != (None if item.event_type == BOOTSTRAP_EVENT else meta.module_id)
                for item in items
            )
            or next_cursor is not None and (
                len(items) != HISTORY_PAGE_SIZE or next_cursor == cursor
                or not next_cursor or not next_cursor.isascii()
                or not all(char.isalnum() or char in "-_" for char in next_cursor)
            )
        ):
            raise ValueError("History page does not match the selected organization.")
    except (TypeError, ValueError, AttributeError):
        raise ConstructionApiClientError(status_code=502, code="invalid_api_response") from None
    return items, next_cursor


MANAGEMENT_PAGE_SIZE = 6


async def read_organization_entitlements(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    target_tenant_id: UUID, after_id: UUID | None = None,
):
    from api.routes.platform_entitlement_lifecycle import EntitlementManagementEnvelope

    if not isinstance(target_tenant_id, UUID) or after_id is not None and not isinstance(after_id, UUID):
        raise ValueError("A canonical organization and continuation are required.")
    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    params = {"limit": MANAGEMENT_PAGE_SIZE}
    if after_id is not None:
        params["cursor"] = str(after_id)
    result = await entry.api.construction._request(
        "GET", f"platform/entitlements/CONSTRUCTION/organizations/{target_tenant_id}/entitlements",
        session=session, params=params,
    )
    try:
        envelope = EntitlementManagementEnvelope.model_validate({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        })
        items, meta = envelope.data, envelope.meta
        ids = [item.id for item in items]
        cursor = meta.pagination.next_cursor
        if (
            meta.tenant_id != target_tenant_id or meta.module_code != "CONSTRUCTION"
            or len(items) > MANAGEMENT_PAGE_SIZE or ids != sorted(set(ids))
            or after_id is not None and ids and ids[0] <= after_id
            or any(
                (item.tenant_id, item.module_id, item.module_code)
                != (target_tenant_id, meta.module_id, "CONSTRUCTION")
                for item in items
            )
            or cursor is not None and (len(items) != MANAGEMENT_PAGE_SIZE or cursor != ids[-1])
        ):
            raise ValueError("Entitlement page does not match the selected organization.")
    except (TypeError, ValueError, AttributeError):
        raise ConstructionApiClientError(status_code=502, code="invalid_api_response") from None
    return items, str(cursor) if cursor is not None else None


LIFECYCLE_METHODS = {"suspend": "POST", "resume": "POST", "revoke": "POST", "period": "PATCH"}
UNSET_PERIOD_END = object()


def _reviewed_entitlement(tenant_id, entitlement):
    from api.routes.platform_module_entitlements import PlatformModuleEntitlementData

    item = PlatformModuleEntitlementData.model_validate(entitlement)
    if not isinstance(tenant_id, UUID) or item.tenant_id != tenant_id or item.module_code != "CONSTRUCTION":
        raise ValueError("The reviewed entitlement must belong to the selected organization.")
    return item


def _lifecycle_body(action, payload):
    from api.routes.platform_entitlement_lifecycle import EntitlementLifecycleBody, EntitlementPeriodBody

    if type(action) is not str or action not in LIFECYCLE_METHODS:
        raise ValueError("Unknown entitlement action.")
    model = EntitlementPeriodBody if action == "period" else EntitlementLifecycleBody
    return model.model_validate(payload)


def prepare_entitlement_action(
    action, *, target_tenant_id: UUID, entitlement: dict, reason: str, valid_until=UNSET_PERIOD_END,
) -> dict:
    before = _reviewed_entitlement(target_tenant_id, entitlement)
    values = {
        "tenant_id": target_tenant_id, "expected_row_version": before.row_version,
        "reason": reason.strip() if isinstance(reason, str) else reason,
    }
    if (action == "period") != (valid_until is not UNSET_PERIOD_END):
        raise ValueError("A period end must be supplied only when changing the period.")
    if action == "period":
        values["valid_until"] = valid_until

    body = _lifecycle_body(action, values)
    if action == "period" and body.valid_until is not None and body.valid_until <= before.valid_from:
        raise ValueError("The end must follow the existing start.")
    return body.model_dump(mode="json")


async def apply_entitlement_action(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    target_tenant_id: UUID, entitlement: dict, action: str, payload: dict, idempotency_key: str,
):
    from api.routes.platform_entitlement_lifecycle import EntitlementLifecycleEnvelope

    before = _reviewed_entitlement(target_tenant_id, entitlement)
    body = _lifecycle_body(action, payload)
    if (
        payload != body.model_dump(mode="json") or body.tenant_id != target_tenant_id
        or body.expected_row_version != before.row_version
        or type(idempotency_key) is not str or not 1 <= len(idempotency_key) <= 255
        or not idempotency_key.strip()
    ):
        raise ValueError("The confirmed entitlement, version or idempotency key differs.")

    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    result = await entry.api.construction._request(
        LIFECYCLE_METHODS[action], f"platform/entitlements/CONSTRUCTION/{before.id}/{action}",
        session=session, json_body=payload, idempotency_key=idempotency_key,
    )
    try:
        envelope = EntitlementLifecycleEnvelope.model_validate({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        })
        after, meta = envelope.data, envelope.meta
        fixed_fields = (
            "id", "tenant_id", "module_id", "module_code", "plan_id", "source_type",
            "valid_from", "quota_override", "post_expiry_policy", "created_at",
        )
        end = body.valid_until if action == "period" else before.valid_until
        valid_status = {
            "suspend": {"SUSPENDED"}, "resume": {"FREE", "ACTIVE", "GRACE_PERIOD"},
            "revoke": {"CANCELLED"},
            "period": {"FREE", "ACTIVE", "GRACE_PERIOD", "EXPIRED", "SUSPENDED"},
        }
        if (
            any(getattr(after, name) != getattr(before, name) for name in fixed_fields)
            or after.valid_until != end or after.status not in valid_status[action]
            or after.row_version != before.row_version + int(meta.changed)
            or after.updated_at < before.updated_at or not meta.changed and after != before
            or after.status == "FREE" and after.source_type != "FREE"
            or after.status == "ACTIVE" and after.source_type == "FREE"
        ):
            raise ValueError("Lifecycle receipt differs from the confirmed entitlement.")
    except (ValueError, TypeError, AttributeError):
        raise ConstructionApiClientError(status_code=502, code="invalid_api_response") from None
    return envelope.model_dump(mode="json")



def prepare_bank_transfer(target_tenant_id: UUID, plan_id: UUID, fields: dict) -> dict:
    """Validate the exact payment facts before rendering confirmation."""
    from decimal import Decimal

    from api.routes.platform_paid_module_activation import PaidBankTransferBody

    if (
        not isinstance(target_tenant_id, UUID) or not isinstance(plan_id, UUID)
        or type(fields) is not dict or {"tenant_id", "plan_id"} & fields.keys()
    ):
        raise ValueError("A selected organization and plan are required.")
    values = {**fields, "tenant_id": target_tenant_id, "plan_id": plan_id}
    reference = values.get("payment_reference")
    if isinstance(reference, str):
        values["payment_reference"] = reference.strip()
    body = PaidBankTransferBody.model_validate(values)
    result = body.model_dump(mode="json")
    result["amount"] = format(Decimal(body.amount), ".2f")
    return result


async def confirm_bank_transfer(
    entry, *, telegram_user_id: int, user_id: UUID, session_tenant_id: UUID,
    target_tenant_id: UUID, plan_id: UUID, payload: dict, idempotency_key: str,
):
    from api.routes.platform_paid_module_activation import PaidActivationEnvelope, PaidBankTransferBody

    if (
        type(payload) is not dict
        or type(idempotency_key) is not str or not 1 <= len(idempotency_key) <= 255
        or not idempotency_key.strip()
    ):
        raise ValueError("A reviewed payment and idempotency key are required.")
    fields = {name: value for name, value in payload.items() if name not in ("tenant_id", "plan_id")}
    if payload != prepare_bank_transfer(target_tenant_id, plan_id, fields):
        raise ValueError("The confirmed bank transfer differs from review.")
    body = PaidBankTransferBody.model_validate(payload)

    session = await _admin_session(
        entry, telegram_user_id=telegram_user_id, user_id=user_id,
        session_tenant_id=session_tenant_id,
    )
    result = await entry.api.construction._request(
        "POST", "platform/entitlements/CONSTRUCTION/bank-transfer",
        session=session, json_body=payload, idempotency_key=idempotency_key,
    )
    try:
        envelope = PaidActivationEnvelope.model_validate({
            "data": result.data, "meta": result.meta, "request_id": result.request_id,
        })
        payment, access = envelope.data.payment, envelope.data.entitlement
        if (
            (payment.tenant_id, payment.plan_id) != (target_tenant_id, plan_id)
            or (payment.amount, payment.currency, payment.paid_at)
            != (body.amount, body.currency, body.paid_at)
            or (payment.period_start, payment.period_end) != (body.period_start, body.period_end)
            or access.post_expiry_policy != body.post_expiry_policy
        ):
            raise ValueError("Paid activation receipt differs from the confirmed transfer.")
    except (ValueError, TypeError, AttributeError):
        raise ConstructionApiClientError(status_code=502, code="invalid_api_response") from None
    return envelope.model_dump(mode="json")
