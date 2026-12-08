from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from services.construction.construction_api_client import (
    ConstructionApiClientError, ConstructionApiResult, PlatformApiClientSession,
)
from services.construction.construction_project_price_book_bot_api import ProjectPriceBookBotApi


@pytest.fixture
def client():
    session = PlatformApiClientSession(uuid4(), uuid4(), SecretStr("test"))
    project, client_id, book = uuid4(), uuid4(), uuid4()
    timestamp = "2026-01-01T00:00:00Z"
    data = {
        "id": str(project), "tenant_id": str(session.tenant_id), "client_id": str(client_id),
        "name": "Project", "status": "active", "currency": "EUR", "price_book_id": None,
        "responsible_user_id": None, "comment": None, "address_raw": "Lisbon",
        "address_formatted": None, "country_code": "PT", "region": None, "city": "Lisbon",
        "postal_code": None, "latitude": None, "longitude": None, "address_provider": None,
        "provider_place_id": None, "address_verification_status": "pending",
        "created_by": str(session.user_id), "created_at": timestamp, "updated_at": timestamp,
        "row_version": 4,
    }
    caps = {"can_read_pricing_adjustments": True, "can_edit_pricing_adjustments": True, "can_edit_project": True}
    binding = dict(
        project_id=project, telegram_user_id=123, tenant_id=session.tenant_id,
        expected_user_id=session.user_id, expected_client_id=client_id,
    )
    request = AsyncMock()
    entry = NS(
        _presentation=AsyncMock(return_value=(session, {"language": "uk"})),
        api=NS(construction=NS(_request=request)),
    )
    return NS(
        api=ProjectPriceBookBotApi(entry), request=request, session=session,
        data=data, caps=caps, binding=binding, book=book, timestamp=timestamp,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["recommended", "duplicate", "wrong_currency", "denied"])
async def test_recommendations_preserve_rank_and_never_select(client, kind):
    preferred = dict(
        id=str(client.book), name="Lisbon", currency="EUR", valid_from="2026-01-01",
        valid_until="2026-12-31", geographic_match="CITY",
    )
    other = dict(preferred, id=str(uuid4()), name="Portugal", geographic_match="COUNTRY")
    if kind == "duplicate":
        other["id"] = preferred["id"]
    elif kind == "wrong_currency":
        other["currency"] = "USD"
    elif kind == "denied":
        client.caps["can_read_pricing_adjustments"] = False
    client.request.return_value = ConstructionApiResult(
        client.data, {
            "capabilities": client.caps,
            "price_book_recommendations": {"as_of": "2026-06-01", "items": [preferred, other]},
        }, "read",
    )
    if kind == "recommended":
        result = await client.api.read(**client.binding)
        assert result["recommendations"]["items"] == [preferred, other]
        assert result["selected_book_id"] is None and result["row_version"] == 4
    else:
        with pytest.raises(ConstructionApiClientError) as error:
            await client.api.read(**client.binding)
        assert error.value.status_code == (403 if kind == "denied" else 502)
    client.request.assert_awaited_once_with(
        "GET", f"construction/projects/{client.binding['project_id']}",
        session=client.session, params={"include_price_book_recommendations": "true"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["saved", "noop", "stale", "denied", "wrong_client", "wrong_receipt"])
async def test_selection_uses_reviewed_project_version_and_validates_receipt(client, kind):
    if kind == "stale":
        client.data["row_version"] = 5
    elif kind == "denied":
        client.caps["can_edit_project"] = False
    elif kind == "wrong_client":
        client.data["client_id"] = str(uuid4())
    elif kind == "noop":
        client.data["price_book_id"] = str(client.book)
    project = client.binding["project_id"]
    client.request.side_effect = [
        ConstructionApiResult(client.data, {"capabilities": client.caps}, "read"),
        ConstructionApiResult({
            "id": str(project), "price_book_id": str(uuid4() if kind == "wrong_receipt" else client.book),
            "row_version": 4 if kind == "noop" else 5, "updated_at": client.timestamp,
        }, {}, "write"),
    ]
    change = dict(price_book_id=client.book, expected_row_version=4, **client.binding)
    if kind in ("saved", "noop"):
        result = await client.api.select(**change)
        assert result.price_book_id == client.book and result.row_version == (4 if kind == "noop" else 5)
    else:
        with pytest.raises(ConstructionApiClientError) as error:
            await client.api.select(**change)
        assert error.value.status_code == {"denied": 403, "stale": 409, "wrong_client": 409, "wrong_receipt": 502}[kind]

    calls = client.request.await_args_list
    path = f"construction/projects/{project}"
    assert calls[0].args == ("GET", path) and calls[0].kwargs["params"] is None
    if kind in ("saved", "noop", "wrong_receipt"):
        assert len(calls) == 2 and calls[1].args == ("PATCH", path)
        assert calls[1].kwargs == dict(session=client.session, json_body={
            "price_book_id": str(client.book), "expected_row_version": 4,
        })
    else:
        assert len(calls) == 1
