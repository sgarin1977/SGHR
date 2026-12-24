from dataclasses import dataclass
import re
from uuid import UUID

from database.repositories.legal import LegalRepository
from database.repositories.event import EventRepository
from database.repositories.geo_repository import (
    GeoRepository,
)
from database.repositories.rate_limit import RateLimitRepository
from database.repositories.specialist import SpecialistRepository
from database.repositories.reviews import ReviewRepository
from database.repositories.search import PublishedSpecialistService
from services.legal import LegalService, MissingLegalDocumentError
from services.rate_limit import RateLimitError, RateLimitService
from services.geo_service import (
    GeoService,
    SavedGeoPlace,
)
from services.geo_provider import GeoPlaceCandidate
from database.repositories.user import UserRepository
from services.user import UserService
from services.specialist_service_delivery import DELIVERY_KEY, ServiceDelivery, read_service_delivery
from database.repositories.contact import (
    ContactChatRepository,
)
MAX_SPECIALIST_CATEGORIES = 3
MAX_PROFESSIONS_PER_CATEGORY = 3

class SpecialistRegistrationError(Exception):
    pass

class ProfessionalCabinetAlreadyExistsError(
    SpecialistRegistrationError
):
    pass

@dataclass(frozen=True)
class SpecialistTextSearchQuery:
    original_query: str
    profession_query: str
    city_id: UUID | None = None
    city_name: str | None = None
    country_id: UUID | None = None
    country_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    unresolved_city: str | None = None

@dataclass(frozen=True)
class SearchCategorySelectionResult:
    category_id: UUID
    category_name: str

@dataclass(frozen=True)
class SearchCategoryOption:
    id: UUID
    name: str

@dataclass(frozen=True)
class SearchProfessionSelectionResult:
    profession_id: UUID
    profession_name: str
    category_id: UUID

@dataclass(frozen=True)
class SearchProfessionOption:
    id: UUID
    category_id: UUID
    name: str

@dataclass(frozen=True)
class SpecialistTextSearchResult:
    parsed_query: SpecialistTextSearchQuery
    professions: tuple[SearchProfessionOption, ...]
    task_code: str | None = None
    service_title_query: str | None = None


@dataclass
class SpecialistRegistrationData:
    tenant_id: UUID
    user_id: UUID
    category_id: UUID
    profession_id: UUID
    country_id: UUID | None
    city_id: UUID | None
    display_name: str
    short_description: str
    full_description: str | None = None
    price_from: float | None = None
    price_to: float | None = None
    currency: str = "EUR"
    price_unit: str = "service"
    latitude: float | None = None
    longitude: float | None = None
    service_radius_km: int = 0
    languages: list[str] | None = None
    service_title: str | None = None
    service_description: str | None = None
    contact_text: str | None = None
    contact_visibility: str = "platform_only"
    allow_requests: bool = True
    language: str = "ru"
    work_format: str = "mixed"

@dataclass
class SpecialistProfileUpdateData:
    tenant_id: UUID
    user_id: UUID
    specialist_id: UUID
    display_name: str | None = None
    short_description: str | None = None
    contact_text: str | None = None
    category_id: UUID | None = None
    profession_id: UUID | None = None
    country_id: UUID | None = None
    city_id: UUID | None = None
    latitude: float | None = None
    longitude: float | None = None
    service_radius_km: int | None = None
    clear_city: bool = False
    clear_coordinates: bool = False

@dataclass(frozen=True)
class SpecialistProfileUpdateResult:
    specialist_id: UUID
    changed: bool

@dataclass(frozen=True)
class SpecialistActiveCabinetProfile:
    specialist_id: UUID
    professional_cabinet_id: UUID
    display_name: str
    profession_name: str
    location: str
    description: str | None
    moderation_status: str
    availability_status: str
    work_format: str
    rating: float
    reviews_count: int
    published_services: tuple[PublishedSpecialistService, ...] = ()

@dataclass(frozen=True)
class ProfessionalCabinetOption:
    id: UUID
    profession_name: str
    moderation_status: str
    availability_status: str
    is_selected: bool

@dataclass
class SpecialistServiceItemData:
    tenant_id: UUID
    user_id: UUID
    specialist_id: UUID
    title: str
    description: str
    price_from: float | None = None
    price_to: float | None = None
    currency: str = "EUR"
    category_id: UUID | None = None
    profession_id: UUID | None = None
    service_id: UUID | None = None
    status: str | None = None
    expected_cabinet_id: UUID | None = None
    new_service_id: UUID | None = None
    delivery: ServiceDelivery | None = None

@dataclass(frozen=True)
class SpecialistServiceEditData:
    service_id: UUID
    category_id: UUID | None
    profession_id: UUID | None
    title: str
    description: str
    price_from: float | None
    price_to: float | None
    currency: str
    professional_cabinet_id: UUID | None = None
    status: str = "active"
    delivery: ServiceDelivery | None = None

@dataclass(frozen=True)
class SpecialistSkillOption:
    id: UUID
    name: str


@dataclass(frozen=True)
class SpecialistSkillsEditData:
    skills: tuple[
        SpecialistSkillOption,
        ...,
    ]
    selected_ids: tuple[UUID, ...]

TEXT_CITY_ALIASES = {
    "кашкайше": ("cascais", "кашкайш"),
    "кашкаїші": ("cascais", "кашкайш", "кашкаїш"),
    "кашкайші": ("cascais", "кашкайш"),
    "сезимбре": ("sesimbra", "сезимбра", "сезімбра"),
    "сезімбрі": ("sesimbra", "сезимбра", "сезімбра"),
    "сезимбра": ("sesimbra", "сезимбра", "сезімбра"),
    "сезімбра": ("sesimbra", "сезимбра", "сезімбра"),
}
TEXT_CITY_MARKER = re.compile(r"\s+(?:в|во|у|in|em|no|na)\s+", re.IGNORECASE)
TEXT_TASKS = (
    (
        "laminate",
        re.compile(r"\b(?:ламинат\w*|ламінат\w*|laminad[oa]s?)\b", re.IGNORECASE),
        ("ламинат", "ламінат", "laminado", "укладчик напольных покрытий", "укладання підлогових покриттів"),
    ),
    (
        "pest",
        re.compile(r"\b(?:таракан\w*|тарган\w*|baratas?|desinsetiza\w*)\b", re.IGNORECASE),
        ("дезинсек", "дезінсек", "desinsetização", "baratas"),
    ),
)


def specialist_city_names(city: str) -> tuple[str, ...]:
    normalized = city.strip().casefold()
    aliases = TEXT_CITY_ALIASES.get(normalized, ())
    if re.fullmatch(r"[а-яёіїєґ -]+", normalized) and normalized[-1:] in {"е", "і", "и"}:
        stem = normalized[:-1]
        return (normalized, *aliases, stem, stem + "а", stem + "я", stem + "ь", stem + "й")
    return (normalized, *aliases)


class SpecialistSearchTextService:
    def __init__(self, repository: SpecialistRepository):
        self.repository = repository

    async def parse_text_query(
        self,
        query: str,
        *,
        language: str = "ru",
    ) -> SpecialistTextSearchQuery:
        original_query = (query or "").strip()
        profession_query = original_query

        place_markers = list(TEXT_CITY_MARKER.finditer(original_query))
        place = place_markers[-1] if place_markers else None
        if place:
            city_query = original_query[place.end():].strip(" ,.;:!?")
            city = await self.repository.find_active_city_in_text(
                city_query, exact_names=specialist_city_names(city_query),
            )
            profession_query = original_query[:place.start()].strip()
        else:
            city = await self.repository.find_active_city_in_text(original_query)

        if city:

            city_names = [
                city.name,
                city.name_ru,
                city.name_en,
                city.name_pt,
                city.name_uk,
                city.name_pl,
                city.name_de,
                city.name_nl,
            ]
            for city_name in city_names:
                if city_name:
                    profession_query = self._remove_city_from_query(
                        profession_query,
                        city_name,
                    )

            profession_query = self._cleanup_profession_query(profession_query)
            country = await self.repository.get_active_country(city.country_id)

            return SpecialistTextSearchQuery(
                original_query=original_query,
                profession_query=profession_query,
                city_id=city.id,
                city_name=_localized_model_name(city, language),
                country_id=city.country_id,
                country_name=_localized_model_name(country, language) if country else None,
                latitude=float(city.latitude) if city.latitude is not None else None,
                longitude=float(city.longitude) if city.longitude is not None else None,
            )

        return SpecialistTextSearchQuery(
            original_query=original_query,
            profession_query=profession_query,
            unresolved_city=city_query if place else None,
        )

    async def search(
        self,
        query: str,
        *,
        language: str = "ru",
        limit: int = 10,
    ) -> SpecialistTextSearchResult:
        parsed_query = await self.parse_text_query(
            query,
            language=language,
        )
        task = next((task for task in TEXT_TASKS if task[1].search(parsed_query.profession_query)), None)
        lookup = parsed_query.original_query if parsed_query.unresolved_city else parsed_query.profession_query
        professions = await self.search_profession_options(lookup, language=language, limit=limit)
        if parsed_query.unresolved_city and not professions and lookup != parsed_query.profession_query:
            professions = await self.search_profession_options(
                parsed_query.profession_query, language=language, limit=limit,
            )
        if task and not professions:
            for term in task[2]:
                professions = await self.search_profession_options(term, language=language, limit=limit)
                if professions:
                    break
        return SpecialistTextSearchResult(
            parsed_query=parsed_query,
            professions=professions,
            task_code=task[0] if task and professions else None,
        )

    async def search_profession_options(
        self, query: str, *, language: str, limit: int,
    ) -> tuple[SearchProfessionOption, ...]:
        professions = await self.repository.search_professions_by_text(query, limit=limit)
        return tuple(
            SearchProfessionOption(
                id=profession.id, category_id=profession.category_id,
                name=_localized_model_name(profession, language),
            )
            for profession in professions
        )

    def _remove_city_from_query(self, query: str, city_name: str) -> str:
        normalized = query

        for prefix in (
            " в ",
            " во ",
            " у ",
            " in ",
            " em ",
        ):
            normalized = normalized.replace(
                f"{prefix}{city_name}",
                " ",
            )
            normalized = normalized.replace(
                f"{prefix}{city_name.lower()}",
                " ",
            )

        normalized = normalized.replace(city_name, " ")
        normalized = normalized.replace(city_name.lower(), " ")
        return normalized

    def _cleanup_profession_query(self, query: str) -> str:
        words = [
            word.strip(" ,.;:!?")
            for word in (query or "").split()
        ]
        words = [
            word
            for word in words
            if word.lower() not in {"в", "во", "у", "in", "em"}
        ]
        return " ".join(words).strip()

def build_specialist_text_search_service(session):
    return SpecialistSearchTextService(SpecialistRepository(session))


class SpecialistSearchSelectionService:
    def __init__(
        self,
        repository: SpecialistRepository,
    ):
        self.repository = repository
        self.events = EventRepository(repository.session)

    async def list_active_categories(
        self,
        *,
        language: str,
        limit: int = 100,
    ) -> list[SearchCategoryOption]:
        categories = await (
            self.repository.list_active_categories(
                limit=limit
            )
        )

        return [
            SearchCategoryOption(
                id=category.id,
                name=_localized_model_name(
                    category,
                    language,
                ),
            )
            for category in categories
        ]

    async def select_category(
        self,
        *,
        category_id: UUID,
        language: str,
        tenant_id: UUID | None = None,
        user_id: UUID | None = None,
    ) -> SearchCategorySelectionResult | None:
        category = await self.repository.get_active_category(
            category_id
        )

        if not category:
            return None

        category_name = _localized_model_name(
            category,
            language,
        )

        if tenant_id and user_id:
            try:
                await self.events.create_event(
                    event_type="category_selected",
                    tenant_id=tenant_id,
                    user_id=user_id,
                    entity_type="specialist_category",
                    entity_id=category.id,
                    payload={
                        "category_name": category_name,
                    },
                    platform="telegram",
                )
                await self.repository.session.commit()
            except Exception:
                await self.repository.session.rollback()
                raise

        return SearchCategorySelectionResult(
            category_id=category.id,
            category_name=category_name,
        )

    async def list_profession_options(
        self,
        *,
        category_id: UUID | None,
        language: str,
        limit: int = 100,
    ) -> list[SearchProfessionOption]:
        if category_id is not None:
            professions = await (
                self.repository
                .list_active_professions_by_category(
                    category_id,
                    limit=limit,
                )
            )
        else:
            professions = await (
                self.repository
                .list_active_professions(
                    limit=limit
                )
            )

        return [
            SearchProfessionOption(
                id=profession.id,
                category_id=(
                    profession.category_id
                ),
                name=_localized_model_name(
                    profession,
                    language,
                ),
            )
            for profession in professions
        ]

    async def select_profession(
        self,
        *,
        profession_id: UUID,
        category_id: UUID | None,
        language: str,
        tenant_id: UUID | None = None,
        user_id: UUID | None = None,
    ) -> SearchProfessionSelectionResult | None:
        profession = (
            await self.repository.get_active_profession(
                profession_id
            )
        )

        if not profession:
            return None

        if (
            category_id is not None
            and profession.category_id != category_id
        ):
            return None

        profession_name = _localized_model_name(
            profession,
            language,
        )

        if tenant_id and user_id:
            try:
                await self.events.create_event(
                    event_type="profession_selected",
                    tenant_id=tenant_id,
                    user_id=user_id,
                    entity_type="profession",
                    entity_id=profession.id,
                    payload={
                        "profession_name": profession_name,
                        "category_id": str(
                            profession.category_id
                        ),
                    },
                    platform="telegram",
                )
                await self.repository.session.commit()
            except Exception:
                await self.repository.session.rollback()
                raise

        return SearchProfessionSelectionResult(
            profession_id=profession.id,
            profession_name=profession_name,
            category_id=profession.category_id,
        )

def _localized_model_name(item, language: str) -> str:
    if not item:
        return "-"

    return (
        getattr(item, f"name_{language}", None)
        or getattr(item, "name", None)
        or "-"
    )

@dataclass(frozen=True)
class SpecialistCabinetContext:
    user_found: bool
    specialist_found: bool
    profession_names: tuple[str, ...]
    status: str | None
    unread_count: int
    show_role_switch: bool
    show_moderation: bool
    availability_status: str | None = None
    other_unread_count: int = 0
    active_order_count: int = 0

class SpecialistService:
    def __init__(
        self,
        repository: SpecialistRepository,
        rate_limit_service: RateLimitService | None = None,
        *,
        webhook_publisher=None,
    ):
        self.repository = repository
        self.webhook_publisher = webhook_publisher
        if rate_limit_service is not None:
            self.rate_limit_service = rate_limit_service
        elif hasattr(repository, "session"):
            self.rate_limit_service = RateLimitService(
                RateLimitRepository(repository.session)
            )
        else:
            self.rate_limit_service = None

    async def list_professional_cabinet_options(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        language: str,
    ) -> tuple[
        ProfessionalCabinetOption,
        ...,
    ]:
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        rows = await (
            self.repository
            .list_active_professional_cabinets(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )

        return tuple(
            ProfessionalCabinetOption(
                id=cabinet.id,
                profession_name=(
                    _localized_model_name(
                        profession,
                        language,
                    )
                    or cabinet.title
                    or "-"
                ),
                moderation_status=(
                    cabinet.moderation_status
                ),
                availability_status=(
                    cabinet.availability_status
                ),
                is_selected=(
                    cabinet.id
                    == specialist
                    .active_professional_cabinet_id
                ),
            )
            for cabinet, profession in rows
        )

    async def list_professional_cabinet_categories(
        self,
        *,
        language: str,
        limit: int = 50,
    ) -> tuple[SearchCategoryOption, ...]:
        categories = (
            await self.repository.list_active_categories(
                limit=limit,
            )
        )

        return tuple(
            SearchCategoryOption(
                id=category.id,
                name=(
                    _localized_model_name(
                        category,
                        language,
                    )
                    or "-"
                ),
            )
            for category in categories
        )

    async def list_professional_cabinet_professions(
        self,
        *,
        category_id: UUID,
        language: str,
        limit: int = 50,
    ) -> tuple[SearchProfessionOption, ...]:
        category = await self.repository.get_active_category(
            category_id
        )
        if not category:
            raise SpecialistRegistrationError(
                "Category not found or inactive."
            )

        professions = await (
            self.repository
            .list_active_professions_by_category(
                category_id,
                limit=limit,
            )
        )

        return tuple(
            SearchProfessionOption(
                id=profession.id,
                category_id=profession.category_id,
                name=(
                    _localized_model_name(
                        profession,
                        language,
                    )
                    or profession.name
                ),
            )
            for profession in professions
        )

    async def switch_active_professional_cabinet(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        platform: str = "telegram",
    ) -> bool:
        platform = (
            platform or "telegram"
        ).strip().lower()

        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        previous_cabinet_id = (
            specialist.active_professional_cabinet_id
        )

        if (
            previous_cabinet_id
            == professional_cabinet_id
        ):
            return False

        try:
            cabinet = await (
                self.repository
                .set_active_professional_cabinet(
                    tenant_id=tenant_id,
                    specialist_id=specialist_id,
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                )
            )

            if not cabinet:
                raise SpecialistRegistrationError(
                    "Professional cabinet not found."
                )

            await EventRepository(
                self.repository.session
            ).create_event(
                event_type="professional_cabinet_switched",
                tenant_id=tenant_id,
                user_id=user_id,
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "specialist_id": str(
                        specialist_id
                    ),
                    "previous_cabinet_id": (
                        str(previous_cabinet_id)
                        if previous_cabinet_id
                        else None
                    ),
                    "active_cabinet_id": str(
                        cabinet.id
                    ),
                },
                platform=platform,
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return True

    async def submit_active_professional_cabinet_for_moderation(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
    ) -> bool:
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = await (
            self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        previous_status = (
            cabinet.moderation_status or "draft"
        )

        if previous_status == "pending_moderation":
            return False

        if previous_status not in {
            "draft",
            "rejected",
        }:
            raise SpecialistRegistrationError(
                "Professional cabinet cannot be submitted "
                "from its current moderation status."
            )

        try:
            await self.repository.update_professional_cabinet_moderation_status(
                cabinet=cabinet,
                moderation_status="pending_moderation",
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                event_type=(
                    "professional_cabinet_submitted"
                ),
                tenant_id=tenant_id,
                user_id=user_id,
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "specialist_id": str(
                        specialist_id
                    ),
                    "previous_status": previous_status,
                    "status": "pending_moderation",
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return True

    async def create_professional_cabinet(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        category_id: UUID,
        profession_id: UUID,
        language: str,
        platform: str = "telegram",
    ) -> ProfessionalCabinetOption:
        platform = (
            platform or "telegram"
        ).strip().lower()

        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        category = await self.repository.get_active_category(
            category_id
        )
        if not category:
            raise SpecialistRegistrationError(
                "Category not found or inactive."
            )

        profession = (
            await self.repository.get_active_profession(
                profession_id
            )
        )
        if not profession:
            raise SpecialistRegistrationError(
                "Profession not found or inactive."
            )

        if profession.category_id != category.id:
            raise SpecialistRegistrationError(
                "Profession does not belong to selected category."
            )

        existing_cabinet = await (
            self.repository
            .get_professional_cabinet_by_profession(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                profession_id=profession_id,
            )
        )

        if (
            existing_cabinet
            and existing_cabinet.is_active
        ):
            raise ProfessionalCabinetAlreadyExistsError(
                "Professional cabinet already exists."
            )

        profession_name = (
            _localized_model_name(
                profession,
                language,
            )
            or profession.name
        )

        try:
            if existing_cabinet:
                cabinet = await (
                    self.repository
                    .restore_professional_cabinet(
                        cabinet=existing_cabinet,
                        category_id=category.id,
                        title=profession_name,
                    )
                )
                event_type = (
                    "professional_cabinet_restored"
                )
            else:
                cabinet = await (
                    self.repository
                    .create_professional_cabinet(
                        tenant_id=tenant_id,
                        specialist_id=specialist_id,
                        category_id=category.id,
                        profession_id=profession.id,
                        title=profession_name,
                    )
                )
                event_type = (
                    "professional_cabinet_created"
                )

            await (
                self.repository
                .ensure_specialist_profession_relation(
                    specialist_id=specialist_id,
                    category_id=category.id,
                    profession_id=profession.id,
                )
            )

            selected_cabinet = await (
                self.repository
                .set_active_professional_cabinet(
                    tenant_id=tenant_id,
                    specialist_id=specialist_id,
                    professional_cabinet_id=cabinet.id,
                )
            )
            if not selected_cabinet:
                raise SpecialistRegistrationError(
                    "Unable to select professional cabinet."
                )

            await EventRepository(
                self.repository.session
            ).create_event(
                event_type=event_type,
                tenant_id=tenant_id,
                user_id=user_id,
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "specialist_id": str(
                        specialist_id
                    ),
                    "category_id": str(
                        category.id
                    ),
                    "profession_id": str(
                        profession.id
                    ),
                },
                platform=platform,
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return ProfessionalCabinetOption(
            id=cabinet.id,
            profession_name=profession_name,
            moderation_status=(
                cabinet.moderation_status
            ),
            availability_status=(
                cabinet.availability_status
            ),
            is_selected=True,
        )

    async def record_cabinet_opened(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        status: str,
        unread_count: int,
    ) -> None:
        try:
            await UserRepository(self.repository.session).remember_telegram_cabinet(
                user_id=user_id, tenant_id=tenant_id, cabinet_id=professional_cabinet_id,
            )
            await EventRepository(
                self.repository.session
            ).create_event(
                event_type="specialist_menu",
                tenant_id=tenant_id,
                user_id=user_id,
                entity_type="professional_cabinet",
                entity_id=professional_cabinet_id,
                payload={
                    "specialist_id": str(
                        specialist_id
                    ),
                    "status": status,
                    "unread_count": unread_count,
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

    async def open_specialist_cabinet(
        self,
        *,
        telegram_id: int | str,
        language: str,
    ) -> SpecialistCabinetContext:
        user_service = UserService(
            self.repository.session
        )

        user_context = await (
            user_service
            .get_specialist_context_by_telegram_id(
                telegram_id
            )
        )

        if not user_context:
            return SpecialistCabinetContext(
                user_found=False,
                specialist_found=False,
                profession_names=(),
                status=None,
                unread_count=0,
                show_role_switch=False,
                show_moderation=False,
            )

        specialist = user_context.specialist

        if not specialist:
            return SpecialistCabinetContext(
                user_found=True,
                specialist_found=False,
                profession_names=(),
                status=None,
                unread_count=0,
                show_role_switch=False,
                show_moderation=False,
            )

        role_context = (
            await user_service
            .get_role_switch_context(
                telegram_id,
                language,
            )
        )

        available_roles = (
            role_context.available_roles
            if role_context
            else []
        )

        unread_count = 0

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=user_context.tenant_id,
                specialist_id=specialist.id,
            )
        )

        if not cabinet:
            return SpecialistCabinetContext(
                user_found=True,
                specialist_found=False,
                profession_names=(),
                status=None,
                unread_count=unread_count,
                show_role_switch=(
                    len(available_roles) > 1
                ),
                show_moderation=False,
            )
        chats = ContactChatRepository(self.repository.session)
        unread_count, other_unread_count = await chats.count_specialist_cabinet_unread(
            tenant_id=user_context.tenant_id,
            user_id=user_context.user.id,
            specialist_id=specialist.id,
            professional_cabinet_id=cabinet.id,
        )
        profession = (
            await self.repository
            .get_active_profession(
                cabinet.profession_id
            )
        )

        profession_name = (
            _localized_model_name(
                profession,
                language,
            )
            or cabinet.title
            or "-"
        )
        profession_names = (
            profession_name,
        )

        await self.record_cabinet_opened(
            tenant_id=user_context.tenant_id,
            user_id=user_context.user.id,
            specialist_id=specialist.id,
            professional_cabinet_id=(
                cabinet.id
            ),
            status=(
                cabinet.moderation_status
            ),
            unread_count=unread_count,
        )

        return SpecialistCabinetContext(
            user_found=True,
            specialist_found=True,
            profession_names=profession_names,
            status=(
                cabinet.moderation_status
            ),
            unread_count=unread_count,
            show_role_switch=(
                len(available_roles) > 1
            ),
            show_moderation=(
                cabinet.moderation_status
                != "approved"
            ),
            availability_status=cabinet.availability_status,
            other_unread_count=other_unread_count,
            active_order_count=await chats.count_active_service_orders_for_specialist_cabinet(
                tenant_id=user_context.tenant_id,
                specialist_user_id=user_context.user.id,
                specialist_id=specialist.id,
                professional_cabinet_id=cabinet.id,
            ),
        )

    async def list_service_items_page_for_cabinet(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        page: int,
        page_size: int,
        platform: str,
    ) -> tuple[int, list]:
        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )

        if (
            specialist is None
            or specialist.id != specialist_id
            or specialist.user_id != user_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet_row = await (
            self.repository
            .get_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
            )
        )

        if not cabinet_row:
            raise SpecialistRegistrationError(
                "Professional cabinet not found."
            )

        cabinet = cabinet_row[0]

        if (
            cabinet.id != professional_cabinet_id
            or cabinet.specialist_id
            != specialist_id
            or cabinet.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Professional cabinet not found."
            )

        normalized_page = max(0, page)
        normalized_page_size = max(
            1,
            page_size,
        )

        total, services = await (
            self.repository
            .list_specialist_services_page(
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
                limit=normalized_page_size,
                offset=(
                    normalized_page
                    * normalized_page_size
                ),
            )
        )

        try:
            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="service_list",
                entity_type=(
                    "professional_cabinet"
                ),
                entity_id=(
                    professional_cabinet_id
                ),
                payload={
                    "page": normalized_page,
                    "count": len(services),
                    "total": total,
                },
                platform=platform,
            )

            await (
                self.repository.session.commit()
            )
        except Exception:
            await (
                self.repository.session.rollback()
            )
            raise

        return total, services

    async def list_service_items_page_for_viewer(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        page: int,
        page_size: int,
        remember_cabinet: bool = False,
        group_by_status: bool = False,
    ) -> tuple[int, list]:
        specialist = await self.repository.get_by_user_id(
            user_id
        )

        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )
        cabinet = await (
            self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )

        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )
        normalized_page = max(0, page)
        normalized_page_size = max(1, page_size)

        total, services = (
            await self.repository
            .list_specialist_services_page(
                specialist_id=specialist_id,
                professional_cabinet_id=cabinet.id,
                limit=normalized_page_size,
                **({"group_by_status": True} if group_by_status else {}),
                offset=(
                    normalized_page
                    * normalized_page_size
                ),
            )
        )

        try:
            if remember_cabinet:
                await UserRepository(self.repository.session).remember_telegram_cabinet(
                    user_id=user_id, tenant_id=tenant_id, cabinet_id=cabinet.id,
                )
            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="service_list",
                entity_type="specialist",
                entity_id=specialist_id,
                payload={
                    "page": normalized_page,
                    "count": len(services),
                    "total": total,
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return total, services

    async def _require_specialist_consents(self, data: SpecialistRegistrationData) -> None:
        legal_service = LegalService(LegalRepository(self.repository.session))

        try:
            has_consents = await legal_service.has_required_specialist_consents(
                tenant_id=data.tenant_id,
                user_id=data.user_id,
                language=data.language or "ru",
            )
        except MissingLegalDocumentError as exc:
            raise SpecialistRegistrationError(
                f"Legal documents are not configured: {exc}"
            ) from exc

        if not has_consents:
            raise SpecialistRegistrationError("Legal consents are required.")

    async def list_profile_profession_names(
        self,
        *,
        specialist_id: UUID,
        language: str = "ru",
    ) -> list[str]:
        rows = await self.repository.list_active_specialist_professions(
            specialist_id=specialist_id,
        )

        return [
            _localized_model_name(profession, language)
            for _, _, profession in rows
        ]
    async def get_active_cabinet_location_parts(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
    ):
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        return await (
            self.repository
            .get_active_cabinet_location_parts(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )

    async def get_active_cabinet_profile(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        language: str,
        professional_cabinet_id: UUID | None = None,
    ) -> SpecialistActiveCabinetProfile | None:
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            return None

        if professional_cabinet_id:
            cabinet_context = await (
                self.repository
                .get_professional_cabinet(
                    tenant_id=tenant_id,
                    specialist_id=specialist_id,
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                )
            )

            if not cabinet_context:
                return None

            cabinet, profession = cabinet_context
        else:
            cabinet = await (
                self.repository
                .get_active_professional_cabinet(
                    tenant_id=tenant_id,
                    specialist_id=specialist_id,
                )
            )

            if not cabinet:
                return None

            profession = await (
                self.repository.get_active_profession(
                    cabinet.profession_id
                )
            )

        city, country = await (
            self.repository
            .get_active_cabinet_location_parts(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    cabinet.id
                ),
            )
        )

        location_parts = [
            _localized_model_name(
                item,
                language,
            )
            for item in (
                city,
                country,
            )
            if item
        ]

        reputation = await ReviewRepository(
            self.repository.session
        ).get_professional_cabinet_reputation(
            tenant_id=tenant_id,
            professional_cabinet_id=cabinet.id,
        )

        return SpecialistActiveCabinetProfile(
            specialist_id=specialist.id,
            professional_cabinet_id=cabinet.id,
            display_name=(
                specialist.display_name or "-"
            ),
            profession_name=(
                _localized_model_name(
                    profession,
                    language,
                )
                or "-"
            ),
            location=(
                ", ".join(location_parts)
                or "-"
            ),
            description=cabinet.description,
            moderation_status=(
                cabinet.moderation_status
            ),
            availability_status=(
                cabinet.availability_status
            ),
            work_format=cabinet.work_format,
            rating=(
                float(reputation.score)
                if reputation
                else 0.0
            ),
            reviews_count=(
                int(reputation.review_count)
                if reputation
                else 0
            ),
        )
    
    async def get_profile_profession_selections(
        self,
        *,
        specialist_id: UUID,
        language: str = "ru",
    ) -> list[dict[str, str]]:
        rows = await self.repository.list_active_specialist_professions(
            specialist_id=specialist_id,
        )

        return [
            {
                "category_id": str(category.id),
                "category_name": _localized_model_name(
                    category,
                    language,
                ),
                "profession_id": str(profession.id),
                "profession_name": _localized_model_name(
                    profession,
                    language,
                ),
            }
            for _, category, profession in rows
        ]

    async def list_active_categories_for_profile_editor(
        self,
        *,
        limit: int = 50,
    ):
        return await self.repository.list_active_categories(
            limit=limit,
        )

    async def replace_profile_professions(
        self,
        *,
        specialist_id: UUID | str,
        user_id: UUID | str,
        profession_selections: list[dict],
    ):
        return await self.repository.replace_specialist_professions(
            specialist_id=UUID(str(specialist_id)),
            user_id=UUID(str(user_id)),
            profession_selections=profession_selections,
        )

    async def create_pending_profile(self, data: SpecialistRegistrationData):
        await self._require_specialist_consents(data)

        existing = await self.repository.get_by_user_id(data.user_id)
        if existing:
            raise SpecialistRegistrationError("Specialist profile already exists for this user.")

        category = await self.repository.get_active_category(data.category_id)
        if not category:
            raise SpecialistRegistrationError("Category not found or inactive.")

        profession = await self.repository.get_active_profession(data.profession_id)
        if not profession:
            raise SpecialistRegistrationError("Profession not found or inactive.")

        if profession.category_id != data.category_id:
            raise SpecialistRegistrationError("Profession does not belong to selected category.")

        if data.country_id:
            country = await self.repository.get_active_country(data.country_id)
            if not country:
                raise SpecialistRegistrationError("Country not found or inactive.")

        if data.city_id:
            city = await self.repository.get_active_city(data.city_id)
            if not city:
                raise SpecialistRegistrationError("City not found or inactive.")

            if data.country_id and city.country_id != data.country_id:
                raise SpecialistRegistrationError("City does not belong to selected country.")

        display_name = data.display_name.strip()
        short_description = data.short_description.strip()
        full_description = data.full_description.strip() if data.full_description else None
        service_title = data.service_title.strip() if data.service_title else None
        service_description = data.service_description.strip() if data.service_description else None
        contact_text = data.contact_text.strip() if data.contact_text else None
        if service_title and len(service_title) < 3:
            raise SpecialistRegistrationError("Service title is too short.")

        if len(display_name) < 2:
            raise SpecialistRegistrationError("Display name is too short.")

        if len(short_description) < 20:
            raise SpecialistRegistrationError("Short description must be at least 20 characters.")

        if data.price_from is not None and data.price_from < 0:
            raise SpecialistRegistrationError("Price from cannot be negative.")

        if data.price_to is not None and data.price_to < 0:
            raise SpecialistRegistrationError("Price to cannot be negative.")

        if (
            data.price_from is not None
            and data.price_to is not None
            and data.price_to < data.price_from
        ):
            raise SpecialistRegistrationError("Price to cannot be lower than price from.")

        if not contact_text:
            raise SpecialistRegistrationError("Contact is required.")

        languages = data.languages or ["ru"]
        languages = [item.strip().lower()[:10] for item in languages if item and item.strip()]
        if not languages:
            languages = ["ru"]
        cabinet_title = (
            _localized_model_name(
                profession,
                data.language,
            )
            or profession.name
        )
        return await self.repository.create_specialist_profile(
            tenant_id=data.tenant_id,
            user_id=data.user_id,
            category_id=data.category_id,
            profession_id=data.profession_id,
            cabinet_title=cabinet_title,
            country_id=data.country_id,
            city_id=data.city_id,
            display_name=display_name,
            short_description=short_description,
            full_description=full_description,
            price_from=data.price_from,
            price_to=data.price_to,
            currency=(data.currency or "EUR")[:3].upper(),
            price_unit=data.price_unit or "service",
            latitude=data.latitude,
            longitude=data.longitude,
            service_radius_km=data.service_radius_km,
            languages=languages,
            service_title=service_title,
            service_description=service_description,
            contact_text=contact_text,
            contact_visibility=data.contact_visibility or "platform_only",
            allow_requests=data.allow_requests,
            work_format=data.work_format or "mixed",
        )
    
    async def update_profile(self, data: SpecialistProfileUpdateData):
        existing = await self.repository.get_by_user_id(data.user_id)
        if not existing or existing.id != data.specialist_id:
            raise SpecialistRegistrationError("Specialist profile not found.")

        if self.rate_limit_service is not None:
            try:
                await self.rate_limit_service.ensure_profile_edit_allowed(
                    tenant_id=data.tenant_id,
                    user_id=data.user_id,
                )
            except RateLimitError as exc:
                raise SpecialistRegistrationError(str(exc)) from exc

        display_name = data.display_name.strip() if data.display_name is not None else None
        short_description = (
            data.short_description.strip()
            if data.short_description is not None
            else None
        )
        contact_text = data.contact_text.strip() if data.contact_text is not None else None

        if display_name is not None and len(display_name) < 2:
            raise SpecialistRegistrationError("Display name is too short.")

        if short_description is not None and len(short_description) < 20:
            raise SpecialistRegistrationError("Short description must be at least 20 characters.")

        if contact_text is not None and len(contact_text) < 3:
            raise SpecialistRegistrationError("Contact is too short.")

        if data.category_id is not None:
            category = await self.repository.get_active_category(data.category_id)
            if not category:
                raise SpecialistRegistrationError("Category not found or inactive.")

        if data.profession_id is not None:
            profession = await self.repository.get_active_profession(data.profession_id)
            if not profession:
                raise SpecialistRegistrationError("Profession not found or inactive.")

            category_id = data.category_id or existing.category_id
            if profession.category_id != category_id:
                raise SpecialistRegistrationError("Profession does not belong to selected category.")

        if data.country_id:
            country = await self.repository.get_active_country(data.country_id)
            if not country:
                raise SpecialistRegistrationError("Country not found or inactive.")

        if data.city_id:
            city = await self.repository.get_active_city(data.city_id)
            if not city:
                raise SpecialistRegistrationError("City not found or inactive.")

            country_id = data.country_id or existing.country_id
            if country_id and city.country_id != country_id:
                raise SpecialistRegistrationError("City does not belong to selected country.")

        if short_description is not None:
            await self.repository.update_active_cabinet_description(
                tenant_id=data.tenant_id,
                specialist_id=data.specialist_id,
                description=short_description,
            )

        specialist_fields_changed = any(
            (
                display_name is not None,
                contact_text is not None,
                data.category_id is not None,
                data.profession_id is not None,
                data.country_id is not None,
                data.city_id is not None,
                data.latitude is not None,
                data.longitude is not None,
                data.service_radius_km is not None,
                data.clear_city,
                data.clear_coordinates,
            )
        )

        if not specialist_fields_changed:
            return existing

        return await self.repository.update_specialist_profile_fields(
            specialist_id=data.specialist_id,
            user_id=data.user_id,
            display_name=display_name,
            short_description=None,
            contact_text=contact_text,
            category_id=data.category_id,
            profession_id=data.profession_id,
            country_id=data.country_id,
            city_id=data.city_id,
            latitude=data.latitude,
            longitude=data.longitude,
            service_radius_km=data.service_radius_km,
            clear_city=data.clear_city,
            clear_coordinates=data.clear_coordinates,
        )
    
    async def update_profile_with_audit(
        self,
        data: SpecialistProfileUpdateData,
    ) -> SpecialistProfileUpdateResult:
        existing = await self.repository.get_by_user_id(
            data.user_id
        )

        if (
            not existing
            or existing.id != data.specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        event_entity_type = "specialist"
        event_entity_id = data.specialist_id

        if data.display_name is not None:
            field_name = "display_name"
            before_value = existing.display_name
            after_value = data.display_name.strip()

        elif data.short_description is not None:
            cabinet = (
                await self.repository.get_active_professional_cabinet(
                    tenant_id=data.tenant_id,
                    specialist_id=data.specialist_id,
                )
            )

            if not cabinet:
                raise SpecialistRegistrationError(
                    "Active professional cabinet not found."
                )

            field_name = "description"
            before_value = cabinet.description
            after_value = (
                data.short_description.strip()
            )
            event_entity_type = (
                "professional_cabinet"
            )
            event_entity_id = cabinet.id
        elif data.contact_text is not None:
            field_name = "contact_text"
            before_value = (
                existing.extra_metadata or {}
            ).get("contact_text")
            after_value = data.contact_text.strip()

        else:
            raise SpecialistRegistrationError(
                "No supported profile change provided."
            )

        if before_value == after_value:
            return SpecialistProfileUpdateResult(
                specialist_id=existing.id,
                changed=False,
            )

        try:
            updated_specialist = (
                await self.update_profile(data)
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=data.tenant_id,
                user_id=data.user_id,
                event_type="change_submitted",
                entity_type=event_entity_type,
                entity_id=event_entity_id,
                payload={
                    "field": field_name,
                    "before": before_value,
                    "after": after_value,
                },
                platform="telegram",
            )

            if (
                event_entity_type
                == "professional_cabinet"
                and self.webhook_publisher
                is not None
            ):
                await self.webhook_publisher.publish(
                    tenant_id=data.tenant_id,
                    event_type=(
                        "professional_cabinet.updated"
                    ),
                    payload={
                        "professional_cabinet_id": str(
                            event_entity_id
                        ),
                        "specialist_id": str(
                            data.specialist_id
                        ),
                        "changed_fields": [
                            field_name
                        ],
                    },
                )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return SpecialistProfileUpdateResult(
            specialist_id=updated_specialist.id,
            changed=True,
        )

    async def update_location_from_candidate(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        candidate: dict,
        language: str = "ru",
    ) -> SavedGeoPlace:
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        try:
            if self.rate_limit_service is not None:
                await (
                    self.rate_limit_service
                    .ensure_geo_change_allowed(
                        tenant_id=tenant_id,
                        user_id=user_id,
                    )
                )

            place = await GeoService(
                GeoRepository(
                    self.repository.session
                )
            ).confirm_place(
                candidate,
                language=language,
                commit=False,
            )

            await self.repository.update_active_cabinet_location(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                country_id=place.country_id,
                city_id=place.city_id,
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                event_type="geo_change",
                tenant_id=tenant_id,
                user_id=user_id,
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "source": (
                        "specialist_profile_edit"
                    ),
                    "specialist_id": str(
                        specialist.id
                    ),
                    "country_id": str(
                        place.country_id
                    ),
                    "city_id": str(
                        place.city_id
                    ),
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return place

    async def update_country_from_candidate(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        candidate: dict,
        language: str = "ru",
    ) -> None:
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        try:
            try:
                place_candidate = (
                    GeoPlaceCandidate.from_state(
                        candidate
                    )
                )
            except (
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                raise SpecialistRegistrationError(
                    "Invalid country data."
                ) from exc

            if (
                not place_candidate.country_code
                or len(
                    place_candidate.country_code
                ) != 2
            ):
                raise SpecialistRegistrationError(
                    "Country data is required."
                )

            if self.rate_limit_service is not None:
                await (
                    self.rate_limit_service
                    .ensure_geo_change_allowed(
                        tenant_id=tenant_id,
                        user_id=user_id,
                    )
                )

            country = await GeoRepository(
                self.repository.session
            ).ensure_country(
                place_candidate,
                language=language,
            )

            await self.repository.update_active_cabinet_location(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                country_id=country.id,
                city_id=None,
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                event_type="geo_change",
                tenant_id=tenant_id,
                user_id=user_id,
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "source": (
                        "specialist_profile_edit"
                    ),
                    "specialist_id": str(
                        specialist.id
                    ),
                    "country_id": str(
                        country.id
                    ),
                    "city_id": None,
                    "whole_country": True,
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

    async def get_service_item_for_editing(
        self,
        *,
        user_id: UUID,
        specialist_id: UUID,
        service_id: UUID,
    ) -> SpecialistServiceEditData:
        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )

        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        service = await (
            self.repository
            .get_owned_service_item(
                specialist_id=specialist_id,
                user_id=user_id,
                service_id=service_id,
            )
        )

        if not service:
            raise SpecialistRegistrationError(
                "Service not found."
            )

        return SpecialistServiceEditData(
            service_id=service.id,
            category_id=service.category_id,
            profession_id=service.profession_id,
            title=service.title,
            description=(
                service.description or ""
            ),
            price_from=(
                float(service.price_from)
                if service.price_from is not None
                else None
            ),
            price_to=(
                float(service.price_to)
                if service.price_to is not None
                else None
            ),
            currency=service.currency or "EUR",
            professional_cabinet_id=service.professional_cabinet_id,
            status=service.status,
            delivery=read_service_delivery(getattr(service, "extra_metadata", None)),
        )

    async def save_service_item(
        self,
        data: SpecialistServiceItemData,
    ):
        specialist = await self.repository.get_by_user_id(
            data.user_id
        )
        if (
            not specialist
            or specialist.id != data.specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = await (
            self.repository
            .get_active_professional_cabinet(
                tenant_id=data.tenant_id,
                specialist_id=data.specialist_id,
                **({"for_update": True} if data.new_service_id is not None else {}),
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        if data.expected_cabinet_id is not None and cabinet.id != data.expected_cabinet_id:
            raise SpecialistRegistrationError("Service form belongs to another cabinet.")
        if data.status not in {None, "draft", "active"}:
            raise SpecialistRegistrationError("Invalid service status.")

        if data.new_service_id is not None and data.service_id is None:
            existing = await self.repository.get_owned_service_item(
                specialist_id=data.specialist_id, user_id=data.user_id, service_id=data.new_service_id,
            )
            if existing is not None:
                if existing.tenant_id != data.tenant_id or existing.professional_cabinet_id != cabinet.id:
                    raise SpecialistRegistrationError("Service does not belong to the active cabinet.")
                return existing, "replay"

        title = data.title.strip()
        description = data.description.strip()
        currency = (data.currency or "EUR")[:3].upper()

        if len(title) < 3:
            raise SpecialistRegistrationError("Service title is too short.")

        if len(description) < 3:
            raise SpecialistRegistrationError("Service description is too short.")

        if data.price_from is not None and data.price_from < 0:
            raise SpecialistRegistrationError("Price from cannot be negative.")

        if data.price_to is not None and data.price_to < 0:
            raise SpecialistRegistrationError("Price to cannot be negative.")

        if (
            data.price_from is not None
            and data.price_to is not None
            and data.price_to < data.price_from
        ):
            raise SpecialistRegistrationError("Price to cannot be lower than price from.")

        category = await self.repository.get_active_category(
            cabinet.category_id
        )
        if not category:
            raise SpecialistRegistrationError(
                "Cabinet category not found or inactive."
            )

        profession = await self.repository.get_active_profession(
            cabinet.profession_id
        )
        if not profession:
            raise SpecialistRegistrationError(
                "Cabinet profession not found or inactive."
            )

        if profession.category_id != cabinet.category_id:
            raise SpecialistRegistrationError(
                "Cabinet profession does not belong to its category."
            )

        try:
            if data.service_id:
                existing_service = (
                    await self.repository
                    .get_owned_service_item(
                        specialist_id=(
                            data.specialist_id
                        ),
                        user_id=data.user_id,
                        service_id=data.service_id,
                        **({"for_update": True} if data.status is not None or data.delivery is not None else {}),
                    )
                )

                if not existing_service:
                    raise SpecialistRegistrationError(
                        "Service not found."
                    )
                if (
                    existing_service.professional_cabinet_id
                    != cabinet.id
                ):
                    raise SpecialistRegistrationError(
                        "Service does not belong to the active cabinet."
                    )
                if data.status is not None and existing_service.status != "draft":
                    raise SpecialistRegistrationError("Service draft is no longer available.")
                before_payload = {
                    "title": existing_service.title,
                    "description": (
                        existing_service.description
                    ),
                    "price_from": (
                        float(
                            existing_service.price_from
                        )
                        if existing_service.price_from
                        is not None
                        else None
                    ),
                    "price_to": (
                        float(
                            existing_service.price_to
                        )
                        if existing_service.price_to
                        is not None
                        else None
                    ),
                    "currency": (
                        existing_service.currency
                    ),
                    "status": existing_service.status,
                }

                service = await self.repository.update_specialist_service_item(
                    specialist_id=data.specialist_id,
                    user_id=data.user_id,
                    service_id=data.service_id,
                    title=title,
                    description=description,
                    price_from=data.price_from,
                    price_to=data.price_to,
                    currency=currency,
                    category_id=cabinet.category_id,
                    profession_id=cabinet.profession_id,
                )
                if data.status is not None:
                    service.status = data.status
                if data.delivery is not None:
                    service.extra_metadata = {**(service.extra_metadata or {}), DELIVERY_KEY: data.delivery.as_metadata()}
                mode = "edit"

                event_payload = {
                    "mode": mode,
                    "before": before_payload,
                    "after": {
                        "title": service.title,
                        "description": (
                            service.description
                        ),
                        "price_from": (
                            float(service.price_from)
                            if service.price_from
                            is not None
                            else None
                        ),
                        "price_to": (
                            float(service.price_to)
                            if service.price_to
                            is not None
                            else None
                        ),
                        "currency": service.currency,
                        "status": service.status,
                    },
                }

            else:
                service = await self.repository.create_specialist_service_item(
                    tenant_id=data.tenant_id,
                    specialist_id=data.specialist_id,
                    professional_cabinet_id=cabinet.id,
                    category_id=cabinet.category_id,
                    profession_id=cabinet.profession_id,
                    title=title,
                    description=description,
                    price_from=data.price_from,
                    price_to=data.price_to,
                    currency=currency,
                    **({"status": data.status} if data.status is not None else {}),
                    **({"new_service_id": data.new_service_id} if data.new_service_id is not None else {}),
                )
                if data.delivery is not None:
                    service.extra_metadata = {**(service.extra_metadata or {}), DELIVERY_KEY: data.delivery.as_metadata()}
                mode = "create"

                event_payload = {
                    "mode": mode,
                    "title": service.title,
                    "price_from": (
                        float(service.price_from)
                        if service.price_from
                        is not None
                        else None
                    ),
                    "price_to": (
                        float(service.price_to)
                        if service.price_to
                        is not None
                        else None
                    ),
                    "currency": service.currency,
                    "status": service.status,
                }

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=data.tenant_id,
                user_id=data.user_id,
                event_type="service_saved",
                entity_type="specialist_service",
                entity_id=service.id,
                payload=event_payload,
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return service, mode

    async def toggle_service_item_status(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        service_id: UUID,
        publish_draft: bool = False,
        target_status: str | None = None,
    ):
        specialist = await self.repository.get_by_user_id(
            user_id
        )

        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        service = (
            await self.repository.get_owned_service_item(
                specialist_id=specialist_id,
                user_id=user_id,
                service_id=service_id,
                **({"for_update": True} if publish_draft or target_status is not None else {}),
            )
        )

        if not service:
            raise SpecialistRegistrationError(
                "Service not found."
            )
        if publish_draft or target_status is not None:
            if service.tenant_id != tenant_id:
                raise SpecialistRegistrationError("Service not found.")
            cabinet = await self.repository.get_active_professional_cabinet(
                tenant_id=tenant_id, specialist_id=specialist_id,
            )
            if cabinet is None or service.professional_cabinet_id != cabinet.id:
                raise SpecialistRegistrationError("Service does not belong to the active cabinet.")

        before_status = service.status or "active"
        if publish_draft:
            if service.tenant_id != tenant_id:
                raise SpecialistRegistrationError("Service not found.")
            if before_status == "active":
                return service, before_status, before_status
            if before_status != "draft":
                raise SpecialistRegistrationError("Service draft is no longer available.")
        elif before_status == "draft":
            raise SpecialistRegistrationError("Use the draft preview to publish this service.")
        if target_status is not None:
            if target_status not in {"active", "paused"} or before_status not in {"active", "paused"}:
                raise SpecialistRegistrationError("Invalid service status transition.")
            if target_status == before_status:
                return service, before_status, before_status
            after_status = target_status
        else:
            after_status = "paused" if before_status == "active" else "active"

        try:
            service = (
                await self.repository
                .set_specialist_service_item_status(
                    specialist_id=specialist_id,
                    user_id=user_id,
                    service_id=service_id,
                    status=after_status,
                )
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="service_status_changed",
                entity_type="specialist_service",
                entity_id=service.id,
                payload={
                    "before": before_status,
                    "after": after_status,
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return service, before_status, after_status
    
    async def delete_service_item(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        service_id: UUID,
    ):
        specialist = await self.repository.get_by_user_id(
            user_id
        )

        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        service = (
            await self.repository.get_owned_service_item(
                specialist_id=specialist_id,
                user_id=user_id,
                service_id=service_id,
            )
        )

        if not service:
            raise SpecialistRegistrationError(
                "Service not found."
            )

        before_status = service.status or "active"

        try:
            service = (
                await self.repository
                .set_specialist_service_item_status(
                    specialist_id=specialist_id,
                    user_id=user_id,
                    service_id=service_id,
                    status="deleted",
                )
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="service_deleted",
                entity_type="specialist_service",
                entity_id=service.id,
                payload={
                    "before": before_status,
                    "after": "deleted",
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return service, before_status
    
    async def get_cabinet_availability(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
    ) -> str:
        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet_row = await (
            self.repository
            .get_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
            )
        )
        if not cabinet_row:
            raise SpecialistRegistrationError(
                "Professional cabinet not found."
            )

        cabinet, _profession = cabinet_row
        return cabinet.availability_status

    async def get_active_cabinet_availability(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
    ) -> str:
        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        return cabinet.availability_status

    async def get_active_cabinet_moderation_status(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
    ) -> str:
        specialist = await self.repository.get_by_user_id(
            user_id
        )

        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = await (
            self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )

        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        return (
            cabinet.moderation_status
            or "draft"
        )

    async def update_cabinet_availability(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        availability_status: str,
        platform: str = "telegram",
    ) -> tuple[str, str, bool]:
        allowed_statuses = {
            "available",
            "busy",
            "vacation",
            "temporarily_unavailable",
        }
        if availability_status not in allowed_statuses:
            raise SpecialistRegistrationError(
                "Invalid availability status."
            )

        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet_row = await (
            self.repository
            .get_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
            )
        )
        if not cabinet_row:
            raise SpecialistRegistrationError(
                "Professional cabinet not found."
            )

        cabinet, _profession = cabinet_row
        before_status = (
            cabinet.availability_status
        )

        if before_status == availability_status:
            return (
                before_status,
                availability_status,
                False,
            )

        try:
            await (
                self.repository
                .update_cabinet_availability(
                    tenant_id=tenant_id,
                    specialist_id=specialist_id,
                    professional_cabinet_id=(
                        professional_cabinet_id
                    ),
                    availability_status=(
                        availability_status
                    ),
                )
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_submitted",
                entity_type=(
                    "professional_cabinet"
                ),
                entity_id=cabinet.id,
                payload={
                    "field": (
                        "availability_status"
                    ),
                    "before": before_status,
                    "after": availability_status,
                },
                platform=platform,
            )

            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "professional_cabinet."
                        "availability_changed"
                    ),
                    payload={
                        "professional_cabinet_id": str(
                            cabinet.id
                        ),
                        "specialist_id": str(
                            specialist_id
                        ),
                        "before": before_status,
                        "after": availability_status,
                    },
                )

            await (
                self.repository.session.commit()
            )
        except Exception:
            await (
                self.repository.session.rollback()
            )
            raise

        return (
            before_status,
            availability_status,
            True,
        )

    async def update_availability(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        availability_status: str,
    ) -> None:
        allowed_statuses = {
            "available",
            "busy",
            "vacation",
            "temporarily_unavailable",
        }

        if availability_status not in allowed_statuses:
            raise SpecialistRegistrationError(
                "Invalid availability status."
            )

        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        before_status = cabinet.availability_status

        if before_status == availability_status:
            return

        try:
            await self.repository.update_active_cabinet_availability(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                availability_status=availability_status,
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_submitted",
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "field": "availability_status",
                    "before": before_status,
                    "after": availability_status,
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

    async def get_profile_visibility(
        self,
        *,
        user_id: UUID,
    ) -> str | None:
        return await self.repository.get_specialist_profile_visibility(
            user_id=user_id,
        )

    async def update_profile_visibility(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        visibility: str,
    ):
        if visibility not in {
            "platform_only",
            "public_limited",
            "private",
        }:
            raise SpecialistRegistrationError(
                "Invalid visibility."
            )

        try:
            specialist = (
                await self.repository.get_by_user_id(
                    user_id
                )
            )

            if (
                not specialist
                or specialist.id != specialist_id
            ):
                raise SpecialistRegistrationError(
                    "Specialist profile not found."
                )

            (
                updated_specialist,
                before_visibility,
            ) = await (
                self.repository
                .update_specialist_profile_visibility(
                    user_id=user_id,
                    specialist_id=specialist_id,
                    visibility=visibility,
                )
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="profile_action",
                entity_type="specialist",
                entity_id=updated_specialist.id,
                payload={
                    "action": (
                        "visibility_changed"
                    ),
                    "before_visibility": (
                        before_visibility
                    ),
                    "after_visibility": (
                        visibility
                    ),
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return updated_specialist
    
    async def record_blocked_profile_change(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        field: str,
        source: str | None = None,
    ) -> None:
        normalized_field = (
            field or "unknown"
        ).strip()[:100]

        payload = {
            "field": normalized_field,
            "reason": (
                "critical_profile_change_"
                "requires_pending_schema"
            ),
        }

        if source:
            payload["source"] = (
                source.strip()[:100]
            )

        try:
            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_blocked",
                entity_type="specialist",
                entity_id=specialist_id,
                payload=payload,
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

    async def update_work_format(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        work_format: str,
    ):
        allowed_formats = {
            "at_client",
            "at_specialist",
            "remote",
            "mixed",
        }

        if work_format not in allowed_formats:
            raise SpecialistRegistrationError(
                "Invalid work format."
            )

        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        before_work_format = cabinet.work_format

        if before_work_format == work_format:
            return (
                specialist,
                before_work_format,
                work_format,
                False,
            )

        try:
            await self.repository.update_active_cabinet_work_format(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                work_format=work_format,
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_submitted",
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "field": "work_format",
                    "before": before_work_format,
                    "after": work_format,
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return (
            specialist,
            before_work_format,
            work_format,
            True,
        )

    @staticmethod
    def toggle_language_selection(
        *,
        selected_codes: list[str],
        language_code: str,
    ) -> list[str]:
        allowed_codes = {
            "ru",
            "en",
            "pt",
            "uk",
            "pl",
            "de",
            "nl",
        }

        normalized_code = (
            language_code or ""
        ).strip().lower()

        if normalized_code not in allowed_codes:
            raise ValueError(
                "Invalid language code."
            )

        selected = list(
            dict.fromkeys(
                item.strip().lower()
                for item in (
                    selected_codes or ["ru"]
                )
                if (
                    item
                    and item.strip().lower()
                    in allowed_codes
                )
            )
        )

        if normalized_code in selected:
            selected = [
                item
                for item in selected
                if item != normalized_code
            ]
        else:
            selected.append(
                normalized_code
            )

        if not selected:
            raise SpecialistRegistrationError(
                "At least one language is required."
            )

        return selected

    async def get_languages_for_editing(
        self,
        *,
        user_id: UUID,
        specialist_id: UUID,
    ) -> list[str]:
        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )

        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        language_codes = await (
            self.repository
            .list_specialist_language_codes(
                specialist_id=specialist_id,
            )
        )

        return language_codes or ["ru"]

    async def update_languages(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        language_codes: list[str],
    ):
        allowed_codes = {
            "ru",
            "en",
            "pt",
            "uk",
            "pl",
            "de",
            "nl",
        }

        selected = [
            item.strip().lower()
            for item in language_codes
            if (
                item
                and item.strip().lower()
                in allowed_codes
            )
        ]

        selected = list(
            dict.fromkeys(selected)
        )

        if not selected:
            raise SpecialistRegistrationError(
                "At least one language is required."
            )

        specialist = await (
            self.repository
            .get_by_user_id(
                user_id
            )
        )

        if (
            not specialist
            or specialist.id
            != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        before_languages = await (
            self.repository
            .list_specialist_language_codes(
                specialist_id=specialist_id,
            )
        )

        if (
            sorted(before_languages)
            == sorted(selected)
        ):
            return (
                before_languages,
                selected,
                False,
            )

        try:
            await (
                self.repository
                .replace_specialist_languages(
                    user_id=user_id,
                    specialist_id=(
                        specialist_id
                    ),
                    language_codes=selected,
                )
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_submitted",
                entity_type="specialist",
                entity_id=specialist_id,
                payload={
                    "field": "languages",
                    "before": (
                        before_languages
                    ),
                    "after": selected,
                },
                platform="telegram",
            )

            await (
                self.repository
                .session
                .commit()
            )

        except Exception:
            await (
                self.repository
                .session
                .rollback()
            )
            raise

        return (
            before_languages,
            selected,
            True,
        )

    async def get_skills_for_cabinet(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        language: str,
        limit: int = 30,
    ) -> SpecialistSkillsEditData:
        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet_row = await (
            self.repository
            .get_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
            )
        )
        if not cabinet_row:
            raise SpecialistRegistrationError(
                "Professional cabinet not found."
            )

        cabinet, _profession = cabinet_row
        skills = await (
            self.repository
            .list_skills_for_profession(
                profession_id=(
                    cabinet.profession_id
                ),
                limit=max(1, int(limit)),
            )
        )
        selected_ids = await (
            self.repository.list_cabinet_skill_ids(
                professional_cabinet_id=(
                    cabinet.id
                ),
            )
        )

        return SpecialistSkillsEditData(
            skills=tuple(
                SpecialistSkillOption(
                    id=skill.id,
                    name=_localized_model_name(
                        skill,
                        language,
                    ),
                )
                for skill in skills
            ),
            selected_ids=tuple(selected_ids),
        )

    async def get_skills_for_editing(
        self,
        *,
        user_id: UUID,
        specialist_id: UUID,
        language: str,
        limit: int = 30,
    ) -> SpecialistSkillsEditData:
        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )

        if (
            not specialist
            or specialist.id != specialist_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=specialist.tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        skills = await (
            self.repository
            .list_skills_for_profession(
                profession_id=(
                    cabinet.profession_id
                ),
                limit=limit,
            )
        )

        selected_ids = await (
            self.repository.list_cabinet_skill_ids(
                professional_cabinet_id=(
                    cabinet.id
                ),
            )
        )

        return SpecialistSkillsEditData(
            skills=tuple(
                SpecialistSkillOption(
                    id=skill.id,
                    name=_localized_model_name(
                        skill,
                        language,
                    ),
                )
                for skill in skills
            ),
            selected_ids=tuple(
                selected_ids
            ),
        )

    async def update_skills_for_cabinet(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        skill_ids: list[UUID],
        platform: str = "telegram",
    ):
        selected = list(
            dict.fromkeys(skill_ids)
        )

        specialist = (
            await self.repository.get_by_user_id(
                user_id
            )
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet_row = await (
            self.repository
            .get_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
            )
        )
        if not cabinet_row:
            raise SpecialistRegistrationError(
                "Professional cabinet not found."
            )

        cabinet, _profession = cabinet_row

        allowed_skills = await (
            self.repository
            .list_skills_for_profession(
                profession_id=(
                    cabinet.profession_id
                ),
                limit=100,
            )
        )
        allowed_ids = {
            item.id
            for item in allowed_skills
        }
        selected = [
            skill_id
            for skill_id in selected
            if skill_id in allowed_ids
        ]

        before_skills = await (
            self.repository.list_cabinet_skill_ids(
                professional_cabinet_id=(
                    cabinet.id
                ),
            )
        )

        if sorted(before_skills) == sorted(selected):
            return (
                before_skills,
                selected,
                False,
            )

        try:
            await (
                self.repository
                .replace_cabinet_skills(
                    professional_cabinet_id=(
                        cabinet.id
                    ),
                    skill_ids=selected,
                )
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_submitted",
                entity_type=(
                    "professional_cabinet"
                ),
                entity_id=cabinet.id,
                payload={
                    "field": "skills",
                    "before": [
                        str(item)
                        for item in before_skills
                    ],
                    "after": [
                        str(item)
                        for item in selected
                    ],
                },
                platform=platform,
            )

            await (
                self.repository.session.commit()
            )
        except Exception:
            await (
                self.repository.session.rollback()
            )
            raise

        return (
            before_skills,
            selected,
            True,
        )

    async def update_skills(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        specialist_id: UUID,
        skill_ids: list[UUID],
    ):
        selected = list(
            dict.fromkeys(skill_ids)
        )

        specialist = await self.repository.get_by_user_id(
            user_id
        )
        if (
            not specialist
            or specialist.id != specialist_id
            or specialist.tenant_id != tenant_id
        ):
            raise SpecialistRegistrationError(
                "Specialist profile not found."
            )

        cabinet = (
            await self.repository
            .get_active_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )
        if not cabinet:
            raise SpecialistRegistrationError(
                "Active professional cabinet not found."
            )

        allowed_skills = await (
            self.repository
            .list_skills_for_profession(
                profession_id=(
                    cabinet.profession_id
                ),
                limit=100,
            )
        )
        allowed_ids = {
            item.id
            for item in allowed_skills
        }

        selected = [
            skill_id
            for skill_id in selected
            if skill_id in allowed_ids
        ]

        before_skills = await (
            self.repository.list_cabinet_skill_ids(
                professional_cabinet_id=(
                    cabinet.id
                ),
            )
        )

        if sorted(before_skills) == sorted(selected):
            return (
                before_skills,
                selected,
                False,
            )

        try:
            await self.repository.replace_cabinet_skills(
                professional_cabinet_id=(
                    cabinet.id
                ),
                skill_ids=selected,
            )

            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="change_submitted",
                entity_type="professional_cabinet",
                entity_id=cabinet.id,
                payload={
                    "field": "skills",
                    "before": [
                        str(item)
                        for item in before_skills
                    ],
                    "after": [
                        str(item)
                        for item in selected
                    ],
                },
                platform="telegram",
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return (
            before_skills,
            selected,
            True,
        )
