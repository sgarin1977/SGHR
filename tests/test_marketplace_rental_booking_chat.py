"""Booking participant isolation and idempotent messages using local SQLite only."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import Boolean, Column, Date, Integer, JSON, MetaData, Table, Text, Uuid, create_engine, func, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from api.app import create_app
from database.repositories.marketplace_rental_bookings import MarketplaceRentalBookingRepository
from services.api_platform_principal import ApiPlatformPrincipal
from services.marketplace_rental_bookings import (
    BookingDateConflict, BookingDecisionInput, BookingInputError, BookingMessageConflict, BookingMessageInput,
    BookingNotFoundError, BookingRequestInput, BookingStateConflict, MarketplaceRentalBookingService,
)
from test_marketplace_rental_search import LocalUTC, identifier


@pytest.fixture
def booking_chat():
    metadata = MetaData()
    bookings = Table(
        "bookings", metadata, Column("id", Uuid, primary_key=True), Column("listing_id", Uuid),
        Column("guest_user_id", Uuid), Column("owner_user_id", Uuid),
        Column("check_in", Date), Column("check_out", Date), Column("status", Text),
        Column("row_version", Integer, server_default=text("1")),
        Column("created_at", LocalUTC(), server_default=func.now()),
        Column("updated_at", LocalUTC(), server_default=func.now()),
    )
    messages = Table(
        "messages", metadata, Column("id", Uuid, primary_key=True), Column("booking_id", Uuid),
        Column("sender_role", Text), Column("body", Text),
        Column("created_at", LocalUTC(), server_default=text("'2026-11-25 12:00:00'")),
    )
    listings = Table(
        "listings", metadata, Column("id", Uuid, primary_key=True),
        Column("owner_user_id", Uuid), Column("city_id", Uuid), Column("status", Text),
        Column("property_type", Text), Column("description", Text),
    )
    cities = Table(
        "cities", metadata, Column("id", Uuid, primary_key=True),
        Column("country_id", Uuid), Column("is_active", Boolean),
        Column("name", Text), Column("name_uk", Text), Column("metadata", JSON),
    )
    countries = Table(
        "countries", metadata, Column("id", Uuid, primary_key=True), Column("code", Text),
        Column("is_active", Boolean),
    )
    users = Table("users", metadata, Column("id", Uuid, primary_key=True), Column("status", Text))
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    try:
        with Session(engine) as db:
            base = dict(
                listing_id=identifier(30), owner_user_id=identifier(13),
                check_in=date(2027, 1, 10), check_out=date(2027, 1, 13),
                status="pending", row_version=1, created_at=datetime(2026, 11, 25, tzinfo=timezone.utc),
            )
            db.execute(insert(bookings), [
                base | {"id": identifier(1), "guest_user_id": identifier(12)},
                base | {"id": identifier(2), "guest_user_id": identifier(14)},
            ])
            db.execute(insert(countries).values(id=identifier(230), code="PT", is_active=True))
            db.execute(insert(cities).values(id=identifier(240), country_id=identifier(230), is_active=True, name="Lisboa"))
            db.execute(insert(users).values(id=identifier(13), status="active"))
            db.execute(insert(listings).values(
                id=identifier(30), owner_user_id=identifier(13), city_id=identifier(240), status="published",
                property_type="house", description="Будинок із терасою",
            ))
            db.commit()
            session = SimpleNamespace(execute=AsyncMock(side_effect=db.execute),
                                      commit=AsyncMock(side_effect=db.commit), rollback=AsyncMock(side_effect=db.rollback))
            repository = MarketplaceRentalBookingRepository(session, insert_statement=insert)
            repository.bookings, repository.messages = bookings, messages
            repository.listings, repository.cities = listings, cities
            repository.countries, repository.users = countries, users
            identity = SimpleNamespace(require_principal=AsyncMock())
            service = MarketplaceRentalBookingService(
                session, repository=repository, identity=identity, today=lambda: date(2027, 1, 1),
            )
            yield service, db, messages
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_fails", [False, True])
async def test_new_booking_notifies_owner_once(booking_chat, monkeypatch, delivery_fails):
    from fastapi import Response

    from api import marketplace_chat_notifications as notices
    from api.routes.marketplace_rental_bookings import create_booking

    service, _, _ = booking_chat
    commits_at_delivery = []

    async def deliver(*args, **kwargs):
        commits_at_delivery.append(service.session.commit.await_count)
        if delivery_fails:
            raise RuntimeError("Telegram unavailable")

    send = AsyncMock(side_effect=deliver)
    destination = AsyncMock(return_value=(123, "uk"))
    monkeypatch.setattr(notices, "get_telegram_destination", destination)
    monkeypatch.setattr(notices, "validate_platform_bot_context",
                        lambda context: SimpleNamespace(send_telegram_message=send))
    request = SimpleNamespace(scope={}, state=SimpleNamespace(request_id="new-booking"))
    body = BookingRequestInput(
        booking_id=identifier(71), listing_id=identifier(30),
        check_in=date(2027, 2, 10), check_out=date(2027, 2, 13),
    )
    guest = ApiPlatformPrincipal(identifier(12))

    created = await create_booking(request, Response(), guest, service, body)
    assert created["data"].id == body.booking_id and created["data"].status == "pending"
    for retry in (body, body.model_copy(update={"booking_id": identifier(72)})):
        replay = await create_booking(request, Response(), guest, service, retry)
        assert replay["data"] == created["data"]

    destination.assert_awaited_once_with(service.session, identifier(13))
    send.assert_awaited_once()
    assert commits_at_delivery == [1]
    chat_id, notice = send.await_args.args
    assert chat_id == 123
    assert "Новий запит на бронювання" in notice
    assert "Будинок · Lisboa" in notice and "Будинок із терасою" in notice
    assert "10.02.2027 — 13.02.2027" in notice
    button = send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert notices.parse_chat_notice(button.callback_data) == ("r", body.booking_id)


@pytest.mark.asyncio
async def test_guest_and_owner_see_only_their_bookings(booking_chat):
    service, _, _ = booking_chat
    guest = ApiPlatformPrincipal(identifier(12))
    owner = ApiPlatformPrincipal(identifier(13))
    page, more = await service.list_bookings(principal=guest, role="guest", page=0, limit=10)
    assert [item.id for item in page] == [identifier(1)] and not more
    assert page[0].listing_property_type == "house"
    assert page[0].listing_city_name == "Lisboa"
    page, more = await service.list_bookings(principal=owner, role="owner", page=0, limit=1)
    assert [item.id for item in page] == [identifier(2)] and more
    with pytest.raises(BookingNotFoundError):
        await service.read_booking(principal=guest, booking_id=identifier(2))
    with pytest.raises(BookingNotFoundError):
        await service.list_messages(principal=guest, booking_id=identifier(2), before_id=None, limit=20)


@pytest.mark.asyncio
@pytest.mark.parametrize(("translated", "metadata", "expected"), [
    ("Львів", {"localized_names": {"uk": "Інша назва"}}, "Львів"),
    (None, {"localized_names": {"uk": "Львів"}}, "Львів"),
    (None, {}, "Львов"),
])
async def test_booking_list_localizes_city_in_requested_language(booking_chat, translated, metadata, expected):
    service, db, _ = booking_chat
    db.execute(service.repository.cities.update().values(
        name="Львов", name_uk=translated, metadata=metadata,
    ))
    guest = ApiPlatformPrincipal(identifier(12))
    page, more = await service.list_bookings(principal=guest, role="guest", page=0, limit=10, language="uk")
    assert len(page) == 1 and not more
    assert page[0].listing_city_name == expected


@pytest.mark.asyncio
async def test_chat_is_private_and_retry_does_not_duplicate_messages(booking_chat):
    service, db, messages = booking_chat
    guest = ApiPlatformPrincipal(identifier(12))
    owner = ApiPlatformPrincipal(identifier(13))
    other = ApiPlatformPrincipal(identifier(14))
    booking = identifier(1)
    question = BookingMessageInput(message_id=identifier(51), body="  First message  ")

    with pytest.raises(BookingNotFoundError):
        await service.send_message(principal=other, booking_id=booking, message=question)
    first = await service.send_message(principal=guest, booking_id=booking, message=question)
    replay = await service.send_message(principal=guest, booking_id=booking, message=question)
    assert first == replay and first.sender_role == "guest" and first.body == "First message"
    with pytest.raises(BookingMessageConflict):
        await service.send_message(
            principal=guest, booking_id=booking, message=question.model_copy(update={"body": "Different"}),
        )
    with pytest.raises(BookingMessageConflict):
        await service.send_message(principal=owner, booking_id=booking, message=question)
    assert db.execute(select(func.count()).select_from(messages)).scalar_one() == 1

    reply = BookingMessageInput(message_id=identifier(52), body="Owner reply")
    second = await service.send_message(principal=owner, booking_id=booking, message=reply)
    assert second.sender_role == "owner"
    assert first.created_at == second.created_at
    latest, cursor = await service.list_messages(principal=guest, booking_id=booking, before_id=None, limit=1)
    assert latest == (second,) and cursor == second.id
    earlier, cursor = await service.list_messages(principal=guest, booking_id=booking, before_id=cursor, limit=1)
    assert earlier == (first,) and cursor is None
    with pytest.raises(BookingInputError):
        await service.list_messages(principal=owner, booking_id=identifier(2), before_id=second.id, limit=1)


@pytest.mark.asyncio
async def test_owner_confirms_and_reply_is_idempotent(booking_chat):
    service, _, _ = booking_chat
    guest = ApiPlatformPrincipal(identifier(12))
    owner = ApiPlatformPrincipal(identifier(13))
    other = ApiPlatformPrincipal(identifier(14))
    request = BookingRequestInput(
        booking_id=identifier(61), listing_id=identifier(30),
        check_in=date(2027, 2, 10), check_out=date(2027, 2, 12),
    )
    with pytest.raises(BookingInputError):
        await service.create_request(principal=owner, request=request)
    first = await service.create_request(principal=guest, request=request)
    assert first.status == "pending" and first.row_version == 1
    assert first == await service.create_request(principal=guest, request=request)
    duplicate = request.model_copy(update={"booking_id": identifier(62)})
    assert first == await service.create_request(principal=guest, request=duplicate)
    competing = await service.create_request(principal=other, request=duplicate)
    assert competing.status == "pending"

    confirm = BookingDecisionInput(expected_row_version=1, decision="confirmed")
    with pytest.raises(BookingNotFoundError):
        await service.decide_request(principal=guest, booking_id=first.id, decision=confirm)
    approved = await service.decide_request(principal=owner, booking_id=first.id, decision=confirm)
    assert approved.status == "confirmed" and approved.row_version == 2
    assert approved == await service.decide_request(principal=owner, booking_id=first.id, decision=confirm)
    with pytest.raises(BookingDateConflict):
        await service.decide_request(principal=owner, booking_id=competing.id, decision=confirm)
    with pytest.raises(BookingDateConflict):
        await service.create_request(
            principal=ApiPlatformPrincipal(identifier(15)),
            request=request.model_copy(update={"booking_id": identifier(63)}),
        )

    decline = BookingDecisionInput(expected_row_version=1, decision="declined")
    with pytest.raises(BookingStateConflict):
        await service.decide_request(principal=owner, booking_id=first.id, decision=decline)
    rejected = await service.decide_request(principal=owner, booking_id=competing.id, decision=decline)
    assert rejected.status == "declined" and rejected.row_version == 2

    adjacent = await service.create_request(
        principal=other, request=request.model_copy(update={
            "booking_id": identifier(64), "check_in": request.check_out, "check_out": date(2027, 2, 14),
        }),
    )
    assert adjacent.status == "pending"


@pytest.mark.asyncio
async def test_booking_routes_require_trusted_telegram_transport():
    app = create_app()
    path = "/api/v1/platform/bot/marketplace/rental-bookings"
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        headers = {"X-Telegram-User-Id": "42"}
        read = await client.get(path, headers=headers)
        assert read.status_code == 401, read.text
        send = await client.post(
            f"{path}/{identifier(1)}/messages", headers=headers,
            json={"message_id": str(identifier(51)), "body": "Test"},
        )
        assert send.status_code == 401, send.text
