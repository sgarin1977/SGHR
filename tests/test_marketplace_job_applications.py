"""Vacancy application lifecycle and chat isolation using local SQLite."""
from types import SimpleNamespace

import pytest
from sqlalchemy import Column, Integer, Table, Text, UniqueConstraint, Uuid, func, select, text
from sqlalchemy.dialects.sqlite import insert

from database.repositories.marketplace_job_applications import MarketplaceJobApplicationRepository
from services.api_platform_principal import ApiPlatformPrincipalService
from services.marketplace_job_applications import (
    ApplicationAccessError, ApplicationConflict, ApplicationInputError,
    ApplicationNotFound, MarketplaceJobApplicationService,
)
from test_marketplace_job_vacancies import fields, jobs
from test_marketplace_rental_search import LocalUTC, identifier, principal, rental_database


@pytest.fixture
def job_chat(jobs):
    vacancy_service, db, vacancies = jobs
    adapter = vacancy_service.session
    metadata = vacancies.metadata
    apps = Table(
        "job_applications", metadata,
        Column("id", Uuid, primary_key=True), Column("vacancy_id", Uuid),
        Column("applicant_user_id", Uuid), Column("status", Text),
        Column("row_version", Integer, server_default=text("1")),
        Column("created_at", LocalUTC(), server_default=func.now()),
        Column("updated_at", LocalUTC(), server_default=func.now()),
        UniqueConstraint("vacancy_id", "applicant_user_id"),
    )
    messages = Table(
        "job_messages", metadata,
        Column("id", Uuid, primary_key=True), Column("application_id", Uuid),
        Column("sender_role", Text), Column("body", Text),
        Column("created_at", LocalUTC(), server_default=text("'2026-11-25 12:00:00'")),
    )
    users = Table("users", metadata, Column("id", Uuid, primary_key=True), Column("status", Text))
    metadata.create_all(db.get_bind(), tables=[apps, messages, users])
    db.execute(insert(users), [{"id": identifier(number), "status": "active"} for number in (12, 13, 14)])
    db.commit()

    repo = MarketplaceJobApplicationRepository(adapter, insert_statement=insert)
    repo.applications, repo.messages, repo.vacancies, repo.users = apps, messages, vacancies, users
    repo.cities = vacancy_service.repository.cities
    repo.countries = vacancy_service.repository.countries
    repo.professions = vacancy_service.repository.professions

    async def get_active_user_id(*, user_id):
        return user_id if user_id in {identifier(12), identifier(13), identifier(14)} else None

    identity = ApiPlatformPrincipalService(repository=SimpleNamespace(
        session=adapter, get_active_user_id=get_active_user_id,
    ))
    service = MarketplaceJobApplicationService(adapter, repository=repo, identity=identity)
    return service, vacancy_service, db, apps, messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "work_mode, profession_kind", [("office", "dictionary"), ("office", "custom"), ("remote", "none")],
)
async def test_candidate_applies_once_and_only_employer_decides(job_chat, work_mode, profession_kind):
    service, vacancies, db, apps, _ = job_chat
    employer, candidate, stranger = principal(12), principal(13), principal(14)
    publication = fields()
    if profession_kind == "custom":
        publication.update(profession_id=None, profession_text="Coffee machine technician")
    elif profession_kind == "none":
        publication.pop("profession_id")
        publication.update(work_schedule="Monday–Friday", experience_years=0)
    if work_mode == "remote":
        publication.update(work_mode="remote", city_id=None, country_id=None)
    post = await vacancies.publish(principal=employer, fields=publication)
    with pytest.raises(ApplicationInputError):
        await service.apply(principal=employer, vacancy_id=post.id)
    with pytest.raises(ApplicationAccessError):
        await service.apply(principal=principal(99), vacancy_id=post.id)
    first = await service.apply(principal=candidate, vacancy_id=post.id)
    assert first.status == "pending" and first.viewer_role == "applicant"
    assert await service.apply(principal=candidate, vacancy_id=post.id) == first
    assert db.execute(select(func.count()).select_from(apps)).scalar_one() == 1

    incoming, more = await service.list_applications(principal=employer, role="employer", page=0, limit=5)
    assert not more and [item.id for item in incoming] == [first.id]
    assert incoming[0].viewer_role == "employer" and incoming[0].vacancy_title == "Plumber"
    assert (await service.list_applications(principal=stranger, role="employer", page=0, limit=5))[0] == ()

    decision = {"decision": "accepted", "expected_row_version": 1}
    with pytest.raises(ApplicationNotFound):
        await service.decide(principal=candidate, application_id=first.id, request=decision)
    accepted = await service.decide(principal=employer, application_id=first.id, request=decision)
    assert accepted.status == "accepted" and accepted.row_version == 2
    assert await service.decide(principal=employer, application_id=first.id, request=decision) == accepted
    with pytest.raises(ApplicationConflict):
        await service.decide(
            principal=employer, application_id=first.id, request=decision | {"decision": "declined"},
        )
    await vacancies.change_owned(principal=employer, vacancy_id=post.id, expected_row_version=1)
    with pytest.raises(ApplicationNotFound):
        await service.apply(principal=stranger, vacancy_id=post.id)
    stored = await service.apply(principal=candidate, vacancy_id=post.id)
    assert stored.id == first.id and stored.status == "accepted"


@pytest.mark.asyncio
async def test_chat_is_private_and_timeline_does_not_repeat_equal_timestamps(job_chat):
    service, vacancies, db, _, messages = job_chat
    employer, candidate, stranger = principal(12), principal(13), principal(14)
    post = await vacancies.publish(principal=employer, fields=fields())
    application = await service.apply(principal=candidate, vacancy_id=post.id)
    another = await service.apply(principal=stranger, vacancy_id=post.id)
    scope = {"application_id": application.id}
    question = {"message_id": identifier(71), "body": " Can I apply? "}
    answer = {"message_id": identifier(72), "body": "Yes"}

    with pytest.raises(ApplicationNotFound):
        await service.send_message(principal=stranger, **scope, message=question)
    first = await service.send_message(principal=candidate, **scope, message=question)
    assert (first.body, first.sender_role) == ("Can I apply?", "applicant")
    assert await service.send_message(principal=candidate, **scope, message=question) == first
    with pytest.raises(ApplicationConflict):
        await service.send_message(principal=employer, **scope, message=question)
    with pytest.raises(ApplicationConflict):
        await service.send_message(principal=candidate, **scope, message=question | {"body": "Changed"})
    reply = await service.send_message(principal=employer, **scope, message=answer)
    assert reply.sender_role == "employer" and reply.created_at == first.created_at

    latest, cursor = await service.list_messages(principal=candidate, **scope, limit=1)
    assert latest == (reply,) and cursor == reply.id
    earlier, cursor = await service.list_messages(principal=employer, **scope, before_id=cursor, limit=1)
    assert earlier == (first,) and cursor is None
    with pytest.raises(ApplicationInputError):
        await service.list_messages(principal=employer, application_id=another.id, before_id=first.id)
    with pytest.raises(ApplicationNotFound):
        await service.list_messages(principal=stranger, **scope)
    assert db.execute(select(func.count()).select_from(messages)).scalar_one() == 2


@pytest.mark.asyncio
async def test_apply_rolls_back_if_commit_fails(job_chat):
    service, vacancies, db, apps, messages = job_chat
    post = await vacancies.publish(principal=principal(12), fields=fields())
    service.session.commit.side_effect = RuntimeError("commit failed")
    with pytest.raises(RuntimeError, match="commit failed"):
        await service.apply(principal=principal(13), vacancy_id=post.id, introduction="Маю досвід.")
    assert db.execute(select(apps.c.id)).first() is None
    assert db.execute(select(messages.c.id)).first() is None
