from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from database.repositories.specialist import (
    SpecialistRepository,
)


class FakeSession:
    def __init__(self):
        self.statement = None

    async def execute(
        self,
        statement,
    ):
        self.statement = statement
        return SimpleNamespace(
            scalar_one_or_none=(
                lambda: None
            ),
        )


@pytest.mark.asyncio
async def test_city_text_search_excludes_null_names():
    session = FakeSession()
    repository = SpecialistRepository(
        session
    )

    result = await (
        repository.find_active_city_in_text(
            "сантехнік"
        )
    )

    assert result is None
    assert session.statement is not None

    sql = str(
        session.statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={
                "literal_binds": True,
            },
        )
    )
    normalized_sql = " ".join(
        sql.split()
    ).lower()

    assert (
        normalized_sql.count(
            " is not null"
        )
        == 8
    )
    assert (
        normalized_sql.count(
            "length(trim("
        )
        == 8
    )


def test_text_search_repository_keeps_all_city_names():
    source = open(
        "database/repositories/specialist.py",
        encoding="utf-8",
    ).read()

    for field in (
        "City.name",
        "City.name_ru",
        "City.name_en",
        "City.name_pt",
        "City.name_uk",
        "City.name_pl",
        "City.name_de",
        "City.name_nl",
    ):
        assert field in source


@pytest.mark.asyncio
async def test_text_search_carries_city_coordinates_and_localized_country():
    from unittest.mock import AsyncMock
    from services.specialist import SpecialistSearchTextService

    city = SimpleNamespace(
        id=1, country_id=2, name="Madrid", name_ru="Мадрид", name_en="Madrid",
        name_pt=None, name_uk=None, name_pl=None, name_de=None, name_nl=None,
        latitude=40.4168, longitude=-3.7038,
    )
    repository = SimpleNamespace(
        find_active_city_in_text=AsyncMock(return_value=city),
        get_active_country=AsyncMock(return_value=SimpleNamespace(name="España", name_ru="Испания")),
    )
    query = await SpecialistSearchTextService(repository).parse_text_query("сантехник в Мадриде", language="ru")

    assert (query.city_name, query.country_name) == ("Мадрид", "Испания")
    assert (query.latitude, query.longitude) == (40.4168, -3.7038)
    repository.get_active_country.assert_awaited_once_with(2)


@pytest.mark.asyncio
@pytest.mark.parametrize("query,language,canonical,task,term", [
    ("Нужно заменить ламинат в Кашкайше", "ru", "cascais", "laminate", "ламинат"),
    ("Нужно заменить ламинат в квартире в Кашкайше", "ru", "cascais", "laminate", "ламинат"),
    ("обработка от тараканов в Сезимбре", "ru", "sesimbra", "pest", "дезинсек"),
    ("substituir pavimento laminado em Cascais", "pt", "cascais", "laminate", "laminado"),
    ("tratamento de baratas em Sesimbra", "pt", "sesimbra", "pest", "desinsetização"),
])
async def test_text_search_matches_task_and_city_independently(query, language, canonical, task, term):
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services.specialist import SpecialistSearchTextService

    city = SimpleNamespace(
        id=uuid4(), country_id=uuid4(), name=canonical.title(), name_ru=None, name_en=None,
        name_pt=None, name_uk=None, name_pl=None, name_de=None, name_nl=None,
        latitude=38.44, longitude=-9.10,
    )
    profession = SimpleNamespace(id=uuid4(), category_id=uuid4(), name=term)
    repository = SimpleNamespace(
        find_active_city_in_text=AsyncMock(return_value=city),
        get_active_country=AsyncMock(return_value=SimpleNamespace(name="Portugal")),
        search_professions_by_text=AsyncMock(side_effect=lambda value, **_: [profession] if value == term else []),
    )

    result = await SpecialistSearchTextService(repository).search(query, language=language)

    assert canonical in repository.find_active_city_in_text.await_args.kwargs["exact_names"]
    assert result.parsed_query.city_id == city.id
    assert result.parsed_query.latitude == 38.44
    assert result.parsed_query.unresolved_city is None
    assert result.task_code == task
    assert [choice.id for choice in result.professions] == [profession.id]


@pytest.mark.asyncio
async def test_city_tail_match_requires_a_unique_city():
    from unittest.mock import AsyncMock

    rows = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: rows),
    )))
    repository = SpecialistRepository(session)
    assert await repository.find_active_city_in_text("Сезимбре", exact_names=("sesimbra", "сезимбра")) is None
    rows.pop()
    assert await repository.find_active_city_in_text("Сезимбре", exact_names=("sesimbra", "сезимбра")) is rows[0]


@pytest.mark.parametrize("mode", ["city", "radius", "country", "without"])
@pytest.mark.asyncio
async def test_service_title_filter_scopes_active_services_to_the_result_cabinet(mode):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from database.repositories.search import SpecialistSearchFilters, SpecialistSearchRepository

    title = "Door finish repair"
    tenant_id, country_id, city_id = uuid4(), uuid4(), uuid4()
    rows = SimpleNamespace(all=lambda: [], tuples=lambda: SimpleNamespace(all=lambda: []))
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))
    repository = SpecialistSearchRepository(session)
    if mode == "radius":
        await repository.search_professional_cabinets_within_radius(
            tenant_id=tenant_id, latitude=38.0, longitude=-9.0, radius_km=25.0,
            country_id=country_id, service_title_query=title,
        )
    else:
        await repository.search_professional_cabinets(
            SpecialistSearchFilters(
                service_title_query=title,
                city_id=city_id if mode == "city" else None,
                country_id=country_id if mode in {"city", "country"} else None,
            ),
            tenant_id=tenant_id,
        )

    query = session.execute.await_args.args[0]
    sql = " ".join(str(query.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
    )).split())
    assert "specialist_services.tenant_id = professional_cabinets.tenant_id" in sql
    assert "specialist_services.specialist_id = professional_cabinets.specialist_id" in sql
    assert "specialist_services.professional_cabinet_id = professional_cabinets.id" in sql
    assert "specialist_services.status = 'active'" in sql
    assert "lower(btrim(specialist_services.title)) = lower('Door finish repair')" in sql
    assert "professional_cabinets.is_active IS true" in sql
    if mode == "city":
        assert f"professional_cabinets.city_id = '{city_id}'" in sql
    if mode in {"city", "country", "radius"}:
        assert f"professional_cabinets.country_id = '{country_id}'" in sql
    if mode == "radius":
        assert "<= 25.0" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("work_format", ["at_client", None, "at_specialist"])
async def test_search_point_and_displayed_offer_share_coverage_rule(work_format):
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from database.repositories.search import SpecialistSearchRepository

    rows = MagicMock()
    rows.all.return_value = []
    rows.tuples.return_value.all.return_value = []
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))
    repository = SpecialistSearchRepository(session)
    tenant_id, cabinet_id = uuid4(), uuid4()
    latitude, longitude = 38.7, -9.4
    title = "Монтаж"
    await repository.search_professional_cabinets_within_radius(
        tenant_id=tenant_id, latitude=latitude, longitude=longitude,
        radius_km=25, service_title_query=title, work_format=work_format,
    )
    await repository.get_search_result_services(
        tenant_id=tenant_id, cabinet_ids=[cabinet_id], service_title=title,
        work_format=work_format, client_point=(latitude, longitude),
    )
    for call in session.execute.await_args_list:
        query = call.args[0].compile(dialect=postgresql.dialect())
        assert title in query.params.values()
        point_rule = work_format != "at_specialist"
        assert ("coverage_radius_km" in query.params.values()) == point_rule
        if point_rule:
            sql = str(query)
            assert "jsonb_typeof" in sql and "AS INTEGER" in sql
            assert " <= CASE " in sql and "cities.latitude" in sql
            assert latitude in query.params.values() and longitude in query.params.values()
            assert "at_client" in query.params.values()
    candidates = str(session.execute.await_args_list[0].args[0].compile(dialect=postgresql.dialect()))
    assert "FROM specialist_services, cities" not in candidates
