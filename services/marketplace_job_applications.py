"""Applications and private conversations between marketplace participants."""
from asyncio import CancelledError
from contextlib import asynccontextmanager, suppress
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from database.repositories.marketplace_job_applications import MarketplaceJobApplicationRepository
from services.api_identity import ApiIdentityAccessError
from services.api_platform_principal import ApiPlatformPrincipal, build_api_platform_principal_service


ApplicationRole = Literal["applicant", "employer"]
ApplicationDecision = Literal["accepted", "declined"]
ApplicationStatus = Literal["pending", "accepted", "declined"]


class ApplicationAccessError(PermissionError):
    pass


class ApplicationNotFound(LookupError):
    pass


class ApplicationConflict(ValueError):
    pass


class ApplicationInputError(ValueError):
    pass


def validate_application_message_body(value):
    if not isinstance(value, str) or len(value) > 4000 or not value.strip() or "\x00" in value:
        raise ApplicationInputError("Message text is invalid.")
    return value.strip()


class ApplicationView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    vacancy_id: UUID
    vacancy_title: str
    status: ApplicationStatus
    viewer_role: ApplicationRole
    row_version: int = Field(ge=1)
    created_at: AwareDatetime


class ApplicationDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ApplicationDecision
    expected_row_version: int = Field(strict=True, ge=1, lt=2**63 - 1)


class ApplicationMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: UUID
    body: str = Field(strict=True, max_length=4000)

    @field_validator("body")
    @classmethod
    def clean_body(cls, value):
        return validate_application_message_body(value)


class ApplicationMessageView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    sender_role: ApplicationRole
    body: str
    created_at: AwareDatetime


class MarketplaceJobApplicationService:
    def __init__(self, session, *, repository=None, identity=None):
        self.session = session
        self.repository = MarketplaceJobApplicationRepository(session) if repository is None else repository
        self.identity = build_api_platform_principal_service(session=session) if identity is None else identity

    @staticmethod
    def _actor(principal):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise ApplicationAccessError("Active Platform account required.")
        return principal.user_id

    @asynccontextmanager
    async def _write(self, actor_id):
        try:
            await self.identity.require_principal(user_id=actor_id)
            yield
            await self.session.commit()
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise ApplicationAccessError("Active Platform account required.") from None
            raise

    async def apply(self, *, principal, vacancy_id, introduction=None, report_insert=False):
        actor = self._actor(principal)
        body = None if introduction is None else validate_application_message_body(introduction)
        async with self._write(actor):
            match = {"actor_id": actor, "vacancy_id": vacancy_id}
            row = await self.repository.find_candidate_application(**match)
            if row is None:
                employer = await self.repository.lock_open_vacancy(vacancy_id)
                if employer is None:
                    raise ApplicationNotFound("Vacancy is unavailable.")
                if employer == actor:
                    raise ApplicationInputError("You cannot apply to your own vacancy.")

                await self.repository.create_pending(**match)
                row = await self.repository.find_candidate_application(**match)
                if row is None:
                    raise ApplicationConflict("Application could not be confirmed.")
            application = ApplicationView.model_validate(row)
            created = False
            if body is not None:
                message = ApplicationMessageInput(
                    message_id=uuid5(NAMESPACE_URL, f"sghr:job-application-intro:{application.id}"),
                    body=body,
                )
                _, created = await self._store_message(
                    principal=principal, actor_id=actor, application_id=application.id, message=message,
                )
        return (application, created) if report_insert else application

    async def read_application(self, *, principal, application_id):
        row = await self.repository.read(actor_id=self._actor(principal), application_id=application_id)
        if row is None:
            raise ApplicationNotFound("Application is unavailable.")
        return ApplicationView.model_validate(row)

    async def list_applications(self, *, principal, role, page, limit):
        actor = self._actor(principal)
        if (
            role not in ("applicant", "employer") or type(limit) is not int or not 1 <= limit <= 50
            or type(page) is not int or not 0 <= page <= (2**63 - 1) // limit
        ):
            raise ApplicationInputError("Invalid application page.")
        rows = await self.repository.list_applications(
            actor_id=actor, role=role, offset=page * limit, limit=limit + 1,
        )
        return tuple(ApplicationView.model_validate(row) for row in rows[:limit]), len(rows) > limit

    async def decide(self, *, principal, application_id, request, report_change=False):
        actor = self._actor(principal)
        decision = ApplicationDecisionInput.model_validate(request)
        changed = False
        async with self._write(actor):
            current = await self.read_application(principal=principal, application_id=application_id)
            if current.viewer_role != "employer":
                raise ApplicationNotFound("Application is unavailable.")
            if current.status == "pending" and current.row_version == decision.expected_row_version:
                changed = await self.repository.decide_pending(
                    actor_id=actor, application_id=application_id, row_version=decision.expected_row_version,
                    decision=decision.decision,
                )
                current = await self.read_application(principal=principal, application_id=application_id)
            if current.status != decision.decision or current.row_version != decision.expected_row_version + 1:
                raise ApplicationConflict("Application changed.")
        return (current, changed) if report_change else current

    async def list_messages(self, *, principal, application_id, before_id=None, limit=10):
        actor = self._actor(principal)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ApplicationInputError("Invalid message page.")
        await self.read_application(principal=principal, application_id=application_id)
        scope = {"actor_id": actor, "application_id": application_id}
        if before_id is not None and await self.repository.read_message(**scope, message_id=before_id) is None:
            raise ApplicationInputError("Invalid message cursor.")
        rows = await self.repository.list_messages(**scope, before_id=before_id, limit=limit + 1)
        page = rows[:limit]
        cursor = page[-1]["id"] if len(rows) > limit else None
        return tuple(ApplicationMessageView.model_validate(row) for row in reversed(page)), cursor

    async def chat_notification_context(self, *, principal, thread_id):
        return await self.repository.chat_notification_context(
            actor_id=self._actor(principal), application_id=thread_id,
        )

    async def send_message(self, *, principal, application_id, message, report_insert=False):
        actor = self._actor(principal)
        message = ApplicationMessageInput.model_validate(message)
        async with self._write(actor):
            await self.read_application(principal=principal, application_id=application_id)
            result, created = await self._store_message(
                principal=principal, actor_id=actor, application_id=application_id, message=message,
            )
        return (result, created) if report_insert else result

    async def _store_message(self, *, principal, actor_id, application_id, message):
        scope = {"actor_id": actor_id, "application_id": application_id, "message_id": message.message_id}
        row = await self.repository.insert_message(**scope, body=message.body)
        created = row is not None
        if row is None:
            row = await self.repository.read_message(**scope, own_only=True)
            if row is None:
                await self.read_application(principal=principal, application_id=application_id)
            if row is None or row["body"] != message.body:
                raise ApplicationConflict("Message identifier was already used.")
        return ApplicationMessageView.model_validate(row), created
