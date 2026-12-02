"""Opt-in project price book recommendations for the existing details route."""
from contextlib import asynccontextmanager
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from api.dependencies import get_api_session
from api.routes.construction import get_construction_scoped_session
from services.construction.construction_foundation import ConstructionRowVersionConflictError
from services.construction.construction_project_price_book import (
    ProjectPriceBookRecommendations, build_project_price_book_service,
)

RECOMMENDATIONS_SELECTOR = "include_price_book_recommendations"


class RecommendedPriceBookData(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    id: UUID
    name: StrictStr
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    valid_from: date
    valid_until: date
    geographic_match: Literal["CITY", "REGION", "COUNTRY"]


class ProjectPriceBookRecommendationsData(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    as_of: date
    items: list[RecommendedPriceBookData]


async def get_project_price_book_recommender(
    include_price_book_recommendations: Literal["false", "true"] = Query(default="false"),
    session=Depends(get_construction_scoped_session),
):
    if include_price_book_recommendations == "false":
        yield None
        return
    async with asynccontextmanager(get_api_session)() as platform_session:
        yield build_project_price_book_service(session=session, platform_session=platform_session)


def public_price_book_recommendations(result, *, project_id, row_version, as_of):
    if not isinstance(result, ProjectPriceBookRecommendations) or result.project_id != project_id or result.as_of != as_of:
        raise ValueError("Project price book recommendations context differs.")
    if result.row_version != row_version:
        raise ConstructionRowVersionConflictError()
    return ProjectPriceBookRecommendationsData.model_validate(result)
