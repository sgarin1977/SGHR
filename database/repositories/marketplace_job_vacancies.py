"""Persistence for vacancies published by Platform accounts."""
from uuid import uuid4

from sqlalchemy import and_, case, func, insert, literal, or_, select, update

from database.models import City, Country, MarketplaceJobVacancy, Profession
from database.repositories.marketplace_rental_listings import rental_city_name


def visible_country(country):
    return country.c.is_active.is_(True), func.upper(func.trim(country.c.code)) != "RU"


def visible_office_location(city, country):
    return city.c.is_active.is_(True), *visible_country(country)


def eligible_location(city, country, *, country_id, city_id):
    return (country.c.id == country_id, city.c.id == city_id, *visible_office_location(city, country))


def vacancy_mode(vacancy):
    legacy_mode = case((vacancy.c.city_id.is_(None), "remote"), else_="office")
    return func.coalesce(vacancy.c.work_mode, legacy_mode).label("work_mode")


def stored_mode(work_mode, remote_scope):
    return None if work_mode == "remote" and remote_scope is None else work_mode


def visible_profession(vacancy, profession):
    return or_(vacancy.c.profession_id.is_(None), profession.c.is_active.is_(True))


def localized_name(table, language):
    return func.coalesce(func.nullif(func.trim(table.c[f"name_{language}"]), ""), table.c.name)


def vacancy_place_columns(city, country, remote_country, language):
    city_name = city.c.name if language is None else rental_city_name(city.c, language)
    names = (
        country.c.name.label("country_name"), city_name.label("city_name"),
        remote_country.c.name.label("remote_country_name"),
    )
    if language is None:
        return names
    return (
        *names,
        country.c.code.label("country_code"),
        country.c[f"name_{language}"].label("country_translation"),
        remote_country.c.code.label("remote_country_code"),
        remote_country.c[f"name_{language}"].label("remote_country_translation"),
    )


class MarketplaceJobVacancyRepository:
    def __init__(self, session):
        self.session = session
        self.vacancies = MarketplaceJobVacancy.__table__
        self.cities = City.__table__
        self.countries = Country.__table__
        self.professions = Profession.__table__

    def _publication_references(self, *, country_id, city_id, profession_id, work_mode, remote_country_id):
        city, country, profession = self.cities, self.countries, self.professions
        selected_profession = literal(profession_id, type_=profession.c.id.type).label("profession_id")
        if work_mode == "remote":
            statement = select(literal(None, type_=city.c.id.type).label("city_id"), selected_profession)
            if remote_country_id is not None:
                statement = statement.where(select(country.c.id).where(
                    country.c.id == remote_country_id, *visible_country(country),
                ).exists())
        else:
            statement = select(city.c.id.label("city_id"), selected_profession).select_from(
                city.join(country, city.c.country_id == country.c.id),
            ).where(*eligible_location(city, country, country_id=country_id, city_id=city_id))
        if profession_id is not None:
            statement = statement.where(
                select(profession.c.id).where(
                    profession.c.id == profession_id, profession.c.is_active.is_(True),
                ).exists(),
            )
        return statement

    async def publish(
        self, *, owner_user_id, country_id, city_id, profession_id, profession_text, title, description,
        salary_text, work_schedule, experience_years, work_mode, remote_scope=None, remote_country_id=None,
        company_name=None, work_schedule_code=None,
        salary_min_amount=None, salary_currency=None, salary_period=None, salary_filter_source=None,
    ):
        vacancy = self.vacancies
        refs = self._publication_references(
            country_id=country_id, city_id=city_id, profession_id=profession_id, work_mode=work_mode,
            remote_country_id=remote_country_id,
        ).subquery()
        row = select(
            literal(uuid4(), type_=vacancy.c.id.type),
            literal(owner_user_id, type_=vacancy.c.owner_user_id.type),
            refs.c.city_id, refs.c.profession_id,
            literal(profession_text, type_=vacancy.c.profession_text.type),
            literal(title, type_=vacancy.c.title.type),
            literal(description, type_=vacancy.c.description.type),
            literal(company_name, type_=vacancy.c.company_name.type),
            literal(salary_text, type_=vacancy.c.salary_text.type),
            literal(salary_min_amount, type_=vacancy.c.salary_min_amount.type),
            literal(salary_currency, type_=vacancy.c.salary_currency.type),
            literal(salary_period, type_=vacancy.c.salary_period.type),
            literal(salary_filter_source, type_=vacancy.c.salary_filter_source.type),
            literal(work_schedule, type_=vacancy.c.work_schedule.type),
            literal(work_schedule_code, type_=vacancy.c.work_schedule_code.type),
            literal(experience_years, type_=vacancy.c.experience_years.type),
            literal(stored_mode(work_mode, remote_scope), type_=vacancy.c.work_mode.type),
            literal(remote_scope, type_=vacancy.c.remote_scope.type),
            literal(remote_country_id, type_=vacancy.c.remote_country_id.type),
            literal("published", type_=vacancy.c.status.type),
        ).select_from(refs)
        statement = insert(vacancy).from_select(
            (
                "id", "owner_user_id", "city_id", "profession_id", "profession_text", "title", "description",
                "company_name", "salary_text", "salary_min_amount", "salary_currency", "salary_period",
                "salary_filter_source", "work_schedule", "work_schedule_code", "experience_years", "work_mode", "remote_scope",
                "remote_country_id", "status",
            ), row,
        ).returning(vacancy.c.id, vacancy.c.row_version)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.one_or_none()

    async def search(
        self, *, country_id, city_id, profession_id, profession_text, title_query, work_mode, offset, limit,
        role_query=None, candidate_country_id=None, schedule_query=None, work_schedule_code=None,
        min_salary=None, salary_currency=None, salary_period=None, language=None,
    ):
        vacancy, city, country, profession = self.vacancies, self.cities, self.countries, self.professions
        remote_country = country.alias("remote_country")
        source = (
            vacancy.outerjoin(city, vacancy.c.city_id == city.c.id)
            .outerjoin(country, city.c.country_id == country.c.id)
            .outerjoin(profession, vacancy.c.profession_id == profession.c.id)
            .outerjoin(remote_country, vacancy.c.remote_country_id == remote_country.c.id)
        )
        statement = select(
            vacancy.c.id, country.c.id.label("country_id"), vacancy.c.city_id, vacancy.c.profession_id,
            vacancy.c.title, vacancy.c.description, vacancy.c.created_at, vacancy_mode(vacancy),
            vacancy.c.remote_scope, vacancy.c.remote_country_id,
            *vacancy_place_columns(city, country, remote_country, language),
            vacancy.c.company_name, vacancy.c.salary_text, vacancy.c.work_schedule,
            vacancy.c.work_schedule_code, vacancy.c.experience_years,
            func.coalesce(vacancy.c.profession_text, profession.c.name).label("profession_name"),
        ).select_from(source).where(vacancy.c.status == "published", visible_profession(vacancy, profession))
        mode = vacancy_mode(vacancy)
        remote = and_(mode == "remote", or_(
            vacancy.c.remote_country_id.is_(None), and_(*visible_country(remote_country)),
        ))
        selected_country_id = country_id if work_mode == "all" else candidate_country_id
        if selected_country_id is not None:
            selected_country = country.alias("selected_country")
            selected_place = select(selected_country.c.id).where(
                selected_country.c.id == selected_country_id, *visible_country(selected_country),
            )
            if city_id is not None:
                selected_city = city.alias("selected_city")
                selected_place = selected_place.join(
                    selected_city, selected_city.c.country_id == selected_country.c.id,
                ).where(selected_city.c.id == city_id, selected_city.c.is_active.is_(True))
            remote = and_(
                remote,
                selected_place.exists(),
                or_(
                    vacancy.c.remote_scope == "any_country",
                    and_(vacancy.c.remote_scope == "country", vacancy.c.remote_country_id == selected_country_id),
                ),
            )

        if work_mode == "remote":
            statement = statement.where(remote)
        else:
            place = list(visible_office_location(city, country))
            if country_id is not None:
                place.append(country.c.id == country_id)
            if city_id is not None:
                place.append(city.c.id == city_id)
            if work_mode == "all":
                physical = and_(mode.in_(("office", "hybrid")), *place)
                statement = statement.where(or_(physical, remote))
            else:
                statement = statement.where(mode == ("office" if work_mode == "on_site" else work_mode), *place)
        if profession_id is not None:
            statement = statement.where(vacancy.c.profession_id == profession_id)
        if title_query is not None:
            statement = statement.where(vacancy.c.title.icontains(title_query, autoescape=True))
        if work_schedule_code is not None:
            statement = statement.where(vacancy.c.work_schedule_code == work_schedule_code)
        if schedule_query is not None:
            statement = statement.where(vacancy.c.work_schedule.icontains(schedule_query, autoescape=True))
        if min_salary is not None:
            statement = statement.where(
                vacancy.c.salary_filter_source == vacancy.c.salary_text,
                vacancy.c.salary_min_amount >= min_salary,
                vacancy.c.salary_currency == salary_currency,
                vacancy.c.salary_period == salary_period,
            )
        if profession_text is not None or role_query is not None:
            names = (
                vacancy.c.profession_text,
                profession.c.name,
                *(profession.c[f"name_{lang}"] for lang in ("uk", "ru", "en", "pt", "es", "pl", "de", "nl")),
            )
            if profession_text is not None:
                statement = statement.where(or_(*(name.icontains(profession_text, autoescape=True) for name in names)))
            if role_query is not None:
                statement = statement.where(or_(
                    vacancy.c.title.icontains(role_query, autoescape=True),
                    *(name.icontains(role_query, autoescape=True) for name in names),
                ))
        statement = statement.order_by(vacancy.c.created_at.desc(), vacancy.c.id.desc()).offset(offset).limit(limit)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.mappings().all()

    async def list_owned(self, *, owner_user_id, language, offset, limit):
        vacancy, city, country, profession = self.vacancies, self.cities, self.countries, self.professions
        remote_country = country.alias("remote_country")
        source = (
            vacancy.outerjoin(city, vacancy.c.city_id == city.c.id)
            .outerjoin(country, city.c.country_id == country.c.id)
            .outerjoin(profession, vacancy.c.profession_id == profession.c.id)
            .outerjoin(remote_country, vacancy.c.remote_country_id == remote_country.c.id)
        )
        statement = select(
            vacancy.c.id, country.c.id.label("country_id"), vacancy.c.city_id, vacancy.c.profession_id,
            vacancy.c.title, vacancy.c.description, vacancy.c.created_at, vacancy.c.row_version,
            vacancy.c.company_name, vacancy.c.salary_text, vacancy.c.work_schedule,
            vacancy.c.work_schedule_code, vacancy.c.experience_years,
            vacancy.c.profession_text,
            vacancy_mode(vacancy), vacancy.c.remote_scope, vacancy.c.remote_country_id,
            *vacancy_place_columns(city, country, remote_country, language),
            func.coalesce(vacancy.c.profession_text, localized_name(profession, language)).label("profession_name"),
        ).select_from(source).where(
            vacancy.c.owner_user_id == owner_user_id, vacancy.c.status == "published",
        ).order_by(vacancy.c.created_at.desc(), vacancy.c.id.desc()).offset(offset).limit(limit)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.mappings().all()

    def _owned_conditions(self, *, vacancy_id, owner_user_id):
        vacancy = self.vacancies.c
        return (
            vacancy.id == vacancy_id, vacancy.owner_user_id == owner_user_id,
            vacancy.status == "published",
        )

    async def lock_owned(self, *, vacancy_id, owner_user_id):
        vacancy, city = self.vacancies, self.cities
        statement = select(
            city.c.country_id, vacancy.c.city_id, vacancy.c.profession_id, vacancy.c.profession_text,
            vacancy.c.title, vacancy.c.description, vacancy.c.row_version, vacancy_mode(vacancy),
            vacancy.c.company_name, vacancy.c.salary_text, vacancy.c.work_schedule,
            vacancy.c.work_schedule_code, vacancy.c.experience_years,
            vacancy.c.remote_scope, vacancy.c.remote_country_id,
        ).select_from(vacancy.outerjoin(city, vacancy.c.city_id == city.c.id)).where(
            *self._owned_conditions(vacancy_id=vacancy_id, owner_user_id=owner_user_id),
        ).with_for_update(of=vacancy)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.mappings().one_or_none()

    async def change_owned(self, *, vacancy_id, owner_user_id, expected_row_version, fields):
        vacancy = self.vacancies
        statement = update(vacancy).where(
            *self._owned_conditions(vacancy_id=vacancy_id, owner_user_id=owner_user_id),
            vacancy.c.row_version == expected_row_version,
        )
        values = {"row_version": vacancy.c.row_version + 1, "updated_at": func.now()}
        if fields is None:
            values["status"] = "withdrawn"
        else:
            available = self._publication_references(
                country_id=fields["country_id"], city_id=fields["city_id"],
                profession_id=fields["profession_id"], work_mode=fields["work_mode"],
                remote_country_id=fields["remote_country_id"],
            )
            statement = statement.where(available.exists())
            values.update({key: value for key, value in fields.items() if key != "country_id"})
            values["work_mode"] = stored_mode(fields["work_mode"], fields["remote_scope"])
        result = await self.session.execute(
            statement.values(**values).returning(vacancy.c.id, vacancy.c.row_version)
            .execution_options(autoflush=False)
        )
        return result.one_or_none()

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_VACANCY_ROLE_QUERY_V1

# MARKETPLACE_JOB_ARRANGEMENT_BACKEND_V1

# MARKETPLACE_JOB_COMPANY_V1

# MARKETPLACE_JOB_SCHEDULE_SEARCH_V1

# MARKETPLACE_JOB_SALARY_FILTER_API_V1

# MARKETPLACE_JOB_SCHEDULE_CHOICE_API_V1

# MARKETPLACE_VACANCY_ANY_FORMAT_LOCATION_V1
