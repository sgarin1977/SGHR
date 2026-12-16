"""Exercise the vacancy repository and service on local SQLite."""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import Boolean, Column, Integer, Numeric, Table, Text, Uuid, func, insert, select, text, update

from database.repositories.marketplace_job_vacancies import MarketplaceJobVacancyRepository
from services.api_platform_principal import ApiPlatformPrincipalService
from services.marketplace_job_vacancies import (
    MarketplaceJobVacancyService, OwnedVacancyConflict, OwnedVacancyNotFound,
    VacancyAccessError, VacancyPublicationError,
)
from test_marketplace_rental_search import LocalUTC, identifier, principal, rental_database


@pytest.fixture
def jobs(rental_database):
    session, adapter, rental = rental_database
    metadata = rental.cities.metadata
    professions = Table(
        "professions", metadata, Column("id", Uuid, primary_key=True), Column("is_active", Boolean),
        Column("name", Text, server_default=text("'Trade'")),
        *(Column(f"name_{lang}", Text) for lang in ("uk", "ru", "en", "pt", "es", "pl", "de", "nl")),
    )
    vacancies = Table(
        "marketplace_job_vacancies", metadata, Column("id", Uuid, primary_key=True),
        Column("owner_user_id", Uuid), Column("city_id", Uuid), Column("profession_id", Uuid),
        Column("profession_text", Text), Column("title", Text), Column("description", Text), Column("status", Text),
        Column("work_mode", Text), Column("remote_scope", Text), Column("remote_country_id", Uuid),
        Column("company_name", Text),
        Column("salary_text", Text), Column("work_schedule", Text), Column("experience_years", Integer),
        Column("work_schedule_code", Text),
        Column("salary_min_amount", Numeric), Column("salary_currency", Text),
        Column("salary_period", Text), Column("salary_filter_source", Text),
        Column("row_version", Integer, server_default=text("1")),
        Column("created_at", LocalUTC(), server_default=func.now()),
        Column("updated_at", LocalUTC(), server_default=func.now()),
    )
    metadata.create_all(session.get_bind(), tables=[professions, vacancies])
    session.execute(insert(professions), [
        {"id": identifier(50), "is_active": True, "name_uk": "Сантехнік"},
        {"id": identifier(51), "is_active": False, "name_uk": "Стара професія"},
        {"id": identifier(52), "is_active": True, "name_uk": "Електрик"},
    ])
    session.commit()

    repository = MarketplaceJobVacancyRepository(adapter)
    repository.cities, repository.countries = rental.cities, rental.countries
    repository.professions, repository.vacancies = professions, vacancies

    async def get_active_user_id(*, user_id):
        return user_id if user_id in {identifier(12), identifier(13)} else None

    identity = ApiPlatformPrincipalService(repository=SimpleNamespace(
        session=adapter, get_active_user_id=get_active_user_id,
    ))
    return MarketplaceJobVacancyService(adapter, repository=repository, identity=identity), session, vacancies


def fields(**changes):
    return {
        "country_id": identifier(1), "city_id": identifier(3), "profession_id": identifier(50),
        "title": " Plumber ", "description": " Site work ",
    } | changes


@pytest.mark.asyncio
async def test_publication_is_owned_and_searchable_by_another_account(jobs):
    service, session, vacancies = jobs
    first = await service.publish(principal=principal(), fields=fields())
    second = await service.publish(principal=principal(), fields=fields(profession_id=identifier(52)))
    assert first.row_version == 1
    assert session.execute(
        select(vacancies.c.owner_user_id).where(vacancies.c.id == first.id)
    ).scalar_one() == identifier(12)
    filters = {"country_id": identifier(1), "city_id": identifier(3)}
    selected = await service.search(
        principal=principal(13), filters=filters | {"profession_id": identifier(50)},
    )
    item, = selected.items
    assert (item.id, item.title, item.description) == (first.id, "Plumber", "Site work")
    assert "owner_user_id" not in item.model_dump()
    page = await service.search(principal=principal(13), filters=filters, limit=1)
    following = await service.search(principal=principal(13), filters=filters, page=page.next_page, limit=1)
    assert {page.items[0].id, following.items[0].id} == {first.id, second.id}
    assert following.next_page is None

    session.execute(update(vacancies).where(vacancies.c.id == first.id).values(status="withdrawn"))
    session.commit()
    remaining = await service.search(principal=principal(13), filters=filters)
    assert [item.id for item in remaining.items] == [second.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"country_id": identifier(6)},
    {"city_id": identifier(4)},
    {"country_id": identifier(7), "city_id": identifier(8)},
    {"profession_id": identifier(51)},
    {"profession_id": identifier(99)},
])
async def test_invalid_references_cannot_publish(jobs, changes):
    service, session, vacancies = jobs
    with pytest.raises(VacancyPublicationError):
        await service.publish(principal=principal(), fields=fields(**changes))
    assert session.execute(select(vacancies.c.id)).first() is None


@pytest.mark.asyncio
async def test_inactive_identity_and_foreign_owner_input_are_rejected(jobs):
    service, session, vacancies = jobs
    with pytest.raises(VacancyAccessError):
        await service.publish(principal=principal(99), fields=fields())
    with pytest.raises(ValidationError):
        await service.publish(principal=principal(), fields=fields(owner_user_id=identifier(13)))
    assert session.execute(select(vacancies.c.id)).first() is None


@pytest.mark.asyncio
async def test_author_can_list_edit_and_withdraw_own_vacancy(jobs):
    service, session, vacancies = jobs
    author, visitor = principal(), principal(13)
    created = await service.publish(principal=author, fields=fields(company_name="Casa Norte"))
    first, = (await service.list_owned(principal=author, language="uk")).items
    assert (first.id, first.row_version, first.profession_name) == (created.id, 1, "Сантехнік")
    assert first.company_name == "Casa Norte"
    assert (await service.list_owned(principal=visitor, language="uk")).items == ()

    with pytest.raises(OwnedVacancyNotFound):
        await service.change_owned(principal=visitor, vacancy_id=created.id, expected_row_version=1)
    with pytest.raises(VacancyPublicationError):
        await service.change_owned(
            principal=author, vacancy_id=created.id, expected_row_version=1,
            fields=fields(profession_id=identifier(51)),
        )

    same = await service.change_owned(
        principal=author, vacancy_id=created.id, expected_row_version=1, fields=fields(),
    )
    assert same.row_version == 1
    updated = await service.change_owned(
        principal=author, vacancy_id=created.id, expected_row_version=1,
        fields=fields(title="New title", profession_id=identifier(52), company_name=None),
    )
    assert updated.row_version == 2
    changed, = (await service.list_owned(principal=author, language="uk")).items
    assert (changed.title, changed.profession_id, changed.row_version) == ("New title", identifier(52), 2)
    filters = {"country_id": identifier(1), "city_id": identifier(3), "profession_id": identifier(52)}
    public, = (await service.search(principal=visitor, filters=filters)).items
    assert public.title == "New title" and public.company_name is None

    with pytest.raises(OwnedVacancyConflict):
        await service.change_owned(principal=author, vacancy_id=created.id, expected_row_version=1)
    withdrawn = await service.change_owned(principal=author, vacancy_id=created.id, expected_row_version=2)
    assert withdrawn.row_version == 3
    assert (await service.list_owned(principal=author, language="uk")).items == ()
    assert (await service.search(principal=visitor, filters=filters)).items == ()
    assert session.execute(
        select(vacancies.c.status).where(vacancies.c.id == created.id)
    ).scalar_one() == "withdrawn"


@pytest.mark.asyncio
async def test_edit_rolls_back_when_commit_fails(jobs):
    service, _, _ = jobs
    created = await service.publish(principal=principal(), fields=fields())
    service.session.commit.side_effect = RuntimeError("commit failed")
    with pytest.raises(RuntimeError, match="commit failed"):
        await service.change_owned(
            principal=principal(), vacancy_id=created.id, expected_row_version=1,
            fields=fields(title="Uncommitted title"),
        )
    item, = (await service.list_owned(principal=principal(), language="uk")).items
    assert (item.title, item.row_version) == ("Plumber", 1)

# MARKETPLACE_VACANCY_ROLE_QUERY_V1

# MARKETPLACE_JOB_ARRANGEMENT_BACKEND_V1

# MARKETPLACE_JOB_COMPANY_V1

# MARKETPLACE_JOB_SALARY_FILTER_API_V1

# MARKETPLACE_JOB_SCHEDULE_CHOICE_API_V1
