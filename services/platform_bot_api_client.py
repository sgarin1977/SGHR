"""API transport for the trusted in-process Telegram dispatcher."""
from dataclasses import dataclass, field
import json
import re
from uuid import UUID

import httpx
from pydantic import SecretStr

from api.platform_bot_context import bind_platform_bot_api_context
from services.construction.construction_api_client import (
    ConstructionApiClient,
    ConstructionApiClientError,
    ConstructionApiResult,
    MAX_RESPONSE_BYTES,
    PlatformApiClientSession,
)


def failure(status=502, code="invalid_api_response", request_id=None):
    return ConstructionApiClientError(
        status_code=status, code=code, request_id=request_id
    )


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate API response field.")
        result[key] = value
    return result


@dataclass(frozen=True)
class PlatformBotApiTokens:
    session: PlatformApiClientSession
    refresh_token: SecretStr = field(repr=False)
    expires_in: int


class PlatformBotApiClient:
    """Uses registered API routes; never calls repositories or domain services."""

    def __init__(self, *, application, context):
        bound = bind_platform_bot_api_context(application, context=context)
        self._http = httpx.AsyncClient(
            base_url="http://127.0.0.1",
            transport=httpx.ASGITransport(
                app=bound, raise_app_exceptions=False
            ),
            follow_redirects=False,
            timeout=10.0,
        )
        self.construction = ConstructionApiClient(http=self._http)

    async def __aenter__(self):
        await self._http.__aenter__()
        return self

    async def __aexit__(self, *args):
        await self._http.__aexit__(*args)

    async def _bootstrap(self, method, suffix, **kwargs):
        return await self._request(
            method, "/api/v1/platform/bot/" + suffix, **kwargs
        )

    async def _request(self, method, path, *, idempotency_key=None, content_type=None, **kwargs):
        headers = {"Accept": "application/json"}
        if content_type is not None:
            headers["Content-Type"] = content_type
        if idempotency_key is not None:
            if (
                not isinstance(idempotency_key, str)
                or not idempotency_key.strip() or len(idempotency_key) > 255
            ):
                raise ValueError("Idempotency key is invalid.")
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with self._http.stream(
                method,
                path,
                headers=headers,
                follow_redirects=False,
                **kwargs,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise failure(code="api_redirect_denied")

                parts, size = [], 0
                async for part in response.aiter_bytes():
                    size += len(part)
                    if size > MAX_RESPONSE_BYTES:
                        raise failure(code="api_response_too_large")
                    parts.append(part)

                try:
                    body = json.loads(
                        b"".join(parts), object_pairs_hook=unique_fields
                    )
                except (ValueError, UnicodeError):
                    raise failure() from None

                if not isinstance(body, dict):
                    raise failure()

                if not 200 <= response.status_code < 300:
                    error = body.get("error")
                    if not isinstance(error, dict):
                        raise failure()
                    code = error.get("code")
                    if (
                        not isinstance(code, str)
                        or not re.fullmatch(
                            r"[A-Za-z][A-Za-z0-9_.-]{0,95}", code
                        )
                    ):
                        raise failure()
                    request_id = error.get("request_id")
                    if (
                        not isinstance(request_id, str)
                        or not 1 <= len(request_id) <= 128
                    ):
                        request_id = None
                    raise failure(response.status_code, code, request_id)

                if (
                    set(body) != {"data", "meta", "request_id"}
                    or not isinstance(body["data"], (dict, list))
                    or not isinstance(body["meta"], dict)
                    or not isinstance(body["request_id"], str)
                    or not 1 <= len(body["request_id"]) <= 128
                ):
                    raise failure()

                return ConstructionApiResult(
                    body["data"], body["meta"], body["request_id"]
                )
        except httpx.TimeoutException:
            raise failure(504, "api_timeout") from None
        except httpx.HTTPError:
            raise failure(503, "api_unavailable") from None

    async def own_client_link_state(self, *, client_id, expected_user_id):
        from api.routes.construction_client_own_link_state import ClientOwnLinkStateResponse

        if not all(isinstance(value, UUID) for value in (client_id, expected_user_id)):
            raise ValueError("Own-link identifiers must be UUIDs.")
        result = await self._bootstrap(
            "GET", "client-links/" + str(client_id) + "/self",
            params={"expected_user_id": str(expected_user_id)},
        )
        try:
            item = ClientOwnLinkStateResponse.model_validate(result.data)
            if (
                result.meta != {"actor_user_id": str(expected_user_id)}
                or item.client_id != client_id
                or item.linked_user_id != expected_user_id
            ):
                raise ValueError("Own-link response context differs.")
        except (ValueError, TypeError, KeyError, AttributeError):
            raise failure() from None
        return ConstructionApiResult(
            item.model_dump(mode="json"), result.meta, result.request_id,
        )

    async def unlink_own_client(
        self, *, client_id, expected_user_id, expected_row_version,
    ):
        from api.routes.platform_bot_client_links import BotOwnerUnlinkRequest
        from api.routes.construction_client_unlink import ClientUnlinkResponse

        if not all(isinstance(value, UUID) for value in (client_id, expected_user_id)):
            raise ValueError("Own-link identifiers must be UUIDs.")
        body = BotOwnerUnlinkRequest(
            expected_user_id=expected_user_id,
            expected_row_version=expected_row_version,
        )
        result = await self._bootstrap(
            "POST", "client-links/" + str(client_id) + "/unlink",
            json=body.model_dump(mode="json"),
        )
        try:
            item = ClientUnlinkResponse.model_validate(result.data)
            if (
                result.meta != {"actor_user_id": str(expected_user_id)}
                or item.client_id != client_id or item.changed is not True
                or item.row_version != expected_row_version + 1
            ):
                raise ValueError("Own-unlink response context differs.")
        except (ValueError, TypeError, KeyError, AttributeError):
            raise failure() from None
        return ConstructionApiResult(
            item.model_dump(mode="json"), result.meta, result.request_id,
        )


    async def search_job_professions(self, *, query, language):
        from api.routes.marketplace_job_vacancies import ProfessionQuery, ProfessionResponse

        criteria = ProfessionQuery(query=query, language=language)
        result = await self._bootstrap(
            "GET", "marketplace/job-vacancies/professions", params=criteria.model_dump(mode="json"),
        )
        try:
            response = ProfessionResponse.model_validate_json(json.dumps(vars(result)))
            if response.meta or len(response.data) > 8:
                raise ValueError("Unexpected profession search result.")
        except (ValueError, TypeError):
            raise failure() from None
        return response.data

    async def resolve_vacancy_phrase(self, *, query, language):
        from api.routes.marketplace_job_vacancies import VacancyPhraseQuery, VacancyPhraseResponse

        filters = VacancyPhraseQuery(query=query, language=language)
        result = await self._bootstrap(
            "GET", "marketplace/job-vacancies/search-place", params=filters.model_dump(mode="json"),
        )
        try:
            place = VacancyPhraseResponse.model_validate(vars(result)).data
            if place is not None and not (place.role_query.strip() and 1 <= len(place.places) <= 5):
                raise ValueError("Unexpected vacancy phrase result.")
            return place
        except (ValueError, TypeError):
            raise failure() from None


    async def search_job_vacancies(
        self, *, country_id=None, city_id=None, profession_id=None, profession_text=None,
        title_query=None, role_query=None, cursor=None, limit=20, work_mode="office", candidate_country_id=None,
        schedule_query=None, work_schedule_code=None,
        min_salary=None, salary_currency=None, salary_period=None, language=None,
    ):
        from api.routes.marketplace_job_vacancies import VacancySearchQuery, VacancySearchResponse

        query = VacancySearchQuery(
            country_id=country_id, city_id=city_id, profession_id=profession_id,
            cursor=cursor, limit=limit, work_mode=work_mode,
            candidate_country_id=candidate_country_id,
            profession_text=profession_text, title_query=title_query, role_query=role_query,
            schedule_query=schedule_query, work_schedule_code=work_schedule_code,
            min_salary=min_salary, salary_currency=salary_currency, salary_period=salary_period,
            language=language,
        )
        result = await self._bootstrap(
            "GET", "marketplace/job-vacancies/search", params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            page = VacancySearchResponse.model_validate_json(json.dumps(vars(result)))
            expected_mode = "office" if query.work_mode == "on_site" else query.work_mode
            remote_country_id = query.country_id if query.work_mode == "all" else query.candidate_country_id
            if page.meta.limit != limit or len(page.data) > limit or any(
                (expected_mode != "all" and item.work_mode != expected_mode)
                or (item.work_mode != "remote" and (
                    (query.country_id is not None and item.country_id != query.country_id)
                    or (query.city_id is not None and item.city_id != query.city_id)
                ))
                or (query.profession_id is not None and item.profession_id != query.profession_id)
                or (query.work_schedule_code is not None and item.work_schedule_code != query.work_schedule_code)
                or (item.work_mode == "remote" and remote_country_id is not None and not (
                    item.remote_scope == "any_country"
                    or (item.remote_scope == "country" and item.remote_country_id == remote_country_id)
                ))
                for item in page.data
            ):
                raise ValueError("Vacancy page differs from the requested filters.")
        except (ValueError, TypeError):
            raise failure() from None
        return page

    async def publish_job_vacancy(
        self, *, title, description, profession_id=None, profession_text=None,
        country_id=None, city_id=None, work_mode="office", salary_text=None,
        work_schedule=None, experience_years=None, remote_scope=None, remote_country_id=None,
        company_name=None, work_schedule_code=None,
    ):
        from api.routes.marketplace_job_vacancies import VacancyPublicationRequest, VacancyPublicationResponse

        body = VacancyPublicationRequest(
            country_id=country_id, city_id=city_id, profession_id=profession_id,
            title=title, description=description, work_mode=work_mode, profession_text=profession_text,
            remote_scope=remote_scope, remote_country_id=remote_country_id,
            company_name=company_name, salary_text=salary_text, work_schedule=work_schedule,
            work_schedule_code=work_schedule_code,
            experience_years=experience_years,
        )
        result = await self._bootstrap("POST", "marketplace/job-vacancies/publish", json=body.model_dump(mode="json"))
        try:
            response = VacancyPublicationResponse.model_validate_json(json.dumps(vars(result)))
            if response.meta or response.data.row_version != 1:
                raise ValueError("Unexpected vacancy publication result.")
        except (ValueError, TypeError):
            raise failure() from None
        return response.data

    async def my_job_vacancies(self, *, language, cursor=None, limit=5):
        from api.routes.marketplace_job_vacancies import OwnedVacancyQuery, OwnedVacancyResponse

        query = OwnedVacancyQuery(language=language, cursor=cursor, limit=limit)
        result = await self._bootstrap(
            "GET", "marketplace/job-vacancies/mine", params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            page = OwnedVacancyResponse.model_validate_json(json.dumps(vars(result)))
            if page.meta.limit != limit or len(page.data) > limit:
                raise ValueError("Unexpected owned vacancy page.")
        except (ValueError, TypeError):
            raise failure() from None
        return page

    async def change_my_job_vacancy(self, *, vacancy_id, expected_row_version, fields=None):
        from api.routes.marketplace_job_vacancies import (
            VACANCY_EDIT_PRESERVE_FIELDS,
            VacancyEditRequest, VacancyPublicationResponse, VacancyWithdrawRequest,
        )

        if not isinstance(vacancy_id, UUID):
            raise ValueError("Invalid vacancy identifier.")
        path = f"marketplace/job-vacancies/mine/{vacancy_id}"
        if fields is None:
            method, path = "POST", path + "/withdraw"
            body = VacancyWithdrawRequest(expected_row_version=expected_row_version)
        else:
            method = "PATCH"
            body = VacancyEditRequest(expected_row_version=expected_row_version, **fields)
        omitted = VACANCY_EDIT_PRESERVE_FIELDS - body.model_fields_set
        result = await self._bootstrap(method, path, json=body.model_dump(mode="json", exclude=omitted))
        try:
            response = VacancyPublicationResponse.model_validate_json(json.dumps(vars(result)))
            valid_versions = {expected_row_version + 1}
            if fields is not None:
                valid_versions.add(expected_row_version)
            if response.meta or response.data.id != vacancy_id or response.data.row_version not in valid_versions:
                raise ValueError("Unexpected owned vacancy result.")
        except (ValueError, TypeError):
            raise failure() from None
        return response.data

    async def _job_application_request(self, method, suffix, schema, **kwargs):
        result = await self._bootstrap(method, "marketplace/job-applications" + suffix, **kwargs)
        try:
            return schema.model_validate_json(json.dumps(vars(result)))
        except (ValueError, TypeError):
            raise failure() from None

    async def submit_job_application(self, *, vacancy_id, introduction=None):
        from api.routes.marketplace_job_applications import ApplicationApplyRequest, ApplicationResponse

        body = ApplicationApplyRequest(vacancy_id=vacancy_id, introduction=introduction)
        response = await self._job_application_request(
            "POST", "", ApplicationResponse, json=body.model_dump(mode="json", exclude_none=True),
        )
        if response.data.vacancy_id != body.vacancy_id or response.data.viewer_role != "applicant":
            raise failure()
        return response.data

    async def job_applications(self, *, role, cursor=None, limit=5):
        from api.routes.marketplace_job_applications import ApplicationListQuery, ApplicationListResponse

        query = ApplicationListQuery(role=role, cursor=cursor, limit=limit)
        response = await self._job_application_request(
            "GET", "", ApplicationListResponse, params=query.model_dump(mode="json", exclude_none=True),
        )
        if len(response.data) > query.limit or any(item.viewer_role != query.role for item in response.data):
            raise failure()
        return response

    async def job_application(self, *, application_id):
        from api.routes.marketplace_job_applications import ApplicationResponse

        if not isinstance(application_id, UUID):
            raise ValueError("Invalid application identifier.")
        response = await self._job_application_request("GET", f"/{application_id}", ApplicationResponse)
        if response.data.id != application_id:
            raise failure()
        return response.data

    async def decide_job_application(self, *, application_id, expected_row_version, decision):
        from api.routes.marketplace_job_applications import ApplicationDecisionInput, ApplicationResponse

        if not isinstance(application_id, UUID):
            raise ValueError("Invalid application identifier.")
        body = ApplicationDecisionInput(expected_row_version=expected_row_version, decision=decision)
        response = await self._job_application_request(
            "POST", f"/{application_id}/decision", ApplicationResponse, json=body.model_dump(mode="json"),
        )
        if (
            response.data.id != application_id or response.data.viewer_role != "employer"
            or response.data.row_version != expected_row_version + 1 or response.data.status != decision
        ):
            raise failure()
        return response.data

    async def job_application_messages(self, *, application_id, before_id=None, limit=6):
        from api.routes.marketplace_job_applications import ApplicationMessageListResponse, ApplicationMessageQuery

        if not isinstance(application_id, UUID):
            raise ValueError("Invalid application identifier.")
        query = ApplicationMessageQuery(before_id=before_id, limit=limit)
        response = await self._job_application_request(
            "GET", f"/{application_id}/messages", ApplicationMessageListResponse,
            params=query.model_dump(mode="json", exclude_none=True),
        )
        cursor = response.meta.next_before_id
        if len(response.data) > query.limit or (
            cursor is not None and (not response.data or cursor != response.data[0].id)
        ):
            raise failure()
        return response

    async def send_job_application_message(self, *, application_id, message_id, body):
        from api.routes.marketplace_job_applications import ApplicationMessageInput, ApplicationMessageResponse

        if not isinstance(application_id, UUID):
            raise ValueError("Invalid application identifier.")
        message = ApplicationMessageInput(message_id=message_id, body=body)
        response = await self._job_application_request(
            "POST", f"/{application_id}/messages", ApplicationMessageResponse, json=message.model_dump(mode="json"),
        )
        if response.data.id != message.message_id or response.data.body != message.body:
            raise failure()
        return response.data

    async def rental_listing_detail(self, *, listing_id, language=None):
        from api.routes.marketplace_rental_listings import RentalListingDetailResponse

        if not isinstance(listing_id, UUID):
            raise ValueError("Rental listing identifier must be a UUID.")
        params = {"language": language} if language is not None else {}
        result = await self._bootstrap("GET", "marketplace/rental-listings/details/" + str(listing_id), params=params)
        try:
            parsed = RentalListingDetailResponse.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }))
            if parsed.meta or parsed.data.id != listing_id:
                raise ValueError("Unexpected rental listing.")
        except (ValueError, TypeError):
            raise failure() from None
        return parsed.data

    async def replace_my_rental_photo(self, *, listing_id, expected_row_version, mime_type, content):
        from api.routes.marketplace_rental_listings import RentalPublicationResponse
        from services.marketplace_rental_publication import RENTAL_PHOTO_TYPES
        from services.portfolio_storage import PHOTO_MAX_SIZE

        if not isinstance(listing_id, UUID) or type(expected_row_version) is not int:
            raise ValueError("Invalid rental listing or version.")
        if not 1 <= expected_row_version < 2**63 - 1:
            raise ValueError("Invalid rental listing version.")
        if mime_type not in RENTAL_PHOTO_TYPES or not isinstance(content, bytes) or not 0 < len(content) <= PHOTO_MAX_SIZE:
            raise ValueError("Invalid rental photo.")
        result = await self._bootstrap(
            "PUT", f"marketplace/rental-listings/mine/{listing_id}/photo",
            params={"expected_row_version": expected_row_version},
            content_type=mime_type, content=content,
        )
        try:
            parsed = RentalPublicationResponse.model_validate(vars(result))
            if parsed.meta or parsed.data.id != listing_id or parsed.data.row_version != expected_row_version + 1:
                raise ValueError("Unexpected rental photo response.")
        except ValueError:
            raise failure() from None
        return parsed.data

    async def rental_listing_photo_content(self, *, listing_id):
        from services.marketplace_rental_publication import RENTAL_PHOTO_TYPES
        from services.portfolio_storage import PHOTO_MAX_SIZE

        if not isinstance(listing_id, UUID):
            raise ValueError("Rental listing identifier must be a UUID.")
        path = f"/api/v1/platform/bot/marketplace/rental-listings/details/{listing_id}/photo-content"
        try:
            async with self._http.stream(
                "GET", path, headers={"Accept-Encoding": "identity"}, follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    status = response.status_code if response.status_code >= 400 else 502
                    raise failure(status, "rental_photo_unavailable")
                mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                extension = RENTAL_PHOTO_TYPES.get(mime)
                if extension is None or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise failure()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(chunk) > PHOTO_MAX_SIZE - len(body):
                        raise failure(code="api_response_too_large")
                    body.extend(chunk)
                if not body:
                    raise failure()
                return bytes(body), extension
        except httpx.TimeoutException:
            raise failure(504, "api_timeout") from None
        except httpx.HTTPError:
            raise failure(503, "api_unavailable") from None

    async def publish_rental(
        self, *, country_id, city_id, property_type, rental_term,
        description=None, public_contact=None, price_text=None,
        price_amount=None, price_currency=None, price_period=None,
        district=None, room_count=None, area_m2=None,
    ):
        from api.routes.marketplace_rental_listings import PublishRentalRequest, RentalPublicationResponse

        body = PublishRentalRequest(
            country_id=country_id, city_id=city_id, property_type=property_type,
            rental_term=rental_term, description=description, public_contact=public_contact, price_text=price_text,
            price_amount=price_amount, price_currency=price_currency, price_period=price_period,
            district=district, room_count=room_count, area_m2=area_m2,
        )
        result = await self._bootstrap(
            "POST", "marketplace/rental-listings/publish",
            json=body.model_dump(mode="json", exclude_none=True),
        )
        try:
            parsed = RentalPublicationResponse.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }))
            if parsed.meta or parsed.data.row_version != 1:
                raise ValueError("Unexpected rental publication result.")
        except (TypeError, ValueError):
            raise failure() from None
        return parsed.data

    async def search_rentals(
        self, *, country_id=None, city_id=None, property_type=None, rental_term=None,
        cursor=None, limit=5, max_monthly_eur=None, language=None,
    ):
        from api.routes.marketplace_rental_listings import RentalSearchQuery, RentalSearchResponse

        query = RentalSearchQuery(
            country_id=country_id, city_id=city_id, property_type=property_type,
            rental_term=rental_term, cursor=cursor, limit=limit, max_monthly_eur=max_monthly_eur, language=language,
        )
        result = await self._bootstrap(
            "GET", "marketplace/rental-listings/search",
            params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            page = RentalSearchResponse.model_validate_json(json.dumps({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            }))
            if page.meta.limit != query.limit or len(page.data) > query.limit or any(
                (query.country_id is not None and item.country_id != query.country_id)
                or (query.city_id is not None and item.city_id != query.city_id)
                or (query.property_type is not None and item.property_type != query.property_type)
                or (query.rental_term is not None and item.rental_term != query.rental_term)
                or (query.max_monthly_eur is not None and (
                    item.price_amount is None or item.price_currency != "EUR"
                    or item.price_period != "month" or item.price_amount > query.max_monthly_eur
                ))
                for item in page.data
            ):
                raise ValueError("Unexpected rental search page.")
        except (ValueError, TypeError):
            raise failure() from None
        return page

    async def change_my_rental_listing(self, *, listing_id, expected_row_version, fields=None):
        from api.routes.marketplace_rental_listings import (
            EditRentalRequest, RentalPublicationResponse, WithdrawRentalRequest,
        )

        path = f"marketplace/rental-listings/mine/{listing_id}"
        if fields is None:
            body = WithdrawRentalRequest(expected_row_version=expected_row_version)
            method, path = "POST", path + "/withdraw"
        else:
            body = EditRentalRequest(expected_row_version=expected_row_version, **fields)
            method = "PATCH"
        payload = body.model_dump(mode="json") if fields is None else body.edit_values(mode="json")
        result = await self._bootstrap(method, path, json=payload)
        try:
            parsed = RentalPublicationResponse.model_validate(vars(result))
            if parsed.data.id != listing_id or parsed.data.row_version != expected_row_version + 1:
                raise ValueError("Unexpected rental listing version.")
        except ValueError:
            raise failure() from None
        return parsed.data

    async def rental_bookings(self, *, role, cursor=None, limit=5, language=None):
        from api.routes.marketplace_rental_bookings import BookingListResponse, BookingQuery

        query = BookingQuery(role=role, cursor=cursor, limit=limit, language=language)
        result = await self._bootstrap(
            "GET", "marketplace/rental-bookings", params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            page = BookingListResponse.model_validate(vars(result))
            if len(page.data) > limit or any(item.viewer_role != role for item in page.data):
                raise ValueError("Unexpected booking page.")
        except ValueError:
            raise failure() from None
        return page

    async def request_rental_booking(self, *, booking_id, listing_id, check_in, check_out):
        from api.routes.marketplace_rental_bookings import BookingRequestInput, BookingResponse

        request = BookingRequestInput(
            booking_id=booking_id, listing_id=listing_id, check_in=check_in, check_out=check_out,
        )
        result = await self._bootstrap("POST", "marketplace/rental-bookings", json=request.model_dump(mode="json"))
        try:
            booking = BookingResponse.model_validate(vars(result)).data
            if (
                booking.viewer_role != "guest" or booking.listing_id != listing_id
                or booking.check_in != request.check_in or booking.check_out != request.check_out
            ):
                raise ValueError("Unexpected booking request.")
        except ValueError:
            raise failure() from None
        return booking

    async def decide_rental_booking(self, *, booking_id, expected_row_version, decision):
        from api.routes.marketplace_rental_bookings import BookingDecisionInput, BookingResponse

        request = BookingDecisionInput(expected_row_version=expected_row_version, decision=decision)
        result = await self._bootstrap(
            "POST", f"marketplace/rental-bookings/{booking_id}/decision", json=request.model_dump(mode="json"),
        )
        try:
            booking = BookingResponse.model_validate(vars(result)).data
            if (
                booking.id != booking_id or booking.viewer_role != "owner" or booking.status != decision
                or booking.row_version != expected_row_version + 1
            ):
                raise ValueError("Unexpected booking decision.")
        except ValueError:
            raise failure() from None
        return booking

    async def rental_booking(self, *, booking_id):
        from api.routes.marketplace_rental_bookings import BookingResponse

        result = await self._bootstrap("GET", f"marketplace/rental-bookings/{booking_id}")
        try:
            item = BookingResponse.model_validate(vars(result)).data
            if item.id != booking_id:
                raise ValueError("Unexpected booking identifier.")
        except ValueError:
            raise failure() from None
        return item

    async def rental_booking_messages(self, *, booking_id, before_id=None, limit=6):
        from api.routes.marketplace_rental_bookings import MessageListResponse, MessageQuery

        query = MessageQuery(before_id=before_id, limit=limit)
        result = await self._bootstrap(
            "GET", f"marketplace/rental-bookings/{booking_id}/messages",
            params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            page = MessageListResponse.model_validate(vars(result))
            if len(page.data) > limit:
                raise ValueError("Unexpected booking chat page.")
        except ValueError:
            raise failure() from None
        return page

    async def send_rental_booking_message(self, *, booking_id, message_id, body):
        from api.routes.marketplace_rental_bookings import BookingMessageInput, MessageResponse

        message = BookingMessageInput(message_id=message_id, body=body)
        result = await self._bootstrap(
            "POST", f"marketplace/rental-bookings/{booking_id}/messages", json=message.model_dump(mode="json"),
        )
        try:
            item = MessageResponse.model_validate(vars(result)).data
            if item.id != message_id:
                raise ValueError("Unexpected booking message identifier.")
        except ValueError:
            raise failure() from None
        return item

    async def my_rental_listings(self, *, language, cursor=None, limit=5):
        from api.routes.marketplace_rental_listings import OwnedRentalListingQuery, OwnedRentalListingResponse

        query = OwnedRentalListingQuery(language=language, cursor=cursor, limit=limit)
        result = await self._bootstrap(
            "GET", "marketplace/rental-listings/mine",
            params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            page = OwnedRentalListingResponse.model_validate({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            })
            if page.meta.limit != limit or len(page.data) > limit:
                raise ValueError("Unexpected owned rental listing page.")
        except ValueError:
            raise failure() from None
        return page

    async def rental_locations(self, *, country_id=None, q=None, cursor=None, limit=8, language=None):
        from api.routes.marketplace_rental_listings import BotRentalLocationQuery, RentalLocationResponse

        query = BotRentalLocationQuery(
            country_id=country_id, q=q, cursor=cursor, limit=limit, language=language,
        )
        result = await self._bootstrap(
            "GET", "marketplace/rental-listings/locations",
            params=query.model_dump(mode="json", exclude_none=True),
        )
        try:
            parsed = RentalLocationResponse.model_validate({
                "data": result.data, "meta": result.meta, "request_id": result.request_id,
            })
            if parsed.meta.limit != limit or len(parsed.data) > limit:
                raise ValueError("Unexpected rental location page.")
        except ValueError:
            raise failure() from None
        return parsed

    async def rental_city_alternatives(self, *, country_id, query, language):
        from api.routes.marketplace_rental_listings import RentalCityAlternativesResponse, RentalCityDiscoveryQuery

        filters = RentalCityDiscoveryQuery(country_id=country_id, query=query, language=language)
        result = await self._bootstrap(
            "GET", "marketplace/rental-listings/city-alternatives", params=filters.model_dump(mode="json"),
        )
        try:
            items = RentalCityAlternativesResponse.model_validate(vars(result)).data
            if len(items) > 5 or any(item.country.id == country_id for item in items):
                raise ValueError("Unexpected city alternatives.")
            return items
        except (ValueError, TypeError):
            raise failure() from None


    async def discover_rental_cities(self, *, country_id, query, language):
        from api.routes.marketplace_rental_listings import (
            RentalCityDiscoveryQuery, RentalCityDiscoveryResponse,
        )

        filters = RentalCityDiscoveryQuery(country_id=country_id, query=query, language=language)
        result = await self._bootstrap(
            "GET", "marketplace/rental-listings/city-candidates", params=filters.model_dump(mode="json"),
        )
        try:
            return RentalCityDiscoveryResponse.model_validate(vars(result)).data
        except ValueError:
            raise failure() from None

    async def confirm_rental_city(self, *, country_id, query, language, key):
        from api.routes.marketplace_rental_listings import RentalCitySelection, RentalCitySelectionResponse

        form = RentalCitySelection(country_id=country_id, query=query, language=language, key=key)
        result = await self._bootstrap(
            "POST", "marketplace/rental-listings/city-selection", json=form.model_dump(mode="json"),
        )
        try:
            return RentalCitySelectionResponse.model_validate(vars(result)).data
        except ValueError:
            raise failure() from None

    async def organizations(self, *, after=None, limit=10):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("Organization limit must be between 1 and 20.")
        if after is not None and not isinstance(after, UUID):
            raise ValueError("Organization cursor must be a UUID.")

        params = {"limit": limit}
        if after is not None:
            params["cursor"] = str(after)
        result = await self._bootstrap(
            "GET", "organizations", params=params
        )

        try:
            if not isinstance(result.data, list) or len(result.data) > limit:
                raise ValueError()
            previous = after
            for row in result.data:
                if (
                    not isinstance(row, dict)
                    or set(row) != {"id", "name"}
                    or not isinstance(row["id"], str)
                    or not isinstance(row["name"], str)
                    or not row["name"]
                ):
                    raise ValueError()
                current = UUID(row["id"])
                if previous is not None and current <= previous:
                    raise ValueError()
                previous = current

            pagination = result.meta["pagination"]
            if (
                not isinstance(pagination, dict)
                or set(pagination) != {"next_cursor"}
            ):
                raise ValueError()
            cursor = pagination["next_cursor"]
            if cursor is not None:
                if (
                    not isinstance(cursor, str)
                    or len(result.data) != limit
                    or cursor != result.data[-1]["id"]
                ):
                    raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise failure() from None

        return result

    async def organization_creation_context(self):
        from api.routes.platform_organization_create import OrganizationCreationContext

        result = await self._bootstrap("GET", "organization-creation-context")
        try:
            context = OrganizationCreationContext.model_validate(result.data)
            if len(set(context.languages)) != len(context.languages):
                raise ValueError("Duplicate language.")
            if any(
                re.fullmatch(r"[A-Za-z0-9-]{2,10}", code) is None
                for code in context.languages
            ):
                raise ValueError("Invalid language.")
        except (ValueError, TypeError, KeyError):
            raise failure() from None
        return ConstructionApiResult(
            context.model_dump(mode="json"), result.meta, result.request_id,
        )

    async def create_organization(
        self, *, payload, expected_user_id, idempotency_key,
    ):
        from api.routes.platform_organization_create import (
            OrganizationCreateRequest, OrganizationCreateResponse,
        )
        if (
            not isinstance(expected_user_id, UUID)
            or not isinstance(payload, dict)
            or set(payload) != {"name", "language", "currency"}
        ):
            raise ValueError("Organization creation context is invalid.")
        body = OrganizationCreateRequest.model_validate(payload)
        result = await self._bootstrap(
            "POST", "organizations",
            idempotency_key=idempotency_key,
            json={
                **body.model_dump(mode="json"),
                "expected_creator_user_id": str(expected_user_id),
            },
        )
        try:
            item = OrganizationCreateResponse.model_validate(result.data)
            if (
                item.creator_user_id != expected_user_id
                or item.name != body.name.strip()
                or item.default_language != body.language
                or item.default_currency != body.currency
                or item.slug != "org-" + item.id.hex
            ):
                raise ValueError("Organization receipt context differs.")
        except (ValueError, TypeError, KeyError):
            raise failure() from None
        return ConstructionApiResult(
            item.model_dump(mode="json"), result.meta, result.request_id,
        )

    async def authenticate(self, *, tenant_id):
        if not isinstance(tenant_id, UUID):
            raise ValueError("Selected organization must be a UUID.")

        result = await self._bootstrap(
            "POST", "session", json={"tenant_id": str(tenant_id)}
        )
        data = result.data
        try:
            if (
                not isinstance(data, dict)
                or set(data) != {
                    "user_id", "tenant_id", "access_token",
                    "refresh_token", "token_type", "expires_in",
                }
                or data["tenant_id"] != str(tenant_id)
                or data["token_type"] != "bearer"
                or type(data["expires_in"]) is not int
                or data["expires_in"] <= 0
            ):
                raise ValueError()

            for name in ("access_token", "refresh_token"):
                token = data[name]
                if (
                    not isinstance(token, str)
                    or not 1 <= len(token) <= 16384
                    or any(char.isspace() for char in token)
                ):
                    raise ValueError()

            session = PlatformApiClientSession(
                user_id=UUID(data["user_id"]),
                tenant_id=tenant_id,
                access_token=SecretStr(data["access_token"]),
            )
            return PlatformBotApiTokens(
                session=session,
                refresh_token=SecretStr(data["refresh_token"]),
                expires_in=data["expires_in"],
            )
        except (KeyError, TypeError, ValueError):
            raise failure() from None

    async def refresh(self, *, tokens):
        if not isinstance(tokens, PlatformBotApiTokens):
            raise ValueError("Existing Platform credentials are required.")
        result = await self._request(
            "POST", "/api/v1/auth/refresh",
            json={"refresh_token": tokens.refresh_token.get_secret_value()},
        )
        data = result.data
        try:
            if (
                not isinstance(data, dict)
                or set(data) != {
                    "access_token", "refresh_token", "token_type", "expires_in"
                }
                or data["token_type"] != "bearer"
                or type(data["expires_in"]) is not int
                or data["expires_in"] <= 0
            ):
                raise ValueError()
            for name in ("access_token", "refresh_token"):
                value = data[name]
                if (
                    not isinstance(value, str)
                    or not 1 <= len(value) <= 16384
                    or any(char.isspace() for char in value)
                ):
                    raise ValueError()
            return PlatformBotApiTokens(
                session=PlatformApiClientSession(
                    user_id=tokens.session.user_id,
                    tenant_id=tokens.session.tenant_id,
                    access_token=SecretStr(data["access_token"]),
                ),
                refresh_token=SecretStr(data["refresh_token"]),
                expires_in=data["expires_in"],
            )
        except (KeyError, TypeError, ValueError):
            raise failure() from None

# MARKETPLACE_OPTIONAL_SEARCH_FILTERS_V1

# MARKETPLACE_VACANCY_SEARCH_MODES_V1

# MARKETPLACE_VACANCY_ROLE_QUERY_V1

# MARKETPLACE_CITY_COUNTRY_ALTERNATIVES_V1

# MARKETPLACE_JOB_CITY_PHRASE_V1

# MARKETPLACE_RENTAL_BUDGET_BACKEND_V1

# MARKETPLACE_JOB_ARRANGEMENT_BACKEND_V1

# MARKETPLACE_JOB_COMPANY_V1

# MARKETPLACE_RENTAL_LISTING_CHARACTERISTICS_V1

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_DISPLAY_V1

# MARKETPLACE_RENTAL_TELEGRAM_PHOTO_UPLOAD_V1

# MARKETPLACE_JOB_SCHEDULE_SEARCH_V1

# MARKETPLACE_JOB_SALARY_FILTER_API_V1

# MARKETPLACE_RENTAL_CARD_LANGUAGE_V1

# MARKETPLACE_JOB_SCHEDULE_CHOICE_API_V1
