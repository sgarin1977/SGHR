"""Persistence for vacancies published by Platform accounts."""
from uuid import uuid4

from sqlalchemy import case, func, insert, literal, or_, select, update

from database.models import City, Country, MarketplaceJobVacancy, Profession


def visible_office_location(city, country):
    return (
        country.c.is_active.is_(True),
        city.c.is_active.is_(True),
        func.upper(func.trim(country.c.code)) != "RU",
    )


def eligible_location(city, country, *, country_id, city_id):
    return (country.c.id == country_id, city.c.id == city_id, *visible_office_location(city, country))


def vacancy_mode(city_id):
    return case((city_id.is_(None), "remote"), else_="office").label("work_mode")


def visible_profession(vacancy, profession):
    return or_(vacancy.c.profession_id.is_(None), profession.c.is_active.is_(True))


def localized_name(table, language):
    return func.coalesce(func.nullif(func.trim(table.c[f"name_{language}"]), ""), table.c.name)


class MarketplaceJobVacancyRepository:
    def __init__(self, session):
        self.session = session
        self.vacancies = MarketplaceJobVacancy.__table__
        self.cities = City.__table__
        self.countries = Country.__table__
        self.professions = Profession.__table__

    def _publication_references(self, *, country_id, city_id, profession_id, work_mode):
        city, country, profession = self.cities, self.countries, self.professions
        selected_profession = literal(profession_id, type_=profession.c.id.type).label("profession_id")
        if work_mode == "remote":
            statement = select(literal(None, type_=city.c.id.type).label("city_id"), selected_profession)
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
        salary_text, work_schedule, experience_years, work_mode,
    ):
        vacancy = self.vacancies
        refs = self._publication_references(
            country_id=country_id, city_id=city_id, profession_id=profession_id, work_mode=work_mode,
        ).subquery()
        row = select(
            literal(uuid4(), type_=vacancy.c.id.type),
            literal(owner_user_id, type_=vacancy.c.owner_user_id.type),
            refs.c.city_id, refs.c.profession_id,
            literal(profession_text, type_=vacancy.c.profession_text.type),
            literal(title, type_=vacancy.c.title.type),
            literal(description, type_=vacancy.c.description.type),
            literal(salary_text, type_=vacancy.c.salary_text.type),
            literal(work_schedule, type_=vacancy.c.work_schedule.type),
            literal(experience_years, type_=vacancy.c.experience_years.type),
            literal("published", type_=vacancy.c.status.type),
        ).select_from(refs)
        statement = insert(vacancy).from_select(
            (
                "id", "owner_user_id", "city_id", "profession_id", "profession_text", "title", "description",
                "salary_text", "work_schedule", "experience_years", "status",
            ), row,
        ).returning(vacancy.c.id, vacancy.c.row_version)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.one_or_none()

    async def search(
        self, *, country_id, city_id, profession_id, profession_text, title_query, work_mode, offset, limit,
    ):
        vacancy, city, country, profession = self.vacancies, self.cities, self.countries, self.professions
        source = (
            vacancy.outerjoin(city, vacancy.c.city_id == city.c.id)
            .outerjoin(country, city.c.country_id == country.c.id)
            .outerjoin(profession, vacancy.c.profession_id == profession.c.id)
        )
        statement = select(
            vacancy.c.id, country.c.id.label("country_id"), vacancy.c.city_id, vacancy.c.profession_id,
            vacancy.c.title, vacancy.c.description, vacancy.c.created_at, vacancy_mode(vacancy.c.city_id),
            vacancy.c.salary_text, vacancy.c.work_schedule, vacancy.c.experience_years,
            func.coalesce(vacancy.c.profession_text, profession.c.name).label("profession_name"),
        ).select_from(source).where(vacancy.c.status == "published", visible_profession(vacancy, profession))
        if work_mode == "remote":
            statement = statement.where(vacancy.c.city_id.is_(None))
        else:
            statement = statement.where(*eligible_location(city, country, country_id=country_id, city_id=city_id))
        if profession_id is not None:
            statement = statement.where(vacancy.c.profession_id == profession_id)
        if title_query is not None:
            statement = statement.where(vacancy.c.title.icontains(title_query, autoescape=True))
        if profession_text is not None:
            names = (
                vacancy.c.profession_text,
                profession.c.name,
                *(profession.c[f"name_{lang}"] for lang in ("uk", "ru", "en", "pt", "pl", "de", "nl")),
            )
            statement = statement.where(or_(*(name.icontains(profession_text, autoescape=True) for name in names)))
        statement = statement.order_by(vacancy.c.created_at.desc(), vacancy.c.id.desc()).offset(offset).limit(limit)
        result = await self.session.execute(statement.execution_options(autoflush=False))
        return result.mappings().all()

    async def list_owned(self, *, owner_user_id, language, offset, limit):
        vacancy, city, country, profession = self.vacancies, self.cities, self.countries, self.professions
        source = (
            vacancy.outerjoin(city, vacancy.c.city_id == city.c.id)
            .outerjoin(country, city.c.country_id == country.c.id)
            .outerjoin(profession, vacancy.c.profession_id == profession.c.id)
        )
        statement = select(
            vacancy.c.id, country.c.id.label("country_id"), vacancy.c.city_id, vacancy.c.profession_id,
            vacancy.c.title, vacancy.c.description, vacancy.c.created_at, vacancy.c.row_version,
            vacancy.c.salary_text, vacancy.c.work_schedule, vacancy.c.experience_years,
            vacancy.c.profession_text,
            vacancy_mode(vacancy.c.city_id), localized_name(country, language).label("country_name"),
            localized_name(city, language).label("city_name"),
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
            vacancy.c.title, vacancy.c.description, vacancy.c.row_version, vacancy_mode(vacancy.c.city_id),
            vacancy.c.salary_text, vacancy.c.work_schedule, vacancy.c.experience_years,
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
            )
            statement = statement.where(available.exists())
            values.update({key: value for key, value in fields.items() if key not in ("country_id", "work_mode")})
        result = await self.session.execute(
            statement.values(**values).returning(vacancy.c.id, vacancy.c.row_version)
            .execution_options(autoflush=False)
        )
        return result.one_or_none()
