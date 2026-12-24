"""Publish and search marketplace vacancies without a selected organization."""
import re
from asyncio import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from database.repositories.marketplace_job_vacancies import MarketplaceJobVacancyRepository
from services.api_identity import ApiIdentityAccessError
from services.api_platform_principal import ApiPlatformPrincipal, build_api_platform_principal_service
from services.marketplace_rental_geography import localized_country_options
from services.marketplace_rental_search import RentalListingLanguage
from services.platform_currency_catalog import PlatformCurrencyCodeError, require_platform_currency


class VacancyAccessError(PermissionError):
    pass


class VacancyPublicationError(ValueError):
    pass


class VacancySalaryError(VacancyPublicationError):
    pass


class OwnedVacancyNotFound(ValueError):
    pass


class OwnedVacancyConflict(ValueError):
    pass


class VacancyFiltersBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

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


REMOTE_SCOPE_FIELDS = frozenset(("remote_scope", "remote_country_id"))
VACANCY_EDIT_PRESERVE_FIELDS = REMOTE_SCOPE_FIELDS | {"company_name", "work_schedule_code"}
VacancyScheduleCode = Literal["full_time", "part_time"]


class VacancyCriteria(VacancyFiltersBase):
    work_mode: Literal["office", "hybrid", "remote"] = "office"
    remote_scope: Literal["any_country", "country"] | None = None
    remote_country_id: UUID | None = None

    @model_validator(mode="after")
    def check_location(self):
        if self.work_mode == "remote":
            if self.country_id is not None or self.city_id is not None:
                raise ValueError("Remote vacancies do not use a workplace city.")
            if (self.remote_scope == "country") != (self.remote_country_id is not None):
                raise ValueError("A country restriction requires exactly one country.")
        else:
            if self.country_id is None or self.city_id is None:
                raise ValueError("On-site and hybrid vacancies require a country and a city.")
            if self.remote_scope is not None or self.remote_country_id is not None:
                raise ValueError("Remote geography is available only for remote vacancies.")
        return self


class VacancyFilters(VacancyFiltersBase):
    work_mode: Literal["office", "remote", "all", "on_site", "hybrid"] = "office"
    candidate_country_id: UUID | None = None
    language: RentalListingLanguage | None = None
    title_query: str | None = Field(default=None, max_length=160)
    role_query: str | None = Field(default=None, max_length=160)
    schedule_query: str | None = Field(default=None, max_length=300)
    work_schedule_code: VacancyScheduleCode | None = None
    min_salary: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False, max_digits=120)
    salary_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    salary_period: Literal["hour", "day", "week", "month", "year"] | None = None

    @model_validator(mode="after")
    def check_salary_filter(self):
        fields = (self.min_salary, self.salary_currency, self.salary_period)
        supplied = sum(value is not None for value in fields)
        if supplied not in (0, len(fields)):
            raise ValueError("Use a minimum salary, currency and pay period together.")
        if self.salary_currency is not None:
            require_platform_currency(self.salary_currency)
        return self

    @model_validator(mode="after")
    def check_search_location(self):
        if self.candidate_country_id is not None and self.work_mode != "remote":
            raise ValueError("Candidate country is available only for remote search.")
        if self.work_mode == "office" and (self.country_id is None or self.city_id is None):
            raise ValueError("Office search requires a country and a city.")
        if self.work_mode == "remote" and (self.country_id is not None or self.city_id is not None):
            raise ValueError("Remote search does not use a country or city.")
        if self.city_id is not None and self.country_id is None:
            raise ValueError("Select the city's country.")
        return self

    @field_validator("title_query", "role_query", "schedule_query", mode="before")
    @classmethod
    def trim_search_query(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or "\x00" in value or not value.strip():
            raise ValueError("Invalid vacancy search text.")
        return value.strip()


_SALARY_AMOUNT = r"(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:[.,][0-9]+)?"
_SALARY_RANGE = rf"{_SALARY_AMOUNT}(?: ?[-–—] ?{_SALARY_AMOUNT})?"
_SALARY_CURRENCY = r"[A-Za-z]{3}|€"
_SALARY_PATTERN = re.compile(
    rf"(?:(?P<prefix>{_SALARY_CURRENCY}) ?(?P<prefix_range>{_SALARY_RANGE})"
    rf"|(?P<suffix_range>{_SALARY_RANGE}) ?(?P<suffix>{_SALARY_CURRENCY}))"
    r"(?: ?/ *| +)(?P<period>.+)"
)
_SALARY_PERIOD_ALIASES = {
    "hour": (
        "hour", "per hour", "hourly", "година", "годину", "за годину", "на годину",
        "час", "за час", "в час", "hora", "por hora", "godz", "godzinę", "za godzinę",
        "stunde", "pro stunde", "uur", "per uur",
    ),
    "day": (
        "day", "per day", "daily", "день", "за день", "на день", "в день",
        "dia", "día", "por dia", "por día", "dzień", "za dzień", "tag", "pro tag", "dag", "per dag",
    ),
    "week": (
        "week", "per week", "weekly", "тиждень", "на тиждень", "за тиждень", "неделя", "в неделю", "за неделю",
        "semana", "por semana", "tydzień", "tygodniowo", "woche", "pro woche",
    ),
    "month": (
        "month", "per month", "monthly", "місяць", "на місяць", "за місяць",
        "месяц", "в месяц", "за месяц", "mês", "por mês", "mes", "por mes",
        "miesiąc", "miesięcznie", "monat", "pro monat", "maand", "per maand",
    ),
    "year": (
        "year", "per year", "yearly", "рік", "на рік", "за рік", "в год", "за год",
        "ano", "por ano", "año", "por año", "rok", "rocznie", "jahr", "pro jahr", "jaar", "per jaar",
    ),
}
_SALARY_PERIODS = {alias: period for period, aliases in _SALARY_PERIOD_ALIASES.items() for alias in aliases}
_EMPTY_SALARY_FILTER = dict.fromkeys(("salary_min_amount", "salary_currency", "salary_period", "salary_filter_source"))
_SALARY_CURRENCY_SYMBOLS = {"€": "EUR"}


def salary_search_values(value):
    if not isinstance(value, str) or len(value) > 120:
        return None
    match = _SALARY_PATTERN.fullmatch(" ".join(value.split()))
    if match is None:
        return None
    period = _SALARY_PERIODS.get(match["period"].casefold())
    if period is None:
        return None
    currency_token = match["prefix"] or match["suffix"]
    currency = _SALARY_CURRENCY_SYMBOLS.get(currency_token, currency_token.upper())
    try:
        require_platform_currency(currency)
    except PlatformCurrencyCodeError:
        return None
    amount_range = match["prefix_range"] or match["suffix_range"]
    amount = re.match(_SALARY_AMOUNT, amount_range).group()
    return {
        "salary_min_amount": Decimal(amount.replace(" ", "").replace(",", ".")),
        "salary_currency": currency,
        "salary_period": period,
        "salary_filter_source": value,
    }


def salary_has_terms(value):
    return salary_search_values(value) is not None


def normalize_vacancy_company(value):
    if not isinstance(value, str) or any(
        ord(char) < 32 or 127 <= ord(char) <= 159 or char in "\u2028\u2029" for char in value
    ):
        raise ValueError("Enter a company name on one line.")
    name = value.strip()
    if not 1 <= len(name) <= 160:
        raise ValueError("Company name must be between 1 and 160 characters.")
    return name


class VacancyPublication(VacancyCriteria):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=4000)
    company_name: str | None = Field(default=None, min_length=1, max_length=160)
    salary_text: str | None = Field(default=None, min_length=1, max_length=120)
    work_schedule: str | None = Field(default=None, min_length=1, max_length=300)
    work_schedule_code: VacancyScheduleCode | None = None
    experience_years: int | None = Field(default=None, strict=True, ge=0, le=2**31 - 1)

    @model_validator(mode="after")
    def check_profession(self):
        if self.profession_id is not None and self.profession_text is not None:
            raise ValueError("Provide at most one profession name or dictionary identifier.")
        return self

    @field_validator("company_name", mode="before")
    @classmethod
    def validate_company_name(cls, value):
        return None if value is None else normalize_vacancy_company(value)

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
    work_mode: Literal["office", "hybrid", "remote"]
    remote_scope: Literal["any_country", "country"] | None = None
    remote_country_id: UUID | None = None
    remote_country_name: str | None = None
    country_id: UUID | None
    city_id: UUID | None
    profession_id: UUID | None
    country_name: str | None = None
    city_name: str | None = None
    profession_name: str | None
    title: str
    description: str
    company_name: str | None = None
    salary_text: str | None
    work_schedule: str | None
    work_schedule_code: VacancyScheduleCode | None = None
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


def localize_vacancy_countries(row, language):
    item = dict(row)
    if language is not None:
        for prefix in ("country", "remote_country"):
            code = item.pop(f"{prefix}_code")
            translation = item.pop(f"{prefix}_translation")
            if code is not None:
                country = {
                    "id": item[f"{prefix}_id"], "name": item[f"{prefix}_name"],
                    "code": code, "translated_name": translation,
                }
                label, = localized_country_options((country,), language=language, query=None, offset=0, limit=1)
                item[f"{prefix}_name"] = label["name"]
    return item


class MarketplaceJobVacancyService:
    def __init__(self, session, *, repository=None, identity=None):
        self.session = session
        self.repository = MarketplaceJobVacancyRepository(session) if repository is None else repository
        self.identity = build_api_platform_principal_service(session=session) if identity is None else identity

    async def publish(self, *, principal, fields):
        if not isinstance(principal, ApiPlatformPrincipal):
            raise VacancyAccessError("Marketplace user is unavailable.")
        form = VacancyPublication.model_validate(fields)
        salary_values = salary_search_values(form.salary_text)
        if form.salary_text is not None and salary_values is None:
            raise VacancySalaryError("Salary must specify a currency and pay period.")
        try:
            current = await self.identity.require_principal(user_id=principal.user_id)
            row = await self.repository.publish(
                owner_user_id=current.user_id, **form.model_dump(), **(salary_values or _EMPTY_SALARY_FILTER),
            )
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
        items = []
        for row in rows[:limit]:
            item = localize_vacancy_countries(row, selection.language)
            if not salary_has_terms(item["salary_text"]):
                item["salary_text"] = None
            items.append(VacancyItem.model_validate(item))
        return VacancyPage(items=tuple(items), next_page=page + 1 if len(rows) > limit else None)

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
            items=tuple(
                OwnedVacancyItem.model_validate(localize_vacancy_countries(row, language))
                for row in rows[:limit]
            ),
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
            if (
                changes is not None and changes["work_mode"] == existing["work_mode"] == "remote"
                and not REMOTE_SCOPE_FIELDS.intersection(fields)
            ):
                changes.update({key: existing[key] for key in REMOTE_SCOPE_FIELDS})
            if changes is not None:
                if "company_name" not in fields:
                    changes["company_name"] = existing["company_name"]
                if "work_schedule_code" not in fields and changes["work_schedule"] == existing["work_schedule"]:
                    changes["work_schedule_code"] = existing["work_schedule_code"]
                salary = changes["salary_text"]
                salary_values = salary_search_values(salary)
                if salary is not None and salary_values is None:
                    previous_salary = existing["salary_text"]
                    if previous_salary is None or salary != previous_salary.strip():
                        raise VacancySalaryError("Salary must specify a currency and pay period.")
                    changes["salary_text"] = previous_salary
            if changes is not None and all(existing[key] == value for key, value in changes.items()):
                result = VacancyPublicationResult(id=vacancy_id, row_version=expected_row_version)
            else:
                if expected_row_version == 2**63 - 1:
                    raise OwnedVacancyConflict("Vacancy version limit reached.")
                if changes is not None:
                    changes.update(salary_values or _EMPTY_SALARY_FILTER)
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

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_VACANCY_SEARCH_MODES_V1

# MARKETPLACE_VACANCY_ROLE_QUERY_V1

# MARKETPLACE_JOB_ARRANGEMENT_BACKEND_V1

# MARKETPLACE_JOB_SALARY_AND_DATE_V1

# MARKETPLACE_JOB_SALARY_CURRENCY_POSITION_V1

# MARKETPLACE_JOB_COMPANY_V1

# MARKETPLACE_JOB_SCHEDULE_SEARCH_V1

# MARKETPLACE_JOB_SALARY_FILTER_API_V1

# MARKETPLACE_JOB_SCHEDULE_CHOICE_API_V1

# MARKETPLACE_VACANCY_LOCALIZED_GEOGRAPHY_V1
