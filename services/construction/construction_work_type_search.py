"""Authorized catalog search for survey work selection."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from services.construction.construction_areas import CONSTRUCTION_PROJECT_AREA_TYPES
from services.construction.construction_elements import CONSTRUCTION_AREA_ELEMENT_TYPES
from services.construction.construction_grants import ConstructionAccessContextResolver
from services.construction.construction_permissions import (
    ConstructionPermissionDeniedError, ConstructionScopeDeniedError, require_construction_access,
)
from services.construction.construction_project_read import ConstructionProjectReadService
from services.construction.construction_projects import ConstructionProjectNotFoundError


WorkTypeSource = Literal["MASTER", "ORGANIZATION"]
MIN_DISPLAY_ORDER = -(2**31)
UNCONFIGURED_DISPLAY_ORDER = 2**31


def _valid_order(rank, order):
    return (
        type(rank) is int and rank in (0, 1)
        and type(order) is int and MIN_DISPLAY_ORDER <= order <= UNCONFIGURED_DISPLAY_ORDER
    )


class WorkTypeSearchValidationError(ValueError):
    pass


class WorkTypeSearchOperationError(Exception):
    pass


class WorkTypeContextNotFound(Exception):
    pass


class WorkTypeSearchMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    work_type_source: WorkTypeSource
    work_type_id: UUID
    version_id: UUID
    code: str = Field(min_length=1)
    version: int = Field(ge=1)
    name: str = Field(min_length=1)
    label_override: str | None
    localized_name: str | None
    source_language: str = Field(min_length=1, max_length=10)
    survey_phase_code: str = Field(min_length=1)


@dataclass(frozen=True)
class WorkTypeSearchCursor:
    tenant_id: UUID
    user_id: UUID
    project_id: UUID
    query: str
    language_code: str
    work_type_source: WorkTypeSource
    work_type_id: UUID
    preferred_rank: int
    display_order: int


@dataclass(frozen=True)
class WorkTypeSearchPage:
    items: tuple[WorkTypeSearchMatch, ...]
    next_cursor: WorkTypeSearchCursor | None


class ConstructionWorkTypeSearchService:
    def __init__(self, *, session, repository, access_repository, project_repository, now_provider=None):
        if any(repo.session is not session for repo in (repository, access_repository, project_repository)):
            raise ValueError("Work-type search requires shared-session repositories.")
        self.session = session
        self.repository = repository
        self.access = access_repository
        self.projects = ConstructionProjectReadService(repository=project_repository)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.resolver = ConstructionAccessContextResolver(repository=access_repository, now_provider=self._now)

    def _now(self):
        now = self.now_provider()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise WorkTypeSearchOperationError("Work-type search clock must be aware.")
        return now.astimezone(timezone.utc)

    async def _authorize(self, actor, project_id):
        if self.session.in_transaction() is not True:
            raise WorkTypeSearchOperationError("Active Construction transaction required.")
        if await self.access.has_active_platform_membership(tenant_id=actor.tenant_id, user_id=actor.user_id) is not True:
            raise ConstructionPermissionDeniedError("Work-type search membership is unavailable.")
        context = await self.resolver.resolve(actor=actor)
        require_construction_access(
            actor=actor, access_context=context, permission_code="construction.measurements.edit",
            project_id=project_id,
        )
        await self.projects.get_project(actor=actor, access_context=context, project_id=project_id)

    @staticmethod
    def _require_actor(actor):
        if (
            getattr(actor, "status", None) != "active"
            or not isinstance(getattr(actor, "tenant_id", None), UUID)
            or not isinstance(getattr(actor, "user_id", None), UUID)
        ):
            raise ConstructionPermissionDeniedError("Work-type search identity is unavailable.")

    @staticmethod
    def _language(actor):
        language = getattr(actor, "language_code", None)
        if not isinstance(language, str) or not 1 <= len(language) <= 10:
            raise WorkTypeSearchOperationError("Work-type search language is unavailable.")
        return language

    @staticmethod
    def _items(rows, *, tenant_id, maximum, position=None):
        if not isinstance(rows, (tuple, list)) or len(rows) > maximum:
            raise WorkTypeSearchOperationError("Work-type search page differs.")
        items = []
        for row in rows:
            item = WorkTypeSearchMatch.model_validate({
                key: value for key, value in row.items()
                if key not in {"tenant_id", "preferred_rank", "display_order"}
            })
            tenant = tenant_id if item.work_type_source == "ORGANIZATION" else None
            rank, order = row["preferred_rank"], row["display_order"]
            key = (rank, order, item.work_type_source, item.work_type_id)
            if (
                row["tenant_id"] != tenant or not _valid_order(rank, order)
                or position is not None and key <= position
            ):
                raise WorkTypeSearchOperationError("Work-type search row context differs.")
            items.append(item)
            position = key
        return tuple(items)

    async def suggestions(
        self, *, actor, project_id, area_id, template_version_id, section_id, element_id=None, limit=10,
    ):
        self._require_actor(actor)
        if (
            not all(isinstance(value, UUID) for value in (project_id, area_id, template_version_id, section_id))
            or (element_id is not None and not isinstance(element_id, UUID))
            or type(limit) is not int or not 1 <= limit <= 20
        ):
            raise WorkTypeSearchValidationError("Invalid work-type survey context.")
        try:
            with self.session.no_autoflush:
                await self._authorize(actor, project_id)
                as_of = self._now()
                context = await self.repository.read_context(
                    tenant_id=actor.tenant_id, project_id=project_id, area_id=area_id, element_id=element_id,
                    template_version_id=template_version_id, section_id=section_id, as_of=as_of,
                )
                if context is None:
                    await self._authorize(actor, project_id)
                    raise WorkTypeContextNotFound("Survey context is unavailable.")
                area_type, element_type, phase_code = (
                    context["area_type"], context["element_type"], context["phase_code"],
                )
                if (
                    area_type not in CONSTRUCTION_PROJECT_AREA_TYPES
                    or (element_id is None) != (element_type is None)
                    or (element_type is not None and element_type not in CONSTRUCTION_AREA_ELEMENT_TYPES)
                    or not isinstance(phase_code, str) or not phase_code
                ):
                    raise WorkTypeSearchOperationError("Stored survey context differs.")

                rows = await self.repository.list_context_candidates(
                    tenant_id=actor.tenant_id, as_of=as_of, language=self._language(actor),
                    phase_code=phase_code, area_type=area_type, element_type=element_type, limit=limit,
                )
                await self._authorize(actor, project_id)
                items = self._items(rows, tenant_id=actor.tenant_id, maximum=limit)
                if any(item.survey_phase_code != phase_code for item in items):
                    raise WorkTypeSearchOperationError("Suggested work phase differs.")
                return items
        except (
            ConstructionPermissionDeniedError, ConstructionScopeDeniedError, ConstructionProjectNotFoundError,
            WorkTypeContextNotFound, WorkTypeSearchOperationError,
        ):
            raise
        except Exception:
            raise WorkTypeSearchOperationError("Work-type suggestions failed.") from None

    async def search(self, *, actor, project_id, query, limit=20, after=None):
        self._require_actor(actor)
        if (
            not isinstance(project_id, UUID) or not isinstance(query, str) or not query.strip()
            or len(query) > 120 or "\x00" in query or type(limit) is not int or not 1 <= limit <= 100
        ):
            raise WorkTypeSearchValidationError("Invalid work-type search query.")
        query = query.strip()
        language = self._language(actor)
        position = None
        if after is not None:
            if (
                not isinstance(after, WorkTypeSearchCursor)
                or (after.tenant_id, after.user_id, after.project_id, after.query, after.language_code)
                != (actor.tenant_id, actor.user_id, project_id, query, language)
                or after.work_type_source not in ("MASTER", "ORGANIZATION")
                or not isinstance(after.work_type_id, UUID)
                or not _valid_order(after.preferred_rank, after.display_order)
            ):
                raise WorkTypeSearchValidationError("Work-type search cursor context differs.")
            position = (after.preferred_rank, after.display_order, after.work_type_source, after.work_type_id)

        try:
            with self.session.no_autoflush:
                await self._authorize(actor, project_id)
                rows = await self.repository.search(
                    tenant_id=actor.tenant_id, as_of=self._now(), query=query,
                    language=language, limit=limit + 1, after=position,
                )
                await self._authorize(actor, project_id)
                items = self._items(rows, tenant_id=actor.tenant_id, maximum=limit + 1, position=position)
                cursor = None
                if len(items) > limit:
                    last = items[limit - 1]
                    last_row = rows[limit - 1]
                    cursor = WorkTypeSearchCursor(
                        actor.tenant_id, actor.user_id, project_id, query, language,
                        last.work_type_source, last.work_type_id, last_row["preferred_rank"], last_row["display_order"],
                    )
                return WorkTypeSearchPage(tuple(items[:limit]), cursor)
        except (
            ConstructionPermissionDeniedError, ConstructionScopeDeniedError,
            ConstructionProjectNotFoundError, WorkTypeSearchOperationError,
        ):
            raise
        except Exception:
            raise WorkTypeSearchOperationError("Work-type search failed.") from None


def build_construction_work_type_search_service(session):
    from database.repositories.construction import ConstructionAccessRepository, ConstructionProjectRepository
    from database.repositories.construction.construction_work_type_search import ConstructionWorkTypeSearchRepository

    return ConstructionWorkTypeSearchService(
        session=session, repository=ConstructionWorkTypeSearchRepository(session),
        access_repository=ConstructionAccessRepository(session), project_repository=ConstructionProjectRepository(session),
    )

# CON_039_T57_PROJECT_SUGGESTIONS_HTTP_V1
