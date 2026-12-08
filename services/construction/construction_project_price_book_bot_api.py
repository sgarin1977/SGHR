"""Read and explicitly select a project price book through the existing scoped API."""
from uuid import UUID

from api.construction_project_localization import PlainProjectMeta
from api.construction_project_price_book_recommendations import RECOMMENDATIONS_SELECTOR
from api.routes.construction_project_patch import ProjectPriceBookPatchEnvelope, ProjectPriceBookPatchRequest
from api.routes.construction_project_read import ProjectDetailsResponse, ProjectPriceBookRecommendationsMeta
from services.construction.construction_language_bot_api import ConstructionLanguageBotApi, problem


class ProjectPriceBookBotApi(ConstructionLanguageBotApi):
    async def _project(
        self, *, project_id, telegram_user_id, tenant_id, expected_user_id,
        expected_client_id=None, recommendations=False,
    ):
        if (
            not isinstance(project_id, UUID) or not project_id.int
            or not isinstance(expected_user_id, UUID) or not expected_user_id.int
            or expected_client_id is not None and not isinstance(expected_client_id, UUID)
        ):
            raise problem(422, "validation_error")
        session, home = await self._session(
            telegram_user_id=telegram_user_id, tenant_id=tenant_id, expected_user_id=expected_user_id,
        )
        params = {RECOMMENDATIONS_SELECTOR: "true"} if recommendations else None
        result = await self.entry.api.construction._request(
            "GET", f"construction/projects/{project_id}", session=session, params=params,
        )
        try:
            item = ProjectDetailsResponse.model_validate(result.data)
            meta_schema = ProjectPriceBookRecommendationsMeta if recommendations else PlainProjectMeta
            meta = meta_schema.model_validate(result.meta)
            caps = meta.capabilities
            language = home["language"]
            if (
                item.id != project_id or item.tenant_id != session.tenant_id
                or not isinstance(language, str) or not language.strip()
                or not {"can_read_pricing_adjustments", "can_edit_pricing_adjustments", "can_edit_project"} <= caps.keys()
            ):
                raise ValueError("Project price book context differs.")
        except (AttributeError, KeyError, TypeError, ValueError):
            raise problem() from None
        if expected_client_id is not None and item.client_id != expected_client_id:
            raise problem(409, "SOURCE_CONTEXT_CHANGED")
        if caps["can_read_pricing_adjustments"] is not True:
            raise problem(403, "permission_required")
        can_select = (
            caps["can_edit_project"] and caps["can_edit_pricing_adjustments"]
            and item.status not in ("completed", "cancelled")
        )
        return session, item, meta, language, can_select

    async def read(self, *, recommendations=True, **binding):
        session, item, meta, language, can_select = await self._project(
            recommendations=recommendations, **binding,
        )
        result = {
            "actor_user_id": str(session.user_id), "project_id": str(item.id),
            "project_name": item.name, "language": language, "currency": item.currency,
            "row_version": item.row_version, "can_select": can_select,
            "selected_book_id": str(item.price_book_id) if item.price_book_id is not None else None,
        }
        if recommendations:
            suggestions = meta.price_book_recommendations
            ids = {book.id for book in suggestions.items}
            if len(ids) != len(suggestions.items) or any(
                not book.id.int or not book.name.strip()
                or not book.valid_from <= suggestions.as_of <= book.valid_until
                or item.currency is not None and book.currency != item.currency
                for book in suggestions.items
            ):
                raise problem()
            result["recommendations"] = suggestions.model_dump(mode="json")
        return result

    async def select(self, *, price_book_id, expected_row_version, **binding):
        if not isinstance(price_book_id, UUID) or not price_book_id.int:
            raise problem(422, "validation_error")
        try:
            body = ProjectPriceBookPatchRequest(
                price_book_id=price_book_id, expected_row_version=expected_row_version,
            )
        except ValueError:
            raise problem(422, "validation_error") from None
        session, current, _, _, can_select = await self._project(**binding)
        if not can_select:
            raise problem(403, "permission_required")
        if current.row_version != expected_row_version:
            raise problem(409, "ROW_VERSION_CONFLICT")

        result = await self.entry.api.construction._request(
            "PATCH", f"construction/projects/{current.id}", session=session,
            json_body=body.model_dump(mode="json"),
        )
        try:
            envelope = ProjectPriceBookPatchEnvelope.model_validate({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            })
            receipt = envelope.data
            changed = current.price_book_id != price_book_id
            if (
                envelope.meta != {} or receipt.id != current.id or receipt.price_book_id != price_book_id
                or receipt.row_version != expected_row_version + int(changed)
            ):
                raise ValueError("Project price book receipt differs.")
        except (AttributeError, TypeError, ValueError):
            raise problem() from None
        return receipt
