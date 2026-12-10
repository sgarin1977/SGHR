from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import (
    HTTPException as StarletteHTTPException,
)

from api.errors import ApiHttpError
from services.platform_module_usage import (
    UsageAuthorizationDenied,
    UsageModuleDisabled,
    UsageNonFreeQuotaExhausted,
    UsageNonFreeUnavailable,
    UsagePoolUnavailable,
    UsageQuotaExhausted,
    UsageSubscriptionExpired,
)
from api.routes.platform_organization_membership import router as platform_organization_membership_router
from api.routes.platform_subscription_plans import (
    router as platform_subscription_plans_router,
    install_subscription_plan_openapi_precision,
)
from api.routes.platform_module_entitlements import (
    router as platform_module_entitlements_router,
    install_module_entitlement_openapi_precision,
)
# CON_B007_MANUAL_ACCESS_HTTP_V1
from api.routes.platform_manual_module_access import router as platform_manual_module_access_router
# CON_B014_PAID_ACTIVATION_HTTP_V1
from api.routes.platform_paid_module_activation import router as platform_paid_module_activation_router
# CON_B017_LIFECYCLE_HTTP_V1
from api.routes.platform_entitlement_lifecycle import router as platform_entitlement_lifecycle_router
# CON_B018_ENTITLEMENT_HISTORY_HTTP_V1
from api.routes.platform_entitlement_history import router as platform_entitlement_history_router
from api.middleware import (
    PartnerApiRequestLoggingMiddleware,
)
from api.responses import error_envelope
from services.resend_email_provider import (
    close_resend_http_client,
)
from services.partner_api_logging import (
    PartnerApiRequestLogger,
)
from api.routes import (
    construction_router,
    company_profiles_router,
    auth_router,
    health_router,
    white_label_router,
    search_specialists_router,
    contact_requests_router,
    dialogs_router,
    orders_router,
    favorites_router,
    reviews_router,
    me_router,
    specialist_cabinets_router,
    specialist_services_router,
    specialist_portfolio_router,
    specialist_reviews_router,
    specialist_skills_router,
    specialist_availability_router,
    specialist_orders_router,
    specialist_clients_router,
    specialist_promotions_router,
    specialist_subscriptions_router,
    specialist_calendar_router,
    specialist_statistics_router,
    hr_vacancies_router,
    hr_applications_router,
    webhooks_router,
)


from api.routes.admin_users import router as admin_users_router

from api.routes.admin_specialists import router as admin_specialists_router

from api.routes.admin_reviews import router as admin_reviews_router

from api.routes.admin_complaints import router as admin_complaints_router

from api.routes.admin_audit import router as admin_audit_router

from api.routes.partner_api import router as partner_api_router

from api.routes.files import router as files_router
from api.routes.construction_settings import router as construction_settings_router
from api.routes.construction_language_settings import router as construction_language_settings_router
from api.routes.construction_currency_settings import router as construction_currency_settings_router
from api.routes.construction_region_settings import router as construction_region_settings_router
from api.routes.construction_unit_catalog import router as construction_unit_catalog_router
from api.routes.construction_tax_profiles import router as construction_tax_profiles_router
from api.routes.construction_tax_profile_list import router as construction_tax_profile_list_router
from api.routes.construction_tax_profile_writes import router as construction_tax_profile_writes_router
from api.routes.construction_tax_rules import router as construction_tax_rules_router
from api.routes.construction_tax_rule_writes import router as construction_tax_rule_writes_router
from api.routes.construction_tax_rule_list import router as construction_tax_rule_list_router
from api.routes.construction_pricing_profiles import router as construction_pricing_profiles_router
from api.routes.construction_pricing_profile_writes import router as construction_pricing_profile_writes_router
from api.routes.construction_calculation_settings import router as construction_calculation_settings_router
from api.routes.construction_onboarding import router as construction_onboarding_router
from api.routes.construction_starter_templates import router as construction_starter_templates_router
from api.routes.construction_master_work_types import router as construction_master_work_types_router
from api.routes.construction_organization_work_types import router as construction_organization_work_types_router
from api.routes.construction_organization_work_items import router as construction_organization_work_items_router
from api.routes.construction_price_books import router as construction_price_books_router
from api.routes.construction_work_price_imports import router as construction_work_price_imports_router
from api.routes.construction_work_prices import router as construction_work_prices_router
from api.routes.construction_template_copy import router as construction_template_copy_router
from api.routes.construction_organization_templates import router as construction_organization_templates_router
from api.routes.construction_template_translation_state import (
    router as construction_template_translation_state_router,
    install_translation_state_openapi_precision,
)
from api.routes.construction_template_versions import router as construction_template_versions_router
from api.routes.construction_project_pricing_adjustments import router as construction_project_pricing_adjustments_router
from api.routes.construction_project_pricing_adjustment_writes import router as construction_project_pricing_adjustment_writes_router

from api.routes.construction_invitations import router as construction_invitations_router

from api.routes.construction_invitation_recipient import router as construction_invitation_recipient_router

from api.routes.construction_invitation_management import router as construction_invitation_management_router

from api.routes.construction_invitation_list import router as construction_invitation_list_router

from api.routes.construction_access_read import router as construction_access_read_router

from api.routes.construction_role_options import router as construction_role_options_router

from api.routes.construction_access_mutations import router as construction_access_mutations_router

from api.routes.construction_access_issuance import router as construction_access_issuance_router

from api.routes.construction_team_block import router as construction_team_block_router

from api.routes.construction_project_read import router as construction_project_read_router
from api.routes.construction_work_type_search import router as construction_work_type_search_router
from api.routes.construction_work_type_commercial_mappings import router as construction_work_type_commercial_mappings_router
from api.routes.construction_project_patch import router as construction_project_patch_router
from api.routes.construction_project_catalog import router as construction_project_catalog_router
from api.routes.construction_project_areas import router as construction_project_areas_router
from api.routes.construction_project_area_create import router as construction_project_area_create_router
from api.routes.construction_address_suggestions import router as construction_address_suggestions_router
from api.routes.construction_project_create import router as construction_project_create_router
from api.routes.construction_lead_create import router as construction_lead_create_router
from api.routes.construction_lead_conversion import router as construction_lead_conversion_router
from api.routes.construction_lead_status import router as construction_lead_status_router
from api.routes.construction_lead_read import router as construction_lead_read_router
from api.routes.construction_activities import router as construction_activities_router
from api.routes.construction_project_activities import router as construction_project_activities_router
from api.routes.construction_area_archive import router as construction_area_archive_router
from api.routes.construction_area_patch import router as construction_area_patch_router
from api.routes.construction_client_read import router as construction_client_read_router
from api.routes.construction_client_catalog import router as construction_client_catalog_router
from api.routes.construction_client_create import router as construction_client_create_router
from api.routes.construction_client_patch import router as construction_client_patch_router
from api.routes.construction_client_archive import router as construction_client_archive_router
from api.routes.construction_client_confirmation import router as construction_client_confirmation_router
from api.routes.construction_client_self_link import router as construction_client_self_link_router
from api.routes.construction_client_link_requests import router as construction_client_link_requests_router
from api.routes.construction_client_unlink import router as construction_client_unlink_router

from api.routes.platform_telegram_binding import router as platform_telegram_binding_router
from api.routes.marketplace_job_vacancies import bot_router as marketplace_job_bot_router
from api.routes.marketplace_job_vacancies import router as marketplace_job_router
from api.routes.platform_bot_entry import router as platform_bot_entry_router
from api.routes.marketplace_job_applications import router as marketplace_job_application_router
from api.routes.marketplace_rental_bookings import router as marketplace_rental_booking_router
from api.routes.marketplace_rental_listings import bot_router as marketplace_rental_bot_router
from api.routes.platform_identity import router as platform_identity_router
from api.routes.marketplace_rental_listings import router as marketplace_rentals_router
from api.routes.platform_organization_session import router as platform_organization_session_router
from api.routes.platform_bot_client_links import router as platform_bot_client_links_router
from api.routes.platform_organization_create import router as platform_organization_create_router
from api.routes.platform_organization_create import bot_router as platform_bot_organization_create_router
from api.routes.construction_navigation import router as construction_navigation_router
from api.routes.construction_company_page import router as construction_company_page_router, api_router as construction_company_ui_router
from api.routes.construction_invitation_page import router as construction_invitation_page_router
from api.routes.construction_client_link_page import router as construction_client_link_page_router
from api.routes.platform_telegram_account_state import router as platform_telegram_account_state_router
from api.routes.construction_client_own_link_state import router as construction_client_own_link_state_router

API_PREFIX = "/api/v1"
REQUEST_ID_HEADER = "X-Request-ID"


def request_id_for(
    request: Request,
) -> str:
    return getattr(
        request.state,
        "request_id",
        str(uuid4()),
    )


def api_error_response(
    *,
    request: Request,
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    request_id = request_id_for(request)
    response_headers = dict(headers or {})
    response_headers[REQUEST_ID_HEADER] = (
        request_id
    )

    return JSONResponse(
        status_code=status_code,
        content=error_envelope(
            code=code,
            message=message,
            request_id=request_id,
        ),
        headers=response_headers,
    )


@asynccontextmanager
async def api_lifespan(
    _application: FastAPI,
):
    try:
        yield
    finally:
        await close_resend_http_client()


def create_app() -> FastAPI:
    application = FastAPI(
        title="SGHR API Platform",
        version="1.0.0",
        lifespan=api_lifespan,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=f"{API_PREFIX}/redoc",
    )

    application.add_middleware(
        PartnerApiRequestLoggingMiddleware,
        logger=PartnerApiRequestLogger(),
    )

    @application.middleware("http")
    async def add_request_id(
        request: Request,
        call_next,
    ):
        request_id = (
            request.headers.get(REQUEST_ID_HEADER)
            or str(uuid4())
        )
        request.state.request_id = request_id

        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = (
            request_id
        )
        return response

    # CON_B006_FREE_QUOTA_EXHAUSTION_V1
    @application.exception_handler(UsageAuthorizationDenied)
    async def handle_usage_denial(
        request: Request,
        exception: UsageAuthorizationDenied,
    ):
        status_code = 403
        if isinstance(exception, UsageQuotaExhausted):
            code = "FREE_QUOTA_EXHAUSTED"
            message = "The initial free estimate quota is exhausted."
        elif isinstance(exception, UsageNonFreeQuotaExhausted):
            code = "SUBSCRIPTION_QUOTA_EXHAUSTED"
            message = "The subscription estimate quota is exhausted."
        elif isinstance(exception, UsageSubscriptionExpired):
            code = "SUBSCRIPTION_EXPIRED"
            message = "The subscription has expired."
        elif isinstance(exception, UsageNonFreeUnavailable):
            code = "SUBSCRIPTION_REQUIRED"
            message = "An active subscription is required."
        elif isinstance(exception, UsageModuleDisabled):
            code = "MODULE_DISABLED"
            message = "Construction module is unavailable."
        elif isinstance(exception, UsagePoolUnavailable):
            status_code = 500
            code = "internal_error"
            message = "Internal server error."
        else:
            code = "forbidden"
            message = "Construction access is not permitted."

        return api_error_response(
            request=request,
            status_code=status_code,
            code=code,
            message=message,
            headers={
                "Cache-Control": "private, no-store",
                "Pragma": "no-cache",
            },
        )

    @application.exception_handler(
        ApiHttpError
    )
    async def handle_api_http_error(
        request: Request,
        exception: ApiHttpError,
    ):
        return api_error_response(
            request=request,
            status_code=exception.status_code,
            code=exception.code,
            message=exception.message,
            headers=exception.headers,
        )

    @application.exception_handler(
        StarletteHTTPException
    )
    async def handle_http_exception(
        request: Request,
        exception: StarletteHTTPException,
    ):
        if exception.status_code == 404:
            code = "not_found"
            message = "Resource not found."
        else:
            code = "http_error"
            message = (
                exception.detail
                if isinstance(
                    exception.detail,
                    str,
                )
                else "HTTP request failed."
            )

        return api_error_response(
            request=request,
            status_code=exception.status_code,
            code=code,
            message=message,
        )

    @application.exception_handler(
        RequestValidationError
    )
    async def handle_validation_exception(
        request: Request,
        _exception: RequestValidationError,
    ):
        return api_error_response(
            request=request,
            status_code=422,
            code="validation_error",
            message="Request validation failed.",
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_exception(
        request: Request,
        _exception: Exception,
    ):
        return api_error_response(
            request=request,
            status_code=500,
            code="internal_error",
            message="Internal server error.",
        )

    application.include_router(
        construction_router,
        prefix=API_PREFIX,
        tags=["Construction"],
    )
    application.include_router(construction_project_read_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_work_type_search_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_work_type_commercial_mappings_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_project_patch_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_project_catalog_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_project_areas_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_project_area_create_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_address_suggestions_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_project_create_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_lead_create_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_lead_conversion_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_lead_status_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_lead_read_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_activities_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_project_activities_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_area_archive_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_area_patch_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_client_read_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_client_catalog_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_client_create_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_client_patch_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_client_archive_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(construction_client_confirmation_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_client_self_link_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_client_link_requests_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_client_unlink_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_access_read_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_access_mutations_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_access_issuance_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_team_block_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_role_options_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(
        construction_settings_router,
        prefix=API_PREFIX,
        tags=["Construction"],
    )
    application.include_router(construction_language_settings_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_currency_settings_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_region_settings_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_unit_catalog_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_tax_profiles_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_tax_profile_list_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_tax_profile_writes_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_tax_rules_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_tax_rule_writes_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_tax_rule_list_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_pricing_profiles_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_pricing_profile_writes_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_calculation_settings_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_onboarding_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_starter_templates_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_master_work_types_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_organization_work_types_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_organization_work_items_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_price_books_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_work_prices_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_work_price_imports_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_template_copy_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_organization_templates_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_template_translation_state_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_template_versions_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_project_pricing_adjustments_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_project_pricing_adjustment_writes_router, prefix=API_PREFIX, tags=["Construction settings"])
    application.include_router(construction_invitations_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_invitation_management_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_invitation_list_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_invitation_recipient_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(
        health_router,
        prefix=API_PREFIX,
        tags=["System"],
    )
    application.include_router(
        white_label_router,
        prefix=API_PREFIX,
        tags=["White Label"],
    )
    application.include_router(
        search_specialists_router,
        prefix=API_PREFIX,
        tags=["Search"],
    )
    application.include_router(
        contact_requests_router,
        prefix=API_PREFIX,
        tags=["Contact Requests"],
    )
    application.include_router(
        dialogs_router,
        prefix=API_PREFIX,
        tags=["Dialogs"],
    )
    application.include_router(
        auth_router,
        prefix=API_PREFIX,
        tags=["Authentication"],
    )
    application.include_router(
        me_router,
        prefix=API_PREFIX,
        tags=["Identity"],
    )
    application.include_router(
        specialist_cabinets_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_services_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_portfolio_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_reviews_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_skills_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_availability_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_orders_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_clients_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_promotions_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_subscriptions_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_calendar_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        specialist_statistics_router,
        prefix=API_PREFIX,
        tags=["Specialist"],
    )
    application.include_router(
        hr_vacancies_router,
        prefix=API_PREFIX,
        tags=["HR"],
    )
    application.include_router(
        hr_applications_router,
        prefix=API_PREFIX,
        tags=["HR"],
    )

    application.include_router(
        orders_router,
        prefix=API_PREFIX,
        tags=["Orders"],
    )

    application.include_router(
        favorites_router,
        prefix=API_PREFIX,
        tags=["Favorites"],
    )

    application.include_router(
        reviews_router,
        prefix=API_PREFIX,
        tags=["Reviews"],
    )

    application.include_router(
        admin_users_router,
        prefix=API_PREFIX,
        tags=["Admin Users"],
    )

    application.include_router(
        admin_specialists_router,
        prefix=API_PREFIX,
        tags=["Admin Specialists"],
    )

    application.include_router(
        admin_reviews_router,
        prefix=API_PREFIX,
        tags=["Admin Reviews"],
    )

    application.include_router(
        admin_complaints_router,
        prefix=API_PREFIX,
        tags=["Admin Complaints"],
    )

    application.include_router(
        admin_audit_router,
        prefix=API_PREFIX,
        tags=["Admin Audit"],
    )

    application.include_router(
        partner_api_router,
        prefix=API_PREFIX,
        tags=["Partner API"],
    )

    application.include_router(
        webhooks_router,
        prefix=API_PREFIX,
        tags=["Webhooks"],
    )

    application.include_router(
        files_router,
        prefix=API_PREFIX,
        tags=["Files"],
    )

    application.include_router(
        company_profiles_router,
        prefix=API_PREFIX,
        tags=["Organization"],
    )

    application.include_router(platform_telegram_binding_router, prefix=API_PREFIX, tags=['Platform Telegram'])
    application.include_router(construction_company_page_router)
    application.include_router(construction_company_ui_router, prefix=API_PREFIX, tags=["Construction"])
    application.include_router(construction_invitation_page_router)
    application.include_router(construction_client_link_page_router)
    application.include_router(platform_telegram_account_state_router, prefix=API_PREFIX, tags=['Platform Telegram'])
    application.include_router(construction_client_own_link_state_router, prefix=API_PREFIX, tags=['Construction'])
    application.include_router(platform_organization_membership_router, prefix=API_PREFIX, tags=["Platform organizations"])
    application.include_router(platform_subscription_plans_router, prefix=API_PREFIX, tags=["Platform subscriptions"])
    install_subscription_plan_openapi_precision(application)
    application.include_router(platform_entitlement_history_router, prefix=API_PREFIX, tags=["Platform subscriptions"])
    # Register the static organizations route before the entitlement-id route.
    application.include_router(platform_manual_module_access_router, prefix=API_PREFIX, tags=["Platform subscriptions"])
    application.include_router(platform_module_entitlements_router, prefix=API_PREFIX, tags=["Platform subscriptions"])
    application.include_router(platform_paid_module_activation_router, prefix=API_PREFIX, tags=["Platform subscriptions"])
    application.include_router(platform_entitlement_lifecycle_router, prefix=API_PREFIX, tags=["Platform subscriptions"])
    install_module_entitlement_openapi_precision(application)
    application.include_router(platform_identity_router, prefix=API_PREFIX, tags=['Platform identity'])
    application.include_router(marketplace_rentals_router, prefix=API_PREFIX, tags=["Marketplace rentals"])
    application.include_router(platform_organization_session_router, prefix=API_PREFIX, tags=['Platform organizations'])
    application.include_router(platform_bot_entry_router, prefix=API_PREFIX)
    application.include_router(marketplace_job_router, prefix=API_PREFIX, tags=["Marketplace jobs"])
    application.include_router(marketplace_job_bot_router, prefix=API_PREFIX)
    application.include_router(marketplace_rental_bot_router, prefix=API_PREFIX)
    application.include_router(marketplace_job_application_router, prefix=API_PREFIX)
    application.include_router(marketplace_rental_booking_router, prefix=API_PREFIX)
    application.include_router(platform_bot_client_links_router, prefix=API_PREFIX)
    application.include_router(platform_organization_create_router, prefix=API_PREFIX, tags=["Platform organizations"])
    application.include_router(platform_bot_organization_create_router, prefix=API_PREFIX)
    application.include_router(construction_navigation_router, prefix=API_PREFIX)
    from api.construction_settings_contract import install_settings_openapi_precision
    install_settings_openapi_precision(application)
    from api.routes.construction_organization_templates import install_organization_template_openapi_precision
    install_organization_template_openapi_precision(application)
    install_translation_state_openapi_precision(application)
    from api.construction_project_localization import install_project_localization_openapi_precision
    install_project_localization_openapi_precision(application)
    from api.construction_area_localization import install_area_localization_openapi_precision
    install_area_localization_openapi_precision(application)
    from api.routes.construction_template_versions import install_template_version_openapi_precision
    install_template_version_openapi_precision(application)
    return application


app = create_app()

# client_link_confirmation_page_v1

# invitation_identity_only_v1

# con_010_openapi_bigint_precision_v1

# con_011_language_context_read_v1

# con_012_currency_settings_v1
