"""Participant-scoped vacancy applications and messages."""
from uuid import uuid4

from sqlalchemy import and_, case, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from database.models import (
    City, Country, MarketplaceJobApplication, MarketplaceJobApplicationMessage,
    MarketplaceJobVacancy, Profession, User,
)
from database.repositories.marketplace_job_vacancies import visible_office_location, visible_profession


class MarketplaceJobApplicationRepository:
    def __init__(self, session, *, insert_statement=insert):
        self.session = session
        self.insert_statement = insert_statement
        self.applications = MarketplaceJobApplication.__table__
        self.messages = MarketplaceJobApplicationMessage.__table__
        self.vacancies = MarketplaceJobVacancy.__table__
        self.cities = City.__table__
        self.countries = Country.__table__
        self.professions = Profession.__table__
        self.users = User.__table__

    def _vacancy_join(self):
        return self.applications.join(self.vacancies, self.applications.c.vacancy_id == self.vacancies.c.id)

    def _participant(self, actor_id):
        return or_(self.applications.c.applicant_user_id == actor_id, self.vacancies.c.owner_user_id == actor_id)

    def _role(self, actor_id):
        return case((self.vacancies.c.owner_user_id == actor_id, "employer"), else_="applicant")

    def _view(self, actor_id):
        application = self.applications.c
        return select(
            application.id, application.vacancy_id, self.vacancies.c.title.label("vacancy_title"),
            application.status, application.row_version, application.created_at,
            self._role(actor_id).label("viewer_role"),
        ).select_from(self._vacancy_join()).where(self._participant(actor_id))

    async def read(self, *, actor_id, application_id):
        result = await self.session.execute(self._view(actor_id).where(self.applications.c.id == application_id))
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def find_candidate_application(self, *, actor_id, vacancy_id):
        application = self.applications.c
        result = await self.session.execute(self._view(actor_id).where(
            application.vacancy_id == vacancy_id, application.applicant_user_id == actor_id,
        ))
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def list_applications(self, *, actor_id, role, offset, limit):
        application = self.applications.c
        user_id = application.applicant_user_id if role == "applicant" else self.vacancies.c.owner_user_id
        result = await self.session.execute(
            self._view(actor_id).where(user_id == actor_id)
            .order_by(application.created_at.desc(), application.id.desc()).offset(offset).limit(limit)
        )
        return tuple(dict(row) for row in result.mappings())

    async def lock_open_vacancy(self, vacancy_id):
        vacancy, city, country = self.vacancies, self.cities, self.countries
        profession, user = self.professions, self.users
        source = (
            vacancy.outerjoin(city, vacancy.c.city_id == city.c.id)
            .outerjoin(country, city.c.country_id == country.c.id)
            .outerjoin(profession, vacancy.c.profession_id == profession.c.id)
            .join(user, vacancy.c.owner_user_id == user.c.id)
        )
        result = await self.session.execute(
            select(vacancy.c.owner_user_id).select_from(source).where(
                vacancy.c.id == vacancy_id, vacancy.c.status == "published",
                visible_profession(vacancy, profession), user.c.status == "active",
                or_(vacancy.c.city_id.is_(None), and_(*visible_office_location(city, country))),
            ).with_for_update(of=vacancy, key_share=True)
        )
        return result.scalar_one_or_none()

    async def create_pending(self, *, actor_id, vacancy_id):
        application = self.applications
        statement = (
            self.insert_statement(application).values(
                id=uuid4(), vacancy_id=vacancy_id, applicant_user_id=actor_id, status="pending",
            ).on_conflict_do_nothing(index_elements=[application.c.vacancy_id, application.c.applicant_user_id])
        )
        await self.session.execute(statement)

    async def decide_pending(self, *, actor_id, application_id, row_version, decision):
        application, vacancy = self.applications, self.vacancies
        employer_vacancies = select(vacancy.c.id).where(vacancy.c.owner_user_id == actor_id)
        statement = update(application).where(
            application.c.id == application_id, application.c.vacancy_id.in_(employer_vacancies),
            application.c.status == "pending", application.c.row_version == row_version,
        ).values(
            status=decision, row_version=application.c.row_version + 1, updated_at=func.now(),
        ).returning(application.c.id)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none() is not None

    async def chat_notification_context(self, *, actor_id, application_id):
        application, vacancy = self.applications.c, self.vacancies.c
        recipient = case((vacancy.owner_user_id == actor_id, application.applicant_user_id), else_=vacancy.owner_user_id)
        row = (await self.session.execute(
            select(recipient.label("recipient_id"), vacancy.title.label("vacancy_title"))
            .select_from(self._vacancy_join()).where(application.id == application_id, self._participant(actor_id)),
        )).mappings().one_or_none()
        return None if row is None else dict(row)

    def _message_view(self, actor_id, application_id):
        message, application = self.messages.c, self.applications.c
        source = self._vacancy_join().join(self.messages, message.application_id == application.id)
        return select(message.id, message.sender_role, message.body, message.created_at).select_from(source).where(
            application.id == application_id, self._participant(actor_id),
        )

    async def read_message(self, *, actor_id, application_id, message_id, own_only=False):
        statement = self._message_view(actor_id, application_id).where(self.messages.c.id == message_id)
        if own_only:
            statement = statement.where(self.messages.c.sender_role == self._role(actor_id))
        result = await self.session.execute(statement)
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)

    async def list_messages(self, *, actor_id, application_id, before_id, limit):
        message = self.messages.c
        statement = self._message_view(actor_id, application_id)
        if before_id is not None:
            cursor = self.messages.alias("message_cursor")
            statement = statement.join(
                cursor, (cursor.c.id == before_id) & (cursor.c.application_id == message.application_id),
            ).where(or_(
                message.created_at < cursor.c.created_at,
                (message.created_at == cursor.c.created_at) & (message.id < cursor.c.id),
            ))
        result = await self.session.execute(
            statement.order_by(message.created_at.desc(), message.id.desc()).limit(limit)
        )
        return tuple(dict(row) for row in result.mappings())

    async def insert_message(self, *, actor_id, application_id, message_id, body):
        message, application = self.messages.c, self.applications.c
        values = select(
            literal(message_id, type_=message.id.type), application.id, self._role(actor_id),
            literal(body, type_=message.body.type),
        ).select_from(self._vacancy_join()).where(application.id == application_id, self._participant(actor_id))
        statement = self.insert_statement(self.messages).from_select(
            ("id", "application_id", "sender_role", "body"), values,
        ).on_conflict_do_nothing(index_elements=[message.id]).returning(
            message.id, message.sender_role, message.body, message.created_at,
        )
        result = await self.session.execute(statement)
        row = result.mappings().one_or_none()
        return None if row is None else dict(row)
