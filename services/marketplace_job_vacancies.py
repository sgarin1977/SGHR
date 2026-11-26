"""Publish and search marketplace vacancies without a selected organization."""
from asyncio import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from database.repositories.marketplace_job_vacancies import MarketplaceJobVacancyRepository
from services.api_identity import ApiIdentityAccessError
from services.api_platform_principal import ApiPlatformPrincipal, build_api_platform_principal_service


class VacancyAccessError(PermissionError):
    pass


class VacancyPublicationError(ValueError):
    pass


class OwnedVacancyNotFound(ValueError):
    pass


class OwnedVacancyConflict(ValueError):
    pass


class VacancyCriteria(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    work_mode: Literal["office", "remote"] = "office"
    country_id: UUID | None = None
    city_id: UUID | None = None
    profession_id: UUID | None = None
    profession_text: str | None = Field(default=None, max_length=100)

    @field_validator("profession_text", mode="before")
    @classmethod
    def normalize_profession_text(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or "\x00" in value or not value.strip():
            raise ValueError("Enter a profession name.")
        return value.strip()

    @model_validator(mode="after")
    def check_location(self):
        if self.work_mode == "office" and (self.country_id is None or self.city_id is None):
            raise ValueError("Office vacancies require a country and a city.")
        if self.work_mode == "remote" and (self.country_id is not None or self.city_id is not None):
            raise ValueError("Remote vacancies do not use a country or city.")
        return self


class VacancyFilters(VacancyCriteria):
    title_query: str | None = Field(default=None, max_length=160)

    @field_validator("title_query", mode="before")
    @classmethod
    def trim_title_query(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or "\x00" in value or not value.strip():
            raise ValueError("Invalid vacancy search text.")
        return value.strip()


class VacancyPublication(VacancyCriteria):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=4000)
    salary_text: str | None = Field(default=None, min_length=1, max_length=120)
    work_schedule: str | None = Field(default=None, min_length=1, max_length=300)
    experience_years: int | None = Field(default=None, strict=True, ge=0, le=2**31 - 1)

    @model_validator(mode="after")
    def check_profession(self):
        if self.profession_id is not None and self.profession_text is not None:
            raise ValueError("Provide at most one profession name or dictionary identifier.")
        return self

    @field_validator("salary_text", "work_schedule", mode="before")
    @classmethod
    def trim_optional_text(cls, value):
        return None if value is None else cls.trim_text(value)

    @field_validator("title", "description", mode="before")
    @classmethod
    def trim_text(cls, value):
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError("Invalid vacancy text.")
        return value.strip()


class VacancyItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: UUID
    work_mode: Literal["office", "remote"]
    country_id: UUID | None
    city_id: UUID | None
    profession_id: UUID | None
    profession_name: str | None
    title: str
    description: str
    salary_text: str | None
    work_schedule: str | None
    experience_years: int | None
    created_at: AwareDatetime


@dataclass(frozen=True)
class VacancyPublicationResult:
    id: UUID
    row_version: int


@dataclass(frozen=True)
class VacancyPage:
    items: tuple[VacancyItem, ...]
    next_page: int | None


class OwnedVacancyItem(VacancyItem):
    country_name: str | None
    city_name: str | None
    profession_text: str | None
    row_version: int = Field(ge=1, le=2**63 - 1)


@dataclass(frozen=True)
class OwnedVacancyPage:
    items: tuple[OwnedVacancyItem, ...]
    next_page: int | None


class MarketplaceJobVacancyService:
    def __init__(self, session, *, repository=None, identity=None):
        self.session = session
        self.repository = MarketplaceJobVacancyRepository(session) if repository is None else repository
        self.identity = build_api_platform_principal_service(session=session) if identity is None else identity

    async def publish(self, *, principal, fields):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise VacancyAccessError("Marketplace user is unavailable.")
        form = VacancyPublication.model_validate(fields)
        try:
            current = await self.identity.require_principal(user_id=principal.user_id)
            row = await self.repository.publish(owner_user_id=current.user_id, **form.model_dump())
            if row is None:
                raise VacancyPublicationError("Choose an active profession and a city in the selected country.")
            result = VacancyPublicationResult(id=row.id, row_version=row.row_version)
            await self.session.commit()
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise VacancyAccessError("Marketplace user is unavailable.") from None
            raise
        return result

    async def search(self, *, principal, filters, page=0, limit=20):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise VacancyAccessError("Marketplace user is unavailable.")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Invalid vacancy page size.")
        if type(page) is not int or not 0 <= page <= (2**63 - 1) // limit:
            raise ValueError("Invalid vacancy page.")
        selection = VacancyFilters.model_validate(filters)
        rows = await self.repository.search(**selection.model_dump(), offset=page * limit, limit=limit + 1)
        return VacancyPage(
            items=tuple(VacancyItem.model_validate(dict(row)) for row in rows[:limit]),
            next_page=page + 1 if len(rows) > limit else None,
        )

    async def list_owned(self, *, principal, language, page=0, limit=5):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise VacancyAccessError("Marketplace user is unavailable.")
        if language not in ("uk", "ru", "en", "pt", "pl", "de", "nl"):
            raise ValueError("Invalid vacancy language.")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("Invalid vacancy page size.")
        if type(page) is not int or not 0 <= page <= (2**63 - 1) // limit:
            raise ValueError("Invalid vacancy page.")
        rows = await self.repository.list_owned(
            owner_user_id=principal.user_id, language=language, offset=page * limit, limit=limit + 1,
        )
        return OwnedVacancyPage(
            items=tuple(OwnedVacancyItem.model_validate(dict(row)) for row in rows[:limit]),
            next_page=page + 1 if len(rows) > limit else None,
        )

    async def change_owned(self, *, principal, vacancy_id, expected_row_version, fields=None):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise VacancyAccessError("Marketplace user is unavailable.")
        if type(expected_row_version) is not int or not 1 <= expected_row_version <= 2**63 - 1:
            raise ValueError("Invalid vacancy version.")
        changes = None if fields is None else VacancyPublication.model_validate(fields).model_dump()
        try:
            current = await self.identity.require_principal(user_id=principal.user_id)
            scope = {"vacancy_id": vacancy_id, "owner_user_id": current.user_id}
            existing = await self.repository.lock_owned(**scope)
            if existing is None:
                raise OwnedVacancyNotFound("Vacancy is unavailable.")
            if existing["row_version"] != expected_row_version:
                raise OwnedVacancyConflict("Vacancy version changed.")
            if changes is not None and all(existing[key] == value for key, value in changes.items()):
                result = VacancyPublicationResult(id=vacancy_id, row_version=expected_row_version)
            else:
                if expected_row_version == 2**63 - 1:
                    raise OwnedVacancyConflict("Vacancy version limit reached.")
                row = await self.repository.change_owned(
                    **scope, expected_row_version=expected_row_version, fields=changes,
                )
                if row is None:
                    if changes is None:
                        raise OwnedVacancyConflict("Vacancy changed.")
                    raise VacancyPublicationError("Choose an active profession and a city in the selected country.")
                result = VacancyPublicationResult(id=row.id, row_version=row.row_version)
            await self.session.commit()
        except (Exception, CancelledError) as error:
            with suppress(Exception):
                await self.session.rollback()
            if isinstance(error, ApiIdentityAccessError):
                raise VacancyAccessError("Marketplace user is unavailable.") from None
            raise
        return result
