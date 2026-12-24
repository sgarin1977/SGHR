from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID
from sqlalchemy import Integer, and_, case, cast, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    ReputationScore,
    EventLog,
    Specialist,
    SpecialistCategory,
    SpecialistLanguage,
    SpecialistLocation,
    SpecialistProfession,
    SpecialistService,
    Profession,
    ProfessionSkill,
    Skill,
    ProfessionalCabinet,
    ProfessionalCabinetSkill,
    User,
    UserSkill,
    City,
    Country,
    SpecialistPromotion,
)
from services.specialist_service_delivery import DELIVERY_KEY, SERVICE_COVERAGE_RADII_KM


@dataclass(frozen=True)
class PublishedSpecialistService:
    title: str
    extra_metadata: dict | None
    price_from: Decimal | None
    price_to: Decimal | None
    currency: str | None
    price_unit: str | None


SEARCH_SERVICE_FORMATS = {"at_client": "at_client", "at_specialist": "at_provider", "remote": "remote"}


PUBLIC_SPECIALIST_STATUSES = (
    "approved",
    "pending_moderation",
)

PUBLIC_CABINET_MODERATION_STATUSES = (
    "approved",
    "pending_moderation",
)

@dataclass
class SpecialistSearchFilters:
    category_id: UUID | None = None
    profession_id: UUID | None = None
    profession_ids: list[UUID] | None = None
    city_id: UUID | None = None
    country_id: UUID | None = None
    latitude: float | None = None
    longitude: float | None = None
    radius_km: float | None = 25
    language_code: str | None = None
    verified_only: bool = False
    premium_only: bool = False
    available_only: bool = False
    rating_min: float | None = None
    work_format: str | None = None
    status: str | None = None
    page: int = 1
    page_size: int = 5
    limit: int | None = None
    offset: int | None = None
    sort_by: str = "distance"
    service_title_query: str | None = None

    @property
    def normalized_radius_km(self) -> float:
        radius = 25 if self.radius_km is None else float(self.radius_km)
        return max(0, min(radius, 100))

    @property
    def normalized_page_size(self) -> int:
        if self.limit is not None:
            return max(1, min(int(self.limit), 10))
        return max(1, min(int(self.page_size), 10))
    
    @property
    def query_limit(self) -> int:
        if self.limit is not None:
            return max(1, int(self.limit))
        return self.normalized_page_size

    @property
    def normalized_offset(self) -> int:
        if self.offset is not None:
            return max(0, int(self.offset))
        return (max(1, int(self.page)) - 1) * self.normalized_page_size


class SpecialistSearchRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    def _active_cabinet_promotion_conditions(
        self,
    ) -> tuple:
        return (
            SpecialistPromotion.tenant_id
            == ProfessionalCabinet.tenant_id,
            SpecialistPromotion.professional_cabinet_id
            == ProfessionalCabinet.id,
            SpecialistPromotion.status == "active",
            or_(
                SpecialistPromotion.starts_at.is_(
                    None
                ),
                SpecialistPromotion.starts_at
                <= func.now(),
            ),
            or_(
                SpecialistPromotion.ends_at.is_(
                    None
                ),
                SpecialistPromotion.ends_at
                > func.now(),
            ),
        )

    def _active_cabinet_promotion_exists(
        self,
        promotion_type: str,
    ):
        return (
            select(SpecialistPromotion.id)
            .where(
                *self._active_cabinet_promotion_conditions(),
                SpecialistPromotion.promotion_type
                == promotion_type,
            )
            .correlate(ProfessionalCabinet)
            .exists()
        )

    def _cabinet_promotion_priority_expression(
        self,
    ):
        priority = case(
            (
                SpecialistPromotion.promotion_type
                == "top_category",
                100.0,
            ),
            (
                SpecialistPromotion.promotion_type
                == "premium",
                50.0,
            ),
            (
                SpecialistPromotion.promotion_type
                == "featured_service",
                25.0,
            ),
            (
                SpecialistPromotion.promotion_type
                == "boost",
                15.0,
            ),
            else_=0.0,
        )

        return func.coalesce(
            (
                select(func.max(priority))
                .where(
                    *self._active_cabinet_promotion_conditions()
                )
                .correlate(ProfessionalCabinet)
                .scalar_subquery()
            ),
            0.0,
        )

    async def list_active_professional_cabinet_promotion_types(
        self,
        *,
        tenant_id: UUID,
        professional_cabinet_ids: list[UUID],
    ) -> dict[UUID, set[str]]:
        cabinet_ids = list(
            set(professional_cabinet_ids)
        )
        if not cabinet_ids:
            return {}

        now = datetime.utcnow()

        result = await self.session.execute(
            select(
                SpecialistPromotion.professional_cabinet_id,
                SpecialistPromotion.promotion_type,
            ).where(
                SpecialistPromotion.tenant_id
                == tenant_id,
                SpecialistPromotion.professional_cabinet_id.in_(
                    cabinet_ids
                ),
                SpecialistPromotion.status == "active",
                or_(
                    SpecialistPromotion.starts_at.is_(
                        None
                    ),
                    SpecialistPromotion.starts_at
                    <= now,
                ),
                or_(
                    SpecialistPromotion.ends_at.is_(
                        None
                    ),
                    SpecialistPromotion.ends_at
                    > now,
                ),
            )
        )

        promotion_types: dict[
            UUID,
            set[str],
        ] = {}

        for (
            professional_cabinet_id,
            promotion_type,
        ) in result.tuples().all():
            if not professional_cabinet_id:
                continue

            promotion_types.setdefault(
                professional_cabinet_id,
                set(),
            ).add(promotion_type)

        return promotion_types
    def _distance_km_expression(
        self,
        *,
        latitude: float,
        longitude: float,
    ):
        earth_radius_km = 6371.0

        specialist_latitude = func.coalesce(
            SpecialistLocation.latitude,
            Specialist.latitude,
        )
        specialist_longitude = func.coalesce(
            SpecialistLocation.longitude,
            Specialist.longitude,
        )

        lat1 = func.radians(literal(latitude))
        lon1 = func.radians(literal(longitude))
        lat2 = func.radians(specialist_latitude)
        lon2 = func.radians(specialist_longitude)

        delta_lat = lat2 - lat1
        delta_lon = lon2 - lon1

        haversine = (
            func.pow(func.sin(delta_lat / 2), 2)
            + func.cos(lat1)
            * func.cos(lat2)
            * func.pow(func.sin(delta_lon / 2), 2)
        )

        return earth_radius_km * 2 * func.asin(func.sqrt(haversine))

    async def get_approved_specialist_for_card(
        self,
        specialist_id: UUID,
    ) -> Specialist | None:
        result = await self.session.execute(
            select(Specialist)
            .join(User, User.id == Specialist.user_id)
            .where(
                Specialist.id == specialist_id,
                Specialist.status.in_(
    PUBLIC_SPECIALIST_STATUSES
),
                User.status.notin_(["blocked", "deleted"]),
            )
        )
        return result.scalar_one_or_none()

    async def get_approved_professional_cabinet_for_card(
        self,
        *,
        tenant_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID | None = None,
    ) -> tuple[
        Specialist,
        ProfessionalCabinet,
    ] | None:
        query = (
            select(
                Specialist,
                ProfessionalCabinet,
            )
            .join(
                ProfessionalCabinet,
                ProfessionalCabinet.specialist_id
                == Specialist.id,
            )
            .join(
                User,
                User.id == Specialist.user_id,
            )
            .where(
                Specialist.id == specialist_id,
                ProfessionalCabinet.specialist_id
                == specialist_id,
                ProfessionalCabinet.is_active.is_(
                    True
                ),
                ProfessionalCabinet.moderation_status.in_(
                    PUBLIC_CABINET_MODERATION_STATUSES
                ),
                Specialist.status
                != "deleted",
                User.status.notin_(
                    [
                        "blocked",
                        "deleted",
                    ]
                ),
            )
        )

        query = query.where(
            Specialist.tenant_id == tenant_id,
            ProfessionalCabinet.tenant_id
            == tenant_id,
        )

        if professional_cabinet_id is not None:
            query = query.where(
                ProfessionalCabinet.id
                == professional_cabinet_id
            )
        else:
            query = query.where(
                ProfessionalCabinet.id
                == Specialist.active_professional_cabinet_id
            )

        result = await self.session.execute(
            query.limit(1)
        )

        row = result.one_or_none()
        if not row:
            return None

        specialist, cabinet = row
        return specialist, cabinet

    async def get_city_name(
        self,
        city_id: UUID | None,
        language: str = "ru",
    ) -> str | None:
        if not city_id:
            return None

        city = await self.session.get(City, city_id)
        if not city:
            return None

        localized = getattr(city, f"name_{language}", None)
        return localized or city.name_ru or city.name

    async def get_country_name(
        self,
        country_id: UUID | None,
        language: str = "ru",
    ) -> str | None:
        if not country_id:
            return None

        country = await self.session.get(
            Country,
            country_id,
        )
        if not country:
            return None

        return self._localized_name(
            country,
            language,
        )


    def _localized_name(self, item, language: str = "ru") -> str | None:
        if not item:
            return None

        localized = getattr(item, f"name_{language}", None)
        return localized or getattr(item, "name_ru", None) or getattr(item, "name", None)

    async def get_category_name(
        self,
        category_id: UUID | None,
        language: str = "ru",
    ) -> str | None:
        if not category_id:
            return None

        category = await self.session.get(SpecialistCategory, category_id)
        return self._localized_name(category, language)

    async def get_profession_name(
        self,
        profession_id: UUID | None,
        language: str = "ru",
    ) -> str | None:
        if not profession_id:
            return None

        profession = await self.session.get(Profession, profession_id)
        return self._localized_name(profession, language)

    async def get_search_enrichment_by_cabinet_ids(
        self,
        cabinet_ids: list[UUID],
        language: str = "ru",
    ) -> dict[UUID, dict[str, object]]:
        if not cabinet_ids:
            return {}

        def localized_name_expression(model):
            localized_column = getattr(
                model,
                f"name_{language}",
                model.name_ru,
            )

            return func.coalesce(
                func.nullif(
                    localized_column,
                    "",
                ),
                func.nullif(
                    model.name_ru,
                    "",
                ),
                model.name,
            )

        result = await self.session.execute(
            select(
                ProfessionalCabinet.id.label(
                    "cabinet_id"
                ),
                localized_name_expression(
                    City
                ).label(
                    "city_name"
                ),
                localized_name_expression(
                    SpecialistCategory
                ).label(
                    "category_name"
                ),
                localized_name_expression(
                    Profession
                ).label(
                    "profession_name"
                ),
                SpecialistLanguage.language_code,
            )
            .select_from(ProfessionalCabinet)
            .outerjoin(
                City,
                City.id
                == ProfessionalCabinet.city_id,
            )
            .outerjoin(
                SpecialistCategory,
                SpecialistCategory.id
                == ProfessionalCabinet.category_id,
            )
            .outerjoin(
                Profession,
                Profession.id
                == ProfessionalCabinet.profession_id,
            )
            .outerjoin(
                SpecialistLanguage,
                (
                    SpecialistLanguage.specialist_id
                    == ProfessionalCabinet.specialist_id
                ),
            )
            .where(
                ProfessionalCabinet.id.in_(
                    cabinet_ids
                )
            )
            .order_by(
                ProfessionalCabinet.id,
                SpecialistLanguage.language_code,
            )
        )

        enrichment: dict[
            UUID,
            dict[str, object],
        ] = {}

        for row in result:
            item = enrichment.setdefault(
                row.cabinet_id,
                {
                    "city_name": row.city_name,
                    "category_name": (
                        row.category_name
                    ),
                    "profession_name": (
                        row.profession_name
                    ),
                    "languages": [],
                },
            )
            languages = item["languages"]

            if (
                row.language_code
                and row.language_code
                not in languages
            ):
                languages.append(
                    row.language_code
                )

        return enrichment

    async def get_public_service_details(
        self,
        specialist_id: UUID,
        professional_cabinet_id: UUID | None = None,
        limit: int = 5,
        *, tenant_id: UUID | None = None,
    ) -> list[PublishedSpecialistService]:
        filters = [
            SpecialistService.specialist_id
            == specialist_id,
            SpecialistService.status == "active",
        ]

        if professional_cabinet_id is not None:
            filters.append(
                SpecialistService.professional_cabinet_id
                == professional_cabinet_id
            )

        if tenant_id is not None:
            filters.append(SpecialistService.tenant_id == tenant_id)

        result = await self.session.execute(
            select(
                SpecialistService.title,
                SpecialistService.extra_metadata,
                SpecialistService.price_from,
                SpecialistService.price_to,
                SpecialistService.currency,
                SpecialistService.price_unit,
            )
            .where(*filters)
            .order_by(
                SpecialistService.created_at.desc()
            )
            .limit(max(1, int(limit)))
        )
        return [PublishedSpecialistService(*row) for row in result.all() if row[0]]

    async def get_search_result_services(
        self, *, tenant_id: UUID, cabinet_ids: list[UUID], service_title: str | None,
        work_format: str | None = None,
        client_point: tuple[float, float] | None = None,
    ) -> dict[UUID, PublishedSpecialistService]:
        if not cabinet_ids:
            return {}

        cabinet_id = SpecialistService.professional_cabinet_id
        query = (
            select(
                cabinet_id,
                SpecialistService.title,
                SpecialistService.extra_metadata,
                SpecialistService.price_from,
                SpecialistService.price_to,
                SpecialistService.currency,
                SpecialistService.price_unit,
            )
            .join(
                ProfessionalCabinet,
                and_(
                    ProfessionalCabinet.id == cabinet_id,
                    ProfessionalCabinet.tenant_id == SpecialistService.tenant_id,
                    ProfessionalCabinet.specialist_id == SpecialistService.specialist_id,
                ),
            )
            .where(
                SpecialistService.tenant_id == tenant_id,
                cabinet_id.in_(cabinet_ids),
                SpecialistService.status == "active",
                func.btrim(SpecialistService.title) != "",
            )
            .distinct(cabinet_id)
            .order_by(cabinet_id, SpecialistService.created_at.desc(), SpecialistService.id)
        )
        if service_title is not None:
            query = query.where(func.lower(func.btrim(SpecialistService.title)) == func.lower(service_title))
        if work_format in SEARCH_SERVICE_FORMATS:
            query = query.where(self._published_service_supports_work_format(work_format))
        if client_point is not None and work_format in (None, "at_client"):
            distance = self._cabinet_city_distance(*client_point)
            query = query.outerjoin(City, City.id == ProfessionalCabinet.city_id).where(
                self._published_service_matches_client_point(work_format, distance),
            )

        rows = await self.session.execute(query)
        return {row[0]: PublishedSpecialistService(*row[1:]) for row in rows}

    async def get_public_services(
        self,
        specialist_id: UUID,
        professional_cabinet_id: UUID | None = None,
        limit: int = 5,
        *, tenant_id: UUID | None = None,
    ) -> list[tuple[str, dict | None]]:
        services = await self.get_public_service_details(
            specialist_id, professional_cabinet_id, limit, tenant_id=tenant_id,
        )
        return [(service.title, service.extra_metadata) for service in services]

    async def get_public_service_titles(
        self, specialist_id: UUID, professional_cabinet_id: UUID | None = None, limit: int = 5,
    ) -> list[str]:
        rows = await self.get_public_services(specialist_id, professional_cabinet_id, limit)
        return [title for title, _ in rows]


    async def get_public_skill_names_for_cabinet(
        self,
        *,
        professional_cabinet_id: UUID,
        language: str = "ru",
        limit: int = 8,
    ) -> list[str]:
        name_field = {
            "ru": Skill.name_ru,
            "en": Skill.name_en,
            "pt": Skill.name_pt,
            "es": Skill.name_es,
            "uk": Skill.name_ru,
            "pl": Skill.name_en,
            "de": Skill.name_en,
            "nl": Skill.name_en,
        }.get(
            language,
            Skill.name_ru,
        )

        result = await self.session.execute(
            select(
                func.coalesce(
                    name_field,
                    Skill.name_ru,
                    Skill.name,
                )
            )
            .join(
                ProfessionalCabinetSkill,
                ProfessionalCabinetSkill.skill_id
                == Skill.id,
            )
            .where(
                ProfessionalCabinetSkill.professional_cabinet_id
                == professional_cabinet_id,
                Skill.is_active.is_(True),
            )
            .order_by(Skill.name.asc())
            .limit(max(1, int(limit)))
        )

        return [
            name
            for name in result.scalars().all()
            if name
        ]

    async def get_public_skill_names_for_user(
        self,
        user_id: UUID,
        language: str = "ru",
        limit: int = 8,
    ) -> list[str]:
        name_field = {
            "ru": Skill.name_ru,
            "en": Skill.name_en,
            "pt": Skill.name_pt,
            "es": Skill.name_es,
            "uk": Skill.name_ru,
            "pl": Skill.name_en,
            "de": Skill.name_en,
            "nl": Skill.name_en,
        }.get(
            language,
            Skill.name_ru,
        )

        result = await self.session.execute(
            select(func.coalesce(name_field, Skill.name_ru, Skill.name))
            .join(UserSkill, UserSkill.skill_id == Skill.id)
            .where(
                UserSkill.user_id == user_id,
                Skill.is_active.is_(True),
            )
            .order_by(Skill.name.asc())
            .limit(max(1, int(limit)))
        )
        return [name for name in result.scalars().all() if name]

    async def get_language_codes_for_specialist(
        self,
        specialist_id: UUID,
    ) -> list[str]:
        result = await self.session.execute(
            select(SpecialistLanguage.language_code)
            .where(SpecialistLanguage.specialist_id == specialist_id)
            .order_by(SpecialistLanguage.language_code.asc())
        )
        return list(result.scalars().all())

    async def log_specialist_viewed(
        self,
        *,
        tenant_id: UUID | None,
        user_id: UUID | None,
        specialist_id: UUID,
        platform: str = "telegram",
    ) -> None:
        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="specialist_viewed",
                entity_type="specialist",
                entity_id=specialist_id,
                platform=platform,
                payload={},
            )
        )
        await self.session.commit()

    async def log_search_performed(
        self,
        *,
        tenant_id: UUID | None,
        user_id: UUID | None,
        filters: SpecialistSearchFilters,
        results_count: int,
        platform: str = "telegram",
    ) -> None:
        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="search_performed",
                entity_type="specialist_search",
                entity_id=None,
                platform=platform,
                payload={
                    "category_id": str(filters.category_id) if filters.category_id else None,
                    "profession_id": str(filters.profession_id) if filters.profession_id else None,
                    "city_id": str(filters.city_id) if filters.city_id else None,
                    "has_geo": filters.latitude is not None and filters.longitude is not None,
                    "radius_km": filters.normalized_radius_km,
                    "language_code": filters.language_code,
                    "verified_only": filters.verified_only,
                    "premium_only": filters.premium_only,
                    "rating_min": filters.rating_min,
                    "work_format": filters.work_format,
                    "page": filters.page,
                    "page_size": filters.normalized_page_size,
                    "offset": filters.normalized_offset,
                    "results_count": results_count,
                },
            )
        )
        await self.session.commit()

    async def list_recent_search_events(
        self, *, tenant_id: UUID, user_id: UUID, limit: int = 5, event_id: UUID | None = None,
    ) -> list[EventLog]:
        history_key = EventLog.payload["history"]["key"].astext
        scope = (
            EventLog.tenant_id == tenant_id,
            EventLog.user_id == user_id,
            EventLog.platform == "telegram",
            EventLog.event_type == "results_viewed",
            EventLog.entity_type == "search",
            history_key.is_not(None),
        )
        if event_id is not None:
            statement = select(EventLog).where(*scope, EventLog.id == event_id)
        else:
            latest = select(
                EventLog.id.label("id"),
                func.row_number().over(
                    partition_by=history_key,
                    order_by=(EventLog.created_at.desc(), EventLog.id.desc()),
                ).label("position"),
            ).where(*scope).subquery()
            statement = (
                select(EventLog)
                .join(latest, latest.c.id == EventLog.id)
                .where(latest.c.position == 1)
                .order_by(EventLog.created_at.desc(), EventLog.id.desc())
                .limit(max(1, min(int(limit), 10)))
            )
        result = await self.session.execute(statement)
        return list(result.scalars().all())

    async def search_specialists(
        self,
        filters: SpecialistSearchFilters,
    ) -> list[Specialist]:
        stmt = (
            select(Specialist)
            .join(User, User.id == Specialist.user_id)
            .where(
                Specialist.status == filters.status,
                User.status.notin_(["blocked", "deleted"]),
            )
        )

        if filters.city_id:
            current_location_in_city = exists(
                select(SpecialistLocation.id).where(
                    SpecialistLocation.specialist_id == Specialist.id,
                    SpecialistLocation.is_current.is_(True),
                    SpecialistLocation.city_id == filters.city_id,
                )
            )

            location_conditions = [
                Specialist.city_id == filters.city_id,
                current_location_in_city,
            ]

            if filters.country_id:
                specialist_serves_whole_country = and_(
                    Specialist.country_id == filters.country_id,
                    Specialist.city_id.is_(None),
                )

                current_location_serves_whole_country = exists(
                    select(SpecialistLocation.id).where(
                        SpecialistLocation.specialist_id == Specialist.id,
                        SpecialistLocation.is_current.is_(True),
                        SpecialistLocation.country_id == filters.country_id,
                        SpecialistLocation.city_id.is_(None),
                    )
                )

                location_conditions.extend(
                    [
                        specialist_serves_whole_country,
                        current_location_serves_whole_country,
                    ]
                )

            stmt = stmt.where(or_(*location_conditions))

        if filters.country_id:
            current_location_in_country = exists(
                select(SpecialistLocation.id).where(
                    SpecialistLocation.specialist_id == Specialist.id,
                    SpecialistLocation.is_current.is_(True),
                    SpecialistLocation.country_id == filters.country_id,
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.country_id == filters.country_id,
                    current_location_in_country,
                )
            )

        if filters.category_id:
            category_exists = exists(
                select(SpecialistProfession.id).where(
                    SpecialistProfession.specialist_id == Specialist.id,
                    SpecialistProfession.category_id == filters.category_id,
                    SpecialistProfession.status == "active",
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.category_id == filters.category_id,
                    category_exists,
                )
            )

        profession_ids = list(filters.profession_ids or [])
        if filters.profession_id and filters.profession_id not in profession_ids:
            profession_ids.append(filters.profession_id)

        if profession_ids:
            profession_exists = exists(
                select(SpecialistProfession.id).where(
                    SpecialistProfession.specialist_id == Specialist.id,
                    SpecialistProfession.profession_id.in_(profession_ids),
                    SpecialistProfession.status == "active",
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.profession_id.in_(profession_ids),
                    profession_exists,
                )
            )


        if filters.language_code:
            language_exists = exists(
                select(SpecialistLanguage.id).where(
                    SpecialistLanguage.specialist_id == Specialist.id,
                    SpecialistLanguage.language_code == filters.language_code.lower(),
                )
            )
            stmt = stmt.where(language_exists)

        if filters.premium_only:
            stmt = stmt.where(Specialist.is_premium.is_(True))

        if filters.verified_only:
            stmt = stmt.where(Specialist.is_verified.is_(True))

        if filters.available_only:
            stmt = stmt.where(Specialist.is_available.is_(True))

        if filters.rating_min is not None:
            stmt = stmt.where(Specialist.rating >= filters.rating_min)

        if filters.work_format:
            stmt = stmt.where(Specialist.work_format == filters.work_format)

        stmt = (
            stmt.order_by(
                Specialist.is_premium.desc(),
                Specialist.priority_score.desc(),
                Specialist.rating.desc(),
                Specialist.is_verified.desc(),
                Specialist.reviews_count.desc(),
                Specialist.updated_at.desc(),
                Specialist.id.asc(),
            )
            .offset(filters.normalized_offset)
            .limit(filters.query_limit)
        )

        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    def _published_service_scope(*, tenant_id, specialist_id, cabinet_id, title: str | None = None):
        conditions = [
            SpecialistService.tenant_id == tenant_id,
            SpecialistService.specialist_id == specialist_id,
            SpecialistService.professional_cabinet_id == cabinet_id,
            SpecialistService.status == "active",
        ]
        if title is not None:
            conditions.append(func.lower(func.btrim(SpecialistService.title)) == func.lower(title))
        return and_(*conditions)

    @staticmethod
    def _published_service_supports_work_format(work_format: str):
        formats = SpecialistService.extra_metadata["service_delivery"]["formats"]
        has_known_format = func.coalesce(
            or_(*(formats.contains([code]) for code in SEARCH_SERVICE_FORMATS.values())),
            False,
        )
        return or_(
            formats.contains([SEARCH_SERVICE_FORMATS[work_format]]),
            and_(~has_known_format, ProfessionalCabinet.work_format == work_format),
        )

    @staticmethod
    def _published_service_matches_client_point(work_format, distance):
        delivery = SpecialistService.extra_metadata[DELIVERY_KEY]
        formats = delivery["formats"]
        radius_json = delivery["coverage_radius_km"]
        radius_text = radius_json.astext
        radius = case(
            (and_(func.jsonb_typeof(radius_json) == "number",
                  radius_text.in_(tuple(str(km) for km in SERVICE_COVERAGE_RADII_KM))),
             cast(radius_text, Integer)),
        )
        at_client = func.coalesce(
            and_(func.jsonb_typeof(formats) == "array", formats.has_key("at_client")),
            False,
        )
        if work_format == "at_client":
            return and_(at_client, radius.isnot(None), distance <= radius)
        mobile_only = and_(
            at_client,
            ~func.coalesce(formats.has_key("at_provider"), False),
            ~func.coalesce(formats.has_key("remote"), False),
        )
        return or_(~mobile_only, radius.is_(None), distance <= radius)

    @classmethod
    def _cabinet_service_search_conditions(cls, title: str | None, work_format: str | None, distance=None) -> tuple:
        published = select(SpecialistService.id).where(cls._published_service_scope(
            tenant_id=ProfessionalCabinet.tenant_id,
            specialist_id=ProfessionalCabinet.specialist_id,
            cabinet_id=ProfessionalCabinet.id,
            title=title or None,
        )).correlate(ProfessionalCabinet, City)

        if distance is not None and work_format in (None, "at_client"):
            eligible = published.where(cls._published_service_matches_client_point(work_format, distance)).exists()
            if title or work_format == "at_client":
                return (eligible,)
            return (or_(eligible, ~published.exists()),)

        if work_format in SEARCH_SERVICE_FORMATS:
            matching = published.where(cls._published_service_supports_work_format(work_format)).exists()
            if title:
                return (matching,)
            legacy_cabinet = and_(~published.exists(), ProfessionalCabinet.work_format == work_format)
            return (or_(matching, legacy_cabinet),)

        conditions = []
        if title:
            conditions.append(published.exists())
        if work_format:
            conditions.append(ProfessionalCabinet.work_format == work_format)
        return tuple(conditions)

    async def get_published_service_title(
        self, *, tenant_id: UUID, specialist_id: UUID, cabinet_id: UUID, title: str,
    ) -> str | None:
        return await self.session.scalar(
            select(SpecialistService.title)
            .where(self._published_service_scope(
                tenant_id=tenant_id, specialist_id=specialist_id, cabinet_id=cabinet_id, title=title,
            ))
            .order_by(SpecialistService.id)
            .limit(1)
        )

    async def search_professional_cabinets(
        self,
        filters: SpecialistSearchFilters,
        *,
        tenant_id: UUID,
    ) -> list[
        tuple[
            Specialist,
            ProfessionalCabinet,
        ]
    ]:
        premium_promotion_exists = (
            self._active_cabinet_promotion_exists(
                "premium"
            )
        )
        promotion_priority = (
            self._cabinet_promotion_priority_expression()
        )

        stmt = (
            select(
                Specialist,
                ProfessionalCabinet,
            )
            .join(
                ProfessionalCabinet,
                ProfessionalCabinet.specialist_id
                == Specialist.id,
            )
            .join(
                User,
                User.id == Specialist.user_id,
            )
            .outerjoin(
                ReputationScore,
                and_(
                    ReputationScore.tenant_id
                    == ProfessionalCabinet.tenant_id,
                    ReputationScore.target_type
                    == "professional_cabinet",
                    ReputationScore.target_id
                    == ProfessionalCabinet.id,
                ),
            )
            .where(
                Specialist.tenant_id == tenant_id,
                ProfessionalCabinet.tenant_id
                == tenant_id,
                Specialist.status
                != "deleted",
                User.status.notin_(
                    [
                        "blocked",
                        "deleted",
                    ]
                ),
                ProfessionalCabinet.is_active.is_(
                    True
                ),
                ProfessionalCabinet.moderation_status.in_(
                    PUBLIC_CABINET_MODERATION_STATUSES
                ),
            )
        )
        stmt = stmt.where(*self._cabinet_service_search_conditions(filters.service_title_query, filters.work_format))
        if filters.status:
            stmt = stmt.where(
                ProfessionalCabinet.moderation_status
                == filters.status
            )
        if filters.city_id:
            stmt = stmt.where(
                ProfessionalCabinet.city_id
                == filters.city_id
            )

        if filters.country_id:
            stmt = stmt.where(
                ProfessionalCabinet.country_id
                == filters.country_id
            )

        if filters.category_id:
            stmt = stmt.where(
                ProfessionalCabinet.category_id
                == filters.category_id
            )

        profession_ids = list(
            filters.profession_ids or []
        )
        if (
            filters.profession_id
            and filters.profession_id
            not in profession_ids
        ):
            profession_ids.append(
                filters.profession_id
            )

        if profession_ids:
            stmt = stmt.where(
                ProfessionalCabinet.profession_id.in_(
                    profession_ids
                )
            )

        if filters.language_code:
            language_exists = exists(
                select(
                    SpecialistLanguage.id
                ).where(
                    SpecialistLanguage.specialist_id
                    == Specialist.id,
                    SpecialistLanguage.language_code
                    == filters.language_code.lower(),
                )
            )
            stmt = stmt.where(language_exists)

        if filters.premium_only:
            stmt = stmt.where(
                premium_promotion_exists
            )

        if filters.verified_only:
            stmt = stmt.where(
                Specialist.is_verified.is_(True)
            )

        if filters.available_only:
            stmt = stmt.where(
                ProfessionalCabinet.availability_status
                == "available"
            )

        if filters.rating_min is not None:
            stmt = stmt.where(
                func.coalesce(
                    ReputationScore.score,
                    0,
                )
                >= filters.rating_min
            )

        stmt = (
            stmt.order_by(
                premium_promotion_exists.desc(),
                promotion_priority.desc(),
                func.coalesce(
                    ReputationScore.score,
                    0,
                ).desc(),
                Specialist.is_verified.desc(),
                func.coalesce(
                    ReputationScore.review_count,
                    0,
                ).desc(),
                ProfessionalCabinet.updated_at.desc(),
                ProfessionalCabinet.id.asc(),
            )
            .offset(filters.normalized_offset)
            .limit(filters.query_limit)
        )

        result = await self.session.execute(
            stmt
        )
        return list(result.tuples().all())

    async def list_active_with_coordinates(
        self,
        *,
        category_id: UUID | None = None,
        country_id: UUID | None = None,
        profession_id: UUID | None = None,
        profession_ids: list[UUID] | None = None,
        language_code: str | None = None,
        verified_only: bool = False,
        premium_only: bool = False,
        available_only: bool = False,
        rating_min: float | None = None,
        work_format: str | None = None,
        limit: int = 200,
    ) -> list[Specialist]:
        stmt = (
            select(Specialist)
            .join(User, User.id == Specialist.user_id)
            .where(
                Specialist.status.in_(
    PUBLIC_SPECIALIST_STATUSES
),
                User.status.notin_(["blocked", "deleted"]),
                or_(
                    Specialist.latitude.isnot(None),
                    exists(
                        select(SpecialistLocation.id).where(
                            SpecialistLocation.specialist_id == Specialist.id,
                            SpecialistLocation.is_current.is_(True),
                            SpecialistLocation.latitude.isnot(None),
                            SpecialistLocation.longitude.isnot(None),
                        )
                    ),
                ),
            )
        )

        if country_id:
            current_location_in_country = exists(
                select(SpecialistLocation.id).where(
                    SpecialistLocation.specialist_id == Specialist.id,
                    SpecialistLocation.is_current.is_(True),
                    SpecialistLocation.country_id == country_id,
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.country_id == country_id,
                    current_location_in_country,
                )
            )

        if category_id:
            category_exists = exists(
                select(SpecialistProfession.id).where(
                    SpecialistProfession.specialist_id == Specialist.id,
                    SpecialistProfession.category_id == category_id,
                    SpecialistProfession.status == "active",
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.category_id == category_id,
                    category_exists,
                )
            )

        profession_ids = list(profession_ids or [])
        if profession_id and profession_id not in profession_ids:
            profession_ids.append(profession_id)

        if profession_ids:
            profession_exists = exists(
                select(SpecialistProfession.id).where(
                    SpecialistProfession.specialist_id == Specialist.id,
                    SpecialistProfession.profession_id.in_(profession_ids),
                    SpecialistProfession.status == "active",
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.profession_id.in_(profession_ids),
                    profession_exists,
                )
            )


        if language_code:
            language_exists = exists(
                select(SpecialistLanguage.id).where(
                    SpecialistLanguage.specialist_id == Specialist.id,
                    SpecialistLanguage.language_code == language_code.lower(),
                )
            )
            stmt = stmt.where(language_exists)


        if premium_only:
            stmt = stmt.where(Specialist.is_premium.is_(True))

        if verified_only:
            stmt = stmt.where(Specialist.is_verified.is_(True))

        if available_only:
            stmt = stmt.where(Specialist.is_available.is_(True))

        if rating_min is not None:
            stmt = stmt.where(Specialist.rating >= rating_min)

        if work_format:
            stmt = stmt.where(Specialist.work_format == work_format)

        stmt = stmt.order_by(
            Specialist.is_premium.desc(),
            Specialist.priority_score.desc(),
            Specialist.rating.desc(),
            Specialist.is_verified.desc(),
            Specialist.reviews_count.desc(),
            Specialist.updated_at.desc(),
            Specialist.id.asc(),
        ).limit(max(1, int(limit)))

        result = await self.session.execute(stmt)
        return list(result.scalars().all())
    
    @staticmethod
    def _cabinet_city_distance(latitude: float, longitude: float):
        lat1, lon1 = func.radians(literal(latitude)), func.radians(literal(longitude))
        lat2, lon2 = func.radians(City.latitude), func.radians(City.longitude)
        haversine = (
            func.pow(func.sin((lat2 - lat1) / 2), 2)
            + func.cos(lat1) * func.cos(lat2) * func.pow(func.sin((lon2 - lon1) / 2), 2)
        )
        bounded = case((haversine > 1.0, 1.0), else_=haversine)
        return 6371.0 * 2 * func.asin(func.sqrt(bounded))

    async def search_professional_cabinets_within_radius(
        self,
        *,
        tenant_id: UUID,
        latitude: float,
        longitude: float,
        radius_km: float,
        country_wide: bool = False,
        country_id: UUID | None = None,
        category_id: UUID | None = None,
        profession_id: UUID | None = None,
        profession_ids: list[UUID] | None = None,
        language_code: str | None = None,
        verified_only: bool = False,
        premium_only: bool = False,
        available_only: bool = False,
        rating_min: float | None = None,
        work_format: str | None = None,
        limit: int = 200,
        service_title_query: str | None = None,
        sort_by: str = "distance",
    ) -> list[
        tuple[
            Specialist,
            ProfessionalCabinet,
            float | None,
        ]
    ]:
        premium_promotion_exists = (
            self._active_cabinet_promotion_exists(
                "premium"
            )
        )
        promotion_priority = (
            self._cabinet_promotion_priority_expression()
        )

        geographic_distance = self._cabinet_city_distance(latitude, longitude)
        distance_expr = case(
            (and_(ProfessionalCabinet.work_format == "remote", work_format not in {"at_client", "at_specialist"}), None),
            else_=geographic_distance,
        ).label("distance_km")

        stmt = (
            select(
                Specialist,
                ProfessionalCabinet,
                distance_expr,
            )
            .join(
                ProfessionalCabinet,
                ProfessionalCabinet.specialist_id
                == Specialist.id,
            )
            .join(
                User,
                User.id == Specialist.user_id,
            )
            .outerjoin(
                ReputationScore,
                and_(
                    ReputationScore.tenant_id
                    == ProfessionalCabinet.tenant_id,
                    ReputationScore.target_type
                    == "professional_cabinet",
                    ReputationScore.target_id
                    == ProfessionalCabinet.id,
                ),
            )
            .outerjoin(
                City,
                City.id
                == ProfessionalCabinet.city_id,
            )
            .where(
                Specialist.tenant_id == tenant_id,
                ProfessionalCabinet.tenant_id
                == tenant_id,
                Specialist.status
                != "deleted",
                User.status.notin_(
                    [
                        "blocked",
                        "deleted",
                    ]
                ),
                ProfessionalCabinet.is_active.is_(
                    True
                ),
                ProfessionalCabinet.moderation_status.in_(
                    PUBLIC_CABINET_MODERATION_STATUSES
                ),
            )
        )

        if country_id:
            stmt = stmt.where(
                ProfessionalCabinet.country_id
                == country_id
            )

        if category_id:
            stmt = stmt.where(
                ProfessionalCabinet.category_id
                == category_id
            )

        coverage_distance = None if country_wide else geographic_distance
        stmt = stmt.where(*self._cabinet_service_search_conditions(service_title_query, work_format, coverage_distance))

        selected_profession_ids = list(
            profession_ids or []
        )
        if (
            profession_id
            and profession_id
            not in selected_profession_ids
        ):
            selected_profession_ids.append(
                profession_id
            )

        if selected_profession_ids:
            stmt = stmt.where(
                ProfessionalCabinet.profession_id.in_(
                    selected_profession_ids
                )
            )

        if language_code:
            language_exists = exists(
                select(
                    SpecialistLanguage.id
                ).where(
                    SpecialistLanguage.specialist_id
                    == Specialist.id,
                    SpecialistLanguage.language_code
                    == language_code.lower(),
                )
            )
            stmt = stmt.where(language_exists)

        if premium_only:
            stmt = stmt.where(
                premium_promotion_exists
            )

        if verified_only:
            stmt = stmt.where(
                Specialist.is_verified.is_(True)
            )

        if available_only:
            stmt = stmt.where(
                ProfessionalCabinet.availability_status
                == "available"
            )

        if rating_min is not None:
            stmt = stmt.where(
                func.coalesce(
                    ReputationScore.score,
                    0,
                )
                >= rating_min
            )

        if not country_wide:
            stmt = stmt.where(
                City.latitude.isnot(None),
                City.longitude.isnot(None),
                geographic_distance <= radius_km,
            )

        distance_order = distance_expr.asc().nulls_last()
        promotion_order = (premium_promotion_exists.desc(), promotion_priority.desc())
        first_order = (
            (distance_order, *promotion_order) if sort_by == "distance"
            else (*promotion_order, distance_order)
        )
        stmt = (
            stmt.order_by(
                *first_order,
                func.coalesce(
                    ReputationScore.score,
                    0,
                ).desc(),
                Specialist.is_verified.desc(),
                func.coalesce(
                    ReputationScore.review_count,
                    0,
                ).desc(),
                ProfessionalCabinet.updated_at.desc(),
                ProfessionalCabinet.id.asc(),
            )
            .limit(max(1, int(limit)))
        )

        result = await self.session.execute(
            stmt
        )

        return [
            (
                specialist,
                cabinet,
                (
                    float(distance)
                    if distance is not None
                    else None
                ),
            )
            for specialist, cabinet, distance
            in result.all()
        ]

    async def search_within_radius(
        self,
        *,
        latitude: float,
        longitude: float,
        radius_km: float,
        country_wide: bool = False,
        country_id: UUID | None = None,
        category_id: UUID | None = None,
        profession_id: UUID | None = None,
        profession_ids: list[UUID] | None = None,
        language_code: str | None = None,
        verified_only: bool = False,
        premium_only: bool = False,
        available_only: bool = False,
        rating_min: float | None = None,
        work_format: str | None = None,
        limit: int = 200,
    ) -> list[tuple[Specialist, float | None]]:
        distance_expr = self._distance_km_expression(
            latitude=latitude,
            longitude=longitude,
        ).label("distance_km")

        stmt = (
            select(Specialist, distance_expr)
            .join(User, User.id == Specialist.user_id)
            .outerjoin(
                SpecialistLocation,
                (SpecialistLocation.specialist_id == Specialist.id)
                & (SpecialistLocation.is_current.is_(True)),
            )
            .where(
                Specialist.status.in_(
    PUBLIC_SPECIALIST_STATUSES
),
                User.status.notin_(["blocked", "deleted"]),
)
        )

        if country_id:
            stmt = stmt.where(
                or_(
                    Specialist.country_id == country_id,
                    SpecialistLocation.country_id == country_id,
                )
            )

        if category_id:
            category_exists = exists(
                select(SpecialistProfession.id).where(
                    SpecialistProfession.specialist_id == Specialist.id,
                    SpecialistProfession.category_id == category_id,
                    SpecialistProfession.status == "active",
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.category_id == category_id,
                    category_exists,
                )
            )

        profession_ids = list(profession_ids or [])
        if profession_id and profession_id not in profession_ids:
            profession_ids.append(profession_id)

        if profession_ids:
            profession_exists = exists(
                select(SpecialistProfession.id).where(
                    SpecialistProfession.specialist_id == Specialist.id,
                    SpecialistProfession.profession_id.in_(profession_ids),
                    SpecialistProfession.status == "active",
                )
            )
            stmt = stmt.where(
                or_(
                    Specialist.profession_id.in_(profession_ids),
                    profession_exists,
                )
            )

        if language_code:
            language_exists = exists(
                select(SpecialistLanguage.id).where(
                    SpecialistLanguage.specialist_id == Specialist.id,
                    SpecialistLanguage.language_code == language_code.lower(),
                )
            )
            stmt = stmt.where(language_exists)

        if premium_only:
            stmt = stmt.where(Specialist.is_premium.is_(True))

        if verified_only:
            stmt = stmt.where(Specialist.is_verified.is_(True))

        if available_only:
            stmt = stmt.where(Specialist.is_available.is_(True))

        if rating_min is not None:
            stmt = stmt.where(Specialist.rating >= rating_min)

        if work_format:
            stmt = stmt.where(Specialist.work_format == work_format)

        if not country_wide:
            stmt = stmt.where(
        or_(
            Specialist.latitude.isnot(None),
            SpecialistLocation.latitude.isnot(None),
        ),
        or_(
            Specialist.longitude.isnot(None),
            SpecialistLocation.longitude.isnot(None),
        ),
        distance_expr <= radius_km,
    )

        stmt = stmt.order_by(
            Specialist.is_premium.desc(),
            Specialist.priority_score.desc(),
            distance_expr.asc().nulls_last(),
            Specialist.rating.desc(),
            Specialist.is_verified.desc(),
            Specialist.reviews_count.desc(),
            Specialist.updated_at.desc(),
            Specialist.id.asc(),
        ).limit(max(1, int(limit)))

        result = await self.session.execute(stmt)

        return [
    (
        specialist,
        float(distance) if distance is not None else None,
    )
    for specialist, distance in result.all()
]

    async def get_current_locations_by_specialist_ids(
        self,
        specialist_ids: list[UUID],
    ) -> dict[UUID, SpecialistLocation]:
        if not specialist_ids:
            return {}

        result = await self.session.execute(
            select(SpecialistLocation).where(
                SpecialistLocation.specialist_id.in_(specialist_ids),
                SpecialistLocation.is_current.is_(True),
                SpecialistLocation.latitude.isnot(None),
                SpecialistLocation.longitude.isnot(None),
            )
        )

        locations = result.scalars().all()
        return {
            location.specialist_id: location
            for location in locations
        }

    async def get_user_metrics_by_specialist_ids(
        self,
        specialist_ids: list[UUID],
    ) -> dict[UUID, dict]:
        if not specialist_ids:
            return {}

        result = await self.session.execute(
            select(
                Specialist.id,
                User.profile_completion_score,
                User.risk_score,
            )
            .join(User, User.id == Specialist.user_id)
            .where(Specialist.id.in_(specialist_ids))
        )

        return {
            specialist_id: {
                "profile_completion_score": profile_completion_score or 0,
                "risk_score": risk_score or 0,
            }
            for specialist_id, profile_completion_score, risk_score in result.all()
        }
