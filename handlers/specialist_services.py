from uuid import UUID, uuid4

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from database.models import (
    SpecialistService as SpecialistServiceModel,
)
from database.session import get_session
from handlers.billing_common import (
    replace_billing_input_screen,
)
from handlers.start import clear_cabinet_navigation, normalize_language
from services.specialist import (
    SpecialistRegistrationError,
)
from services.specialist_service_delivery import SERVICE_COVERAGE_RADII_KM, SERVICE_FORMATS, ServiceDelivery
from services.specialist_services import (
    SpecialistServicesAccessError,
    SpecialistServicesService,
)
from ui.texts import service_formats_text, t
from utils.telegram_cleanup import (
    edit_or_replace_menu_message,
)


specialist_services_router = Router()
SPECIALIST_SERVICES_PAGE_SIZE = 5


class SpecialistServicesFSM(StatesGroup):
    entering_service_title = State()
    entering_service_description = State()
    choosing_service_formats = State()
    entering_service_area = State()
    choosing_service_coverage = State()
    entering_service_price = State()
    confirming_service = State()


async def require_specialist_services_actor(
    *,
    platform_user_id: int | str,
    fallback_language: str | None,
):
    async with get_session() as session:
        return await (
            SpecialistServicesService(
                session
            ).require_actor(
                platform_user_id=(
                    platform_user_id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
        )


def specialist_service_status_text(status: str | None, language: str) -> str:
    normalized = status or "active"
    key = "specialist_service_published_status" if normalized == "active" else f"specialist_service_status_{normalized}"
    translated = t(key, language)
    if translated == key:
        return normalized
    return translated


def specialist_service_price_text(service: SpecialistServiceModel, language: str) -> str:
    if service.price_from is None and service.price_to is None:
        return t("specialist_service_price_agreed", language)

    currency = service.currency or "EUR"

    if service.price_from is not None and service.price_to is not None:
        return f"{float(service.price_from):.2f}-{float(service.price_to):.2f} {currency}"

    if service.price_from is not None:
        return f"{float(service.price_from):.2f} {currency}"

    return f"{float(service.price_to):.2f} {currency}"


def format_specialist_services_list(
    services: list[SpecialistServiceModel],
    *,
    page: int,
    total: int,
    language: str,
) -> str:
    title = t("specialist_services_title", language)
    if not services:
        return f"{title}\n\n{t('specialist_services_first_empty', language)}"

    lines = [title]
    previous_status = None
    for index, service in enumerate(services, start=1):
        status = service.status or "active"
        if status != previous_status:
            lines.extend(["", specialist_service_status_text(status, language)])
            previous_status = status
        lines.append(f"{index}. {service.title} · {specialist_service_price_text(service, language)}")

    pages = max(1, (total + SPECIALIST_SERVICES_PAGE_SIZE - 1) // SPECIALIST_SERVICES_PAGE_SIZE)
    if pages > 1:
        lines.extend(["", f"{page + 1}/{pages}"])
    return "\n".join(lines)



def specialist_services_keyboard(
    *,
    services: list[SpecialistServiceModel],
    page: int,
    total: int,
    language: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t("specialist_service_add_btn", language),
                callback_data="SPEC_SERVICE_ADD",
            )
        ]
    ]

    for index, service in enumerate(services):
        resume = service.status == "paused"
        action = "active" if resume else "paused"
        key = "specialist_service_resume_btn" if resume else "specialist_service_pause_btn"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{index + 1}. {t('specialist_service_edit_btn', language)}",
                    callback_data=f"SPEC_SERVICE_EDIT:{service.id.hex}",
                ),
                InlineKeyboardButton(
                    text=f"{index + 1}. {t('specialist_service_draft_preview_btn', language)}",
                    callback_data=f"SPEC_SERVICE_DRAFT:{service.id.hex}",
                ) if service.status == "draft" else InlineKeyboardButton(
                    text=f"{index + 1}. {t(key, language)}",
                    callback_data=f"SPEC_SERVICE_PAUSE:{service.id.hex}:{action}",
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{index + 1}. {t('specialist_service_delete_btn', language)}",
                    callback_data=f"SPEC_SERVICE_DELETE:{service.id.hex}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="<",
                callback_data=f"SPEC_SERVICES_PAGE:{page - 1}",
            )
        )

    if (page + 1) * SPECIALIST_SERVICES_PAGE_SIZE < total:
        nav_row.append(
            InlineKeyboardButton(
                text=">",
                callback_data=f"SPEC_SERVICES_PAGE:{page + 1}",
            )
        )

    if nav_row:
        rows.append(nav_row)

    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text=t("billing_back", language),
                    callback_data="M_CABINET",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="BILL_MENU",
                )
            ],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_form_back_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("billing_back", language),
                    callback_data="SPEC_SERVICES",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("search_menu", language),
                    callback_data="BILL_MENU",
                )
            ],
        ]
    )


def service_price_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("specialist_service_skip_price_btn", language),
                    callback_data="SPEC_SERVICE_PRICE_SKIP",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("billing_back", language),
                    callback_data="SPEC_SERVICES",
                )
            ],
        ]
    )


def service_confirm_keyboard(language: str, data: dict) -> InlineKeyboardMarkup:
    draft_flow = data.get("service_mode") == "create" or data.get("service_status") == "draft"
    save_label = "specialist_service_publish_btn" if draft_flow else "specialist_service_save_changes_btn"
    rows = [[InlineKeyboardButton(text=t(save_label, language), callback_data="SPEC_SERVICE_CONFIRM")]]
    if draft_flow:
        rows.append([InlineKeyboardButton(
            text=t("specialist_service_save_draft_btn", language), callback_data="SPEC_SERVICE_SAVE_DRAFT",
        )])
    rows.append([InlineKeyboardButton(text=t("privacy_cancel_btn", language), callback_data="SPEC_SERVICES")])
    return InlineKeyboardMarkup(inline_keyboard=rows)



def service_delete_confirm_keyboard(
    service_id: str,
    language: str,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("privacy_confirm_btn", language),
                    callback_data=f"SPEC_SERVICE_DELETE_CONFIRM:{service_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=t("privacy_cancel_btn", language),
                    callback_data="SPEC_SERVICES",
                )
            ],
        ]
    )


def parse_service_price(
    value: str,
) -> tuple[
    float | None,
    float | None,
]:
    return (
        SpecialistServicesService
        .parse_price(value)
    )


def service_preview_text(data: dict, language: str) -> str:
    price_from = data.get("service_price_from")
    price_to = data.get("service_price_to")
    currency = data.get("service_currency") or "EUR"

    if price_from is None and price_to is None:
        price = t("specialist_service_price_agreed", language)
    elif price_from is not None and price_to is not None:
        price = f"{float(price_from):.2f}-{float(price_to):.2f} {currency}"
    elif price_from is not None:
        price = f"{float(price_from):.2f} {currency}"
    else:
        price = f"{float(price_to):.2f} {currency}"

    preview = t("specialist_service_preview", language).format(
        title=data.get("service_title") or "-",
        description=data.get("service_description") or "-",
        price=price,
        currency=currency,
    )
    formats = data.get("service_formats") or []
    area = data.get("service_area")
    if formats:
        preview += f"\n{t('specialist_service_formats_label', language)}: {service_formats_text(formats, language)}"
    if area:
        preview += f"\n{t('specialist_service_area_label', language)}: {area}"
    if radius := data.get("service_coverage_radius_km"):
        preview += "\n" + t("specialist_service_coverage_label", language).format(radius=radius)
    return preview


@specialist_services_router.callback_query(F.data == "SPEC_SERVICES")
@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICES_PAGE:"))
async def specialist_services_entry(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    callback_answered: bool = False,
):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )

    page = 0
    if (
        callback.data
        and callback.data.startswith(
            "SPEC_SERVICES_PAGE:"
        )
    ):
        try:
            page = max(
                0,
                int(
                    callback.data.split(
                        ":",
                        1,
                    )[1]
                ),
            )
        except ValueError:
            page = 0

    try:
        async with get_session() as session:
            result = await (
                SpecialistServicesService(
                    session
                ).list_services(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    fallback_language=(
                        fallback_language
                    ),
                    page=page,
                    page_size=(
                        SPECIALIST_SERVICES_PAGE_SIZE
                    ),
                    group_by_status=True,
                    remember_cabinet=(
                        callback.data in {"SPEC_SERVICES", "M_SPECIALIST_CABINETS"}
                        or (callback.data or "").startswith("SPEC_SERVICES_CABINET:")
                    ),
                )
            )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return
    except SpecialistRegistrationError as exc:
        await callback.answer(
            str(exc),
            show_alert=True,
        )
        return

    language = result.actor.language
    services = result.items
    total = result.total

    await state.set_state(None)
    await state.update_data(
        service_form_cabinet_id=None,
        specialist_service_draft_preview=None,
    )

    menu_message = (
        await edit_or_replace_menu_message(
            callback=callback,
            text=format_specialist_services_list(
                services,
                page=page,
                total=total,
                language=language,
            ),
            reply_markup=(
                specialist_services_keyboard(
                    services=services,
                    page=page,
                    total=total,
                    language=language,
                )
            ),
        )
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )

    if not callback_answered:
        await callback.answer()


@specialist_services_router.callback_query(F.data == "SPEC_SERVICE_ADD")
async def add_specialist_service(
    callback: CallbackQuery,
    state: FSMContext,
):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )

    try:
        async with get_session() as session:
            service = SpecialistServicesService(session)
            actor = await (
                service.require_actor(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    fallback_language=(
                        fallback_language
                    ),
                )
            )
            cabinet_id = await service.get_active_form_cabinet(actor)
    except SpecialistRegistrationError:
        await callback.answer(t("cabinet_profile_not_found", fallback_language), show_alert=True)
        return
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return

    language = actor.language

    await state.update_data(
        service_mode="create",
        service_form_cabinet_id=str(cabinet_id),
        specialist_service_draft_preview=None,
        service_create_id=str(uuid4()),
        service_id=None,
        service_status=None,
        service_formats=[],
        service_area=None,
        service_coverage_radius_km=None,
        service_language=language,
        service_specialist_id=str(
            actor.specialist_id
        ),
        service_tenant_id=str(
            actor.tenant_id
        ),
        service_user_id=str(
            actor.user_id
        ),
        service_category_id=None,
        service_profession_id=None,
        service_currency="EUR",
        service_price_from=None,
        service_price_to=None,
    )
    await state.set_state(
        SpecialistServicesFSM.entering_service_title
    )

    menu_message = (
        await edit_or_replace_menu_message(
            callback=callback,
            text=t(
                "specialist_service_title_prompt",
                language,
            ),
            reply_markup=(
                service_form_back_keyboard(
                    language
                )
            ),
        )
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )
    await callback.answer()


@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICE_EDIT:"))
async def edit_specialist_service(
    callback: CallbackQuery,
    state: FSMContext,
):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )
    try:
        service_id = UUID(hex=(callback.data or "").split(":", 1)[1])
    except (IndexError, TypeError, ValueError):
        await callback.answer(
            t(
                "specialist_service_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            result = await (
                SpecialistServicesService(
                    session
                ).get_service_for_editing(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    fallback_language=(
                        fallback_language
                    ),
                    service_id=service_id,
                )
            )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return
    except SpecialistRegistrationError:
        await callback.answer(
            t(
                "specialist_service_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    actor = result.actor
    service_data = result.item
    language = actor.language

    await state.update_data(
        service_mode="edit",
        service_form_cabinet_id=str(service_data.professional_cabinet_id),
        specialist_service_draft_preview=None,
        service_create_id=None,
        service_status=service_data.status,
        service_formats=list(service_data.delivery.formats) if service_data.delivery else [],
        service_area=service_data.delivery.area if service_data.delivery else None,
        service_coverage_radius_km=service_data.delivery.coverage_radius_km if service_data.delivery else None,
        service_language=language,
        service_id=str(
            service_data.service_id
        ),
        service_specialist_id=str(
            actor.specialist_id
        ),
        service_tenant_id=str(
            actor.tenant_id
        ),
        service_user_id=str(
            actor.user_id
        ),
        service_category_id=(
            str(service_data.category_id)
            if service_data.category_id
            else None
        ),
        service_profession_id=(
            str(service_data.profession_id)
            if service_data.profession_id
            else None
        ),
        service_title=service_data.title,
        service_description=(
            service_data.description
        ),
        service_price_from=(
            service_data.price_from
        ),
        service_price_to=(
            service_data.price_to
        ),
        service_currency=(
            service_data.currency
        ),
    )

    await state.set_state(
        SpecialistServicesFSM.entering_service_title
    )

    menu_message = (
        await edit_or_replace_menu_message(
            callback=callback,
            text=t(
                "specialist_service_title_prompt",
                language,
            ),
            reply_markup=(
                service_form_back_keyboard(
                    language
                )
            ),
        )
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )
    await callback.answer()


@specialist_services_router.message(
    SpecialistServicesFSM.entering_service_title
)
async def receive_service_title(
    message: Message,
    state: FSMContext,
):
    fallback_language = normalize_language(
        message.from_user.language_code
    )

    try:
        actor = await (
            require_specialist_services_actor(
                platform_user_id=(
                    message.from_user.id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
        )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await replace_billing_input_screen(
            message=message,
            state=state,
            text=t(
                key,
                fallback_language,
            ),
        )
        return

    language = actor.language
    title = (message.text or "").strip()

    if not title:
        await replace_billing_input_screen(
            message=message,
            state=state,
            text=(
                f"{t('specialist_service_title_required', language)}\n\n"
                f"{t('specialist_service_title_prompt', language)}"
            ),
            reply_markup=service_form_back_keyboard(
                language
            ),
        )
        return

    await state.update_data(
        service_title=title
    )
    await state.set_state(
        SpecialistServicesFSM.entering_service_description
    )

    await replace_billing_input_screen(
        message=message,
        state=state,
        text=t(
            "specialist_service_description_prompt",
            language,
        ),
        reply_markup=service_form_back_keyboard(
            language
        ),
    )


@specialist_services_router.message(
    SpecialistServicesFSM.entering_service_description
)
async def receive_service_description(
    message: Message,
    state: FSMContext,
):
    fallback_language = normalize_language(
        message.from_user.language_code
    )

    try:
        actor = await (
            require_specialist_services_actor(
                platform_user_id=(
                    message.from_user.id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
        )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await replace_billing_input_screen(
            message=message,
            state=state,
            text=t(
                key,
                fallback_language,
            ),
        )
        return

    language = actor.language
    description = (
        message.text or ""
    ).strip()

    if not description:
        await replace_billing_input_screen(
            message=message,
            state=state,
            text=(
                f"{t('specialist_service_description_required', language)}\n\n"
                f"{t('specialist_service_description_prompt', language)}"
            ),
            reply_markup=service_form_back_keyboard(
                language
            ),
        )
        return

    await state.update_data(
        service_description=description
    )
    await state.set_state(SpecialistServicesFSM.choosing_service_formats)
    data = await state.get_data()
    await replace_billing_input_screen(
        message=message, state=state, text=t("specialist_service_formats_prompt", language),
        reply_markup=service_formats_keyboard(data.get("service_formats") or [], language),
    )


def service_formats_keyboard(selected, language: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=("✓ " if code in selected else "") + t(f"specialist_service_format_{code}", language),
            callback_data=f"SPEC_SERVICE_FMT:{code}",
        )]
        for code in SERVICE_FORMATS
    ]
    rows.extend([
        [InlineKeyboardButton(text=t("specialist_service_formats_next", language), callback_data="SPEC_SERVICE_FMT_NEXT")],
        [InlineKeyboardButton(text=t("back", language), callback_data="SPEC_SERVICES")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_coverage_keyboard(language: str, current: int | None) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"{'✓ ' if radius == current else ''}{radius} km",
            callback_data=f"SPEC_SERVICE_COVERAGE:{radius}",
        )]
        for radius in SERVICE_COVERAGE_RADII_KM
    ]
    rows.append([InlineKeyboardButton(
        text=t("specialist_service_coverage_skip", language),
        callback_data="SPEC_SERVICE_COVERAGE:none",
    )])
    rows.extend(service_form_back_keyboard(language).inline_keyboard)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def offer_service_form_recovery(callback: CallbackQuery, language: str):
    await callback.answer()
    if isinstance(callback.message, Message) and callback.message.chat.type == "private":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text=t("search_open_current_screen", language), callback_data="SPEC_SERVICE_REFRESH",
            ),
        ]])
        await callback.message.answer(t("marketplace_use_recovery_button", language), reply_markup=keyboard)


@specialist_services_router.callback_query(F.data == "SPEC_SERVICE_REFRESH")
async def recover_service_form(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return
    data = await state.get_data()
    step = await state.get_state()
    if not data.get("service_form_cabinet_id") or step not in SpecialistServicesFSM.__all_states_names__:
        await specialist_services_entry(callback, state)
        return

    await callback.answer()
    language = data.get("service_language") or normalize_language(callback.from_user.language_code)
    text_keys = {
        SpecialistServicesFSM.entering_service_title.state: "specialist_service_title_prompt",
        SpecialistServicesFSM.entering_service_description.state: "specialist_service_description_prompt",
        SpecialistServicesFSM.choosing_service_formats.state: "specialist_service_formats_prompt",
        SpecialistServicesFSM.entering_service_area.state: "specialist_service_area_prompt",
        SpecialistServicesFSM.choosing_service_coverage.state: "specialist_service_coverage_prompt",
        SpecialistServicesFSM.entering_service_price.state: "specialist_service_price_prompt",
    }
    if step == SpecialistServicesFSM.confirming_service.state:
        text = service_preview_text(data, language)
        keyboard = service_confirm_keyboard(language, data)
    else:
        text = t(text_keys[step], language)
        if step == SpecialistServicesFSM.choosing_service_formats.state:
            keyboard = service_formats_keyboard(data.get("service_formats") or [], language)
        elif step == SpecialistServicesFSM.choosing_service_coverage.state:
            keyboard = service_coverage_keyboard(language, data.get("service_coverage_radius_km"))
        elif step == SpecialistServicesFSM.entering_service_price.state:
            keyboard = service_price_keyboard(language)
        else:
            keyboard = service_form_back_keyboard(language)
    menu = await edit_or_replace_menu_message(callback=callback, text=text, reply_markup=keyboard)
    await state.update_data(last_menu_message_id=menu.message_id)


async def service_format_step(callback: CallbackQuery, state: FSMContext, expected: State) -> dict | None:
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        return None
    data = await state.get_data()
    if (
        await state.get_state() != expected.state or not data.get("service_form_cabinet_id")
        or data.get("last_menu_message_id") != callback.message.message_id
    ):
        return None
    return data


@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICE_FMT:"))
async def toggle_service_format(callback: CallbackQuery, state: FSMContext):
    data = await service_format_step(callback, state, SpecialistServicesFSM.choosing_service_formats)
    language = (data or {}).get("service_language") or normalize_language(callback.from_user.language_code)
    code = (callback.data or "").split(":", 1)[1]
    if data is None or code not in SERVICE_FORMATS:
        await offer_service_form_recovery(callback, language)
        return
    selected = set(data.get("service_formats") or [])
    if code in selected:
        selected.remove(code)
    else:
        selected.add(code)
    formats = [value for value in SERVICE_FORMATS if value in selected]
    await callback.answer()
    menu = await edit_or_replace_menu_message(
        callback=callback, text=t("specialist_service_formats_prompt", language),
        reply_markup=service_formats_keyboard(formats, language),
    )
    await state.update_data(service_formats=formats, last_menu_message_id=menu.message_id)


@specialist_services_router.callback_query(F.data == "SPEC_SERVICE_FMT_NEXT")
async def finish_service_formats(callback: CallbackQuery, state: FSMContext):
    data = await service_format_step(callback, state, SpecialistServicesFSM.choosing_service_formats)
    language = (data or {}).get("service_language") or normalize_language(callback.from_user.language_code)
    if data is None:
        await offer_service_form_recovery(callback, language)
        return
    formats = data.get("service_formats") or []
    if not formats:
        await callback.answer(t("specialist_service_formats_prompt", language), show_alert=True)
        return
    await callback.answer()
    if "at_client" not in formats:
        await state.update_data(service_coverage_radius_km=None)
    if formats == ["remote"]:
        await state.update_data(service_area=None)
        next_state = SpecialistServicesFSM.entering_service_price
        key = "specialist_service_price_prompt"
        keyboard = service_price_keyboard(language)
    else:
        next_state = SpecialistServicesFSM.entering_service_area
        key = "specialist_service_area_prompt"
        keyboard = service_form_back_keyboard(language)
    menu = await edit_or_replace_menu_message(callback=callback, text=t(key, language), reply_markup=keyboard)
    await state.update_data(last_menu_message_id=menu.message_id)
    await state.set_state(next_state)


@specialist_services_router.message(SpecialistServicesFSM.entering_service_area, F.text, ~F.text.startswith("/"))
async def receive_service_area(message: Message, state: FSMContext):
    if message.chat.type != "private":
        return
    data = await state.get_data()
    language = data.get("service_language") or normalize_language(message.from_user.language_code)
    try:
        delivery = ServiceDelivery(tuple(data.get("service_formats") or ()), message.text)
    except ValueError:
        await message.answer(t("specialist_service_area_prompt", language))
        return
    await state.update_data(service_area=delivery.area)
    if "at_client" in delivery.formats:
        await state.set_state(SpecialistServicesFSM.choosing_service_coverage)
        await replace_billing_input_screen(
            message=message, state=state, text=t("specialist_service_coverage_prompt", language),
            reply_markup=service_coverage_keyboard(language, data.get("service_coverage_radius_km")),
        )
        return

    await state.set_state(SpecialistServicesFSM.entering_service_price)
    await replace_billing_input_screen(
        message=message, state=state, text=t("specialist_service_price_prompt", language),
        reply_markup=service_price_keyboard(language),
    )


@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICE_COVERAGE:"))
async def choose_service_coverage(callback: CallbackQuery, state: FSMContext):
    data = await service_format_step(callback, state, SpecialistServicesFSM.choosing_service_coverage)
    language = (data or {}).get("service_language") or normalize_language(callback.from_user.language_code)
    raw = callback.data.split(":", 1)[1]
    choices = {str(radius): radius for radius in SERVICE_COVERAGE_RADII_KM}
    choices["none"] = None
    if data is None or raw not in choices:
        await offer_service_form_recovery(callback, language)
        return
    await callback.answer()
    menu = await edit_or_replace_menu_message(
        callback=callback, text=t("specialist_service_price_prompt", language),
        reply_markup=service_price_keyboard(language),
    )
    await state.update_data(service_coverage_radius_km=choices[raw], last_menu_message_id=menu.message_id)
    await state.set_state(SpecialistServicesFSM.entering_service_price)


@specialist_services_router.callback_query(F.data == "SPEC_SERVICE_PRICE_SKIP")
async def skip_service_price(callback: CallbackQuery, state: FSMContext):
    fallback_language = normalize_language(callback.from_user.language_code)
    if await service_format_step(callback, state, SpecialistServicesFSM.entering_service_price) is None:
        await offer_service_form_recovery(callback, fallback_language)
        return

    try:
        actor = await (
            require_specialist_services_actor(
                platform_user_id=(
                    callback.from_user.id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
        )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return

    language = actor.language

    await state.update_data(service_price_from=None, service_price_to=None)
    await state.set_state(SpecialistServicesFSM.confirming_service)

    data = await state.get_data()

    menu_message = await edit_or_replace_menu_message(
        callback=callback,
        text=service_preview_text(
            data,
            language,
        ),
        reply_markup=service_confirm_keyboard(language, data),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )
    await callback.answer()


@specialist_services_router.message(
    SpecialistServicesFSM.entering_service_price
)
async def receive_service_price(
    message: Message,
    state: FSMContext,
):
    fallback_language = normalize_language(
        message.from_user.language_code
    )

    try:
        actor = await (
            require_specialist_services_actor(
                platform_user_id=(
                    message.from_user.id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
        )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await replace_billing_input_screen(
            message=message,
            state=state,
            text=t(
                key,
                fallback_language,
            ),
        )
        return

    language = actor.language

    try:
        price_from, price_to = parse_service_price(
            message.text or ""
        )
    except (TypeError, ValueError):
        await replace_billing_input_screen(
            message=message,
            state=state,
            text=(
                f"{t('specialist_service_price_invalid', language)}\n\n"
                f"{t('specialist_service_price_prompt', language)}"
            ),
            reply_markup=service_price_keyboard(
                language
            ),
        )
        return

    await state.update_data(
        service_price_from=price_from,
        service_price_to=price_to,
    )
    await state.set_state(
        SpecialistServicesFSM.confirming_service
    )

    data = await state.get_data()

    await replace_billing_input_screen(
        message=message,
        state=state,
        text=service_preview_text(
            data,
            language,
        ),
        reply_markup=service_confirm_keyboard(language, data),
    )


@specialist_services_router.callback_query(F.data.in_({"SPEC_SERVICE_CONFIRM", "SPEC_SERVICE_SAVE_DRAFT"}))
async def confirm_specialist_service(
    callback: CallbackQuery,
    state: FSMContext,
):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )
    data = await state.get_data()
    if (
        not isinstance(callback.message, Message) or callback.message.chat.type != "private"
        or await state.get_state() != SpecialistServicesFSM.confirming_service.state
        or data.get("last_menu_message_id") != callback.message.message_id
        or not data.get("service_form_cabinet_id")
    ):
        await offer_service_form_recovery(callback, fallback_language)
        return

    draft_flow = data.get("service_mode") == "create" or data.get("service_status") == "draft"
    save_draft = callback.data == "SPEC_SERVICE_SAVE_DRAFT"
    if save_draft and not draft_flow:
        await callback.answer(t("specialist_service_form_expired", fallback_language), show_alert=True)
        return
    status = ("draft" if save_draft else "active") if draft_flow else None
    title = (
        data.get("service_title")
        or ""
    ).strip()
    description = (
        data.get("service_description")
        or ""
    ).strip()

    if not title:
        await callback.answer(
            t(
                "specialist_service_title_required",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    if not description:
        await callback.answer(
            t(
                "specialist_service_description_required",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    mode = (
        data.get("service_mode")
        or "create"
    )
    raw_service_id = (
        data.get("service_id")
        if mode == "edit"
        else None
    )

    if (
        mode == "edit"
        and not raw_service_id
    ):
        await callback.answer(
            t(
                "specialist_service_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        await state.clear()
        return

    try:
        delivery = ServiceDelivery(
            tuple(data.get("service_formats") or ()), data.get("service_area"), data.get("service_coverage_radius_km"),
        )
        cabinet_id = UUID(data["service_form_cabinet_id"])
        new_service_id = UUID(data["service_create_id"]) if mode == "create" else None
        service_id = (
            UUID(str(raw_service_id))
            if raw_service_id
            else None
        )
        category_id = (
            UUID(
                str(
                    data[
                        "service_category_id"
                    ]
                )
            )
            if data.get(
                "service_category_id"
            )
            else None
        )
        profession_id = (
            UUID(
                str(
                    data[
                        "service_profession_id"
                    ]
                )
            )
            if data.get(
                "service_profession_id"
            )
            else None
        )
    except (
        KeyError,
        TypeError,
        ValueError,
    ):
        await callback.answer(
            t(
                "specialist_service_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            action = await (
                SpecialistServicesService(
                    session
                ).save_service(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    fallback_language=(
                        fallback_language
                    ),
                    service_id=service_id,
                    expected_cabinet_id=cabinet_id,
                    new_service_id=new_service_id,
                    status=status,
                    delivery=delivery,
                    category_id=category_id,
                    profession_id=profession_id,
                    title=title,
                    description=description,
                    price_from=data.get(
                        "service_price_from"
                    ),
                    price_to=data.get(
                        "service_price_to"
                    ),
                    currency=(
                        data.get(
                            "service_currency"
                        )
                        or "EUR"
                    ),
                )
            )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return
    except (SpecialistRegistrationError, ValueError):
        await callback.answer(t("specialist_service_form_expired", fallback_language), show_alert=True)
        return

    service, _ = action.result
    key = "specialist_service_saved"
    if service.status == "draft":
        key = "specialist_service_draft_saved"
    elif draft_flow:
        key = "specialist_service_published"
    await callback.answer(t(key, action.actor.language))
    await clear_cabinet_navigation(state)
    await specialist_services_entry(callback, state, callback_answered=True)


@specialist_services_router.callback_query(F.data.regexp(r"^SPEC_SERVICE_DRAFT:[0-9a-f]{32}$"))
async def preview_saved_service_draft(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return
    service_id = UUID(hex=callback.data.split(":")[1])
    language = normalize_language(callback.from_user.language_code)
    try:
        async with get_session() as session:
            result = await SpecialistServicesService(session).get_service_for_editing(
                platform_user_id=callback.from_user.id, fallback_language=language, service_id=service_id,
            )
    except (SpecialistServicesAccessError, SpecialistRegistrationError):
        await callback.answer(t("specialist_service_not_found", language), show_alert=True)
        return
    item = result.item
    language = result.actor.language
    if item.status != "draft":
        await callback.answer(t("specialist_service_not_found", language), show_alert=True)
        return
    preview = {
        "service_title": item.title, "service_description": item.description,
        "service_price_from": item.price_from, "service_price_to": item.price_to, "service_currency": item.currency,
        "service_formats": item.delivery.formats if item.delivery else (),
        "service_area": item.delivery.area if item.delivery else None,
        "service_coverage_radius_km": item.delivery.coverage_radius_km if item.delivery else None,
    }
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("specialist_service_publish_btn", language),
                              callback_data=f"SPEC_SERVICE_PUBLISH_DRAFT:{service_id.hex}")],
        [InlineKeyboardButton(text=t("back", language), callback_data="SPEC_SERVICES")],
    ])
    await callback.answer()
    menu = await edit_or_replace_menu_message(
        callback=callback, text=service_preview_text(preview, language), reply_markup=keyboard,
    )
    await state.set_state(None)
    await state.update_data(
        service_form_cabinet_id=None, last_menu_message_id=menu.message_id, specialist_service_draft_preview=str(service_id),
    )


@specialist_services_router.callback_query(F.data.regexp(r"^SPEC_SERVICE_PUBLISH_DRAFT:[0-9a-f]{32}$"))
async def publish_saved_service_draft(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer()
        return
    service_id = UUID(hex=callback.data.split(":")[1])
    language = normalize_language(callback.from_user.language_code)
    data = await state.get_data()
    if data.get("last_menu_message_id") != callback.message.message_id or data.get("specialist_service_draft_preview") != str(service_id):
        await callback.answer(t("specialist_service_form_expired", language), show_alert=True)
        return
    try:
        async with get_session() as session:
            result = await SpecialistServicesService(session).toggle_service_status(
                platform_user_id=callback.from_user.id, fallback_language=language,
                service_id=service_id, publish_draft=True,
            )
    except (SpecialistServicesAccessError, SpecialistRegistrationError):
        await callback.answer(t("specialist_service_not_found", language), show_alert=True)
        return
    await callback.answer(t("specialist_service_published", result.actor.language))
    await clear_cabinet_navigation(state)
    await specialist_services_entry(callback, state, callback_answered=True)



@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICE_PAUSE:"))
async def pause_specialist_service(
    callback: CallbackQuery,
    state: FSMContext,
):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )
    try:
        _, raw_id, target_status = (callback.data or "").split(":")
        service_id = UUID(hex=raw_id)
        if target_status not in {"active", "paused"}:
            raise ValueError("Invalid service status.")
    except (TypeError, ValueError):
        await callback.answer(
            t(
                "specialist_service_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            action = await (
                SpecialistServicesService(
                    session
                ).toggle_service_status(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    fallback_language=(
                        fallback_language
                    ),
                    service_id=service_id,
                    target_status=target_status,
                )
            )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return
    except (
        SpecialistRegistrationError,
        ValueError,
    ) as exc:
        await callback.answer(
            str(exc),
            show_alert=True,
        )
        return

    await callback.answer(
        t(
            "specialist_service_status_changed",
            action.actor.language,
        )
    )

    await specialist_services_entry(
        callback,
        state,
        callback_answered=True,
    )


@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICE_DELETE:"))
async def ask_delete_specialist_service(callback: CallbackQuery, state: FSMContext):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )

    try:
        actor = await (
            require_specialist_services_actor(
                platform_user_id=(
                    callback.from_user.id
                ),
                fallback_language=(
                    fallback_language
                ),
            )
        )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return

    language = actor.language
    try:
        service_id = UUID(hex=(callback.data or "").split(":", 1)[1])
    except (IndexError, TypeError, ValueError):
        await callback.answer(t("specialist_service_not_found", language), show_alert=True)
        return

    await callback.answer()

    menu_message = await edit_or_replace_menu_message(
        callback=callback,
        text=t(
            "specialist_service_delete_confirm",
            language,
        ),
        reply_markup=service_delete_confirm_keyboard(
            service_id.hex,
            language,
        ),
    )

    await state.update_data(
        last_menu_message_id=(
            menu_message.message_id
        ),
    )


@specialist_services_router.callback_query(F.data.startswith("SPEC_SERVICE_DELETE_CONFIRM:"))
async def delete_specialist_service(
    callback: CallbackQuery,
    state: FSMContext,
):
    fallback_language = normalize_language(
        callback.from_user.language_code
    )

    try:
        service_id = UUID(
            (callback.data or "").split(
                ":",
                1,
            )[1]
        )
    except (
        IndexError,
        TypeError,
        ValueError,
    ):
        await callback.answer(
            t(
                "specialist_service_not_found",
                fallback_language,
            ),
            show_alert=True,
        )
        return

    try:
        async with get_session() as session:
            action = await (
                SpecialistServicesService(
                    session
                ).delete_service(
                    platform_user_id=(
                        callback.from_user.id
                    ),
                    fallback_language=(
                        fallback_language
                    ),
                    service_id=service_id,
                )
            )
    except SpecialistServicesAccessError as exc:
        key = (
            "billing_start_required"
            if exc.reason == "user_not_found"
            else "cabinet_profile_not_found"
        )
        await callback.answer(
            t(key, fallback_language),
            show_alert=True,
        )
        return
    except (
        SpecialistRegistrationError,
        ValueError,
    ) as exc:
        await callback.answer(
            str(exc),
            show_alert=True,
        )
        return

    await callback.answer(
        t(
            "specialist_service_deleted",
            action.actor.language,
        )
    )

    await specialist_services_entry(
        callback,
        state,
        callback_answered=True,
    )
