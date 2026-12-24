from dataclasses import dataclass
from uuid import UUID

from database.repositories.contact import (
    ContactChatRepository,
    ContactThreadNotFoundError,
    ServiceOrderNotFoundError,
)
from database.repositories.translation import (
    TranslationRepository,
    normalize_translation_language,
    normalize_translation_mode,
)
from database.repositories.specialist import (
    SpecialistRepository,
)
from database.repositories.event import EventRepository
from database.repositories.support import SupportRepository
from database.repositories.contact_detection import ContactDetectionRepository
from services.contact_detection import ContactDetectionService
from database.repositories.rate_limit import RateLimitRepository
from services.rate_limit import RateLimitError, RateLimitService
from datetime import datetime, timedelta
class ContactChatError(Exception):
    pass


class ContactChatMessageReplay(ContactChatError):
    pass


class ContactChatRateLimitError(
    ContactChatError
):
    pass


class ContactChatThreadNotFoundError(
    ContactChatError
):
    pass


class ContactChatOrderNotFoundError(
    ContactChatError
):
    pass


@dataclass
class ContactRequestResult:
    contact_request_id: UUID
    thread_id: UUID
    first_message_id: UUID
    notification_id: UUID
    specialist_user_id: UUID
    contact_token: str
    message_masked: bool = False
    detection_types: list[str] | None = None
    thread_restricted: bool = False
    was_existing: bool = False

@dataclass(frozen=True)
class ExistingContactChat:
    contact_request_id: UUID
    thread_id: UUID

@dataclass(frozen=True)
class ContactCabinetContext:
    specialist_id: UUID
    specialist_user_id: UUID
    professional_cabinet_id: UUID
    profession_id: UUID

@dataclass
class ContactRequestStatusResult:
    contact_request_id: UUID
    thread_id: UUID
    status: str
    thread_status: str

@dataclass
class ContactThreadMessageResult:
    thread_id: UUID
    message_id: UUID
    notification_id: UUID
    sender_user_id: UUID
    receiver_user_id: UUID
    thread_status: str
    message_masked: bool = False
    detection_types: list[str] | None = None
    thread_restricted: bool = False

@dataclass
class ContactReadReceiptResult:
    thread_id: UUID
    message_id: UUID
    user_id: UUID
    receipt_id: UUID

@dataclass
class ContactThreadStatusResult:
    thread_id: UUID
    status: str

@dataclass
class ServiceOrderDraftResult:
    order_id: UUID
    thread_id: UUID
    contact_request_id: UUID | None
    status: str

@dataclass
class ServiceOrderStatusResult:
    order_id: UUID
    thread_id: UUID
    contact_request_id: UUID | None
    status: str

@dataclass
class ServiceOrderListItem:
    order_id: UUID
    thread_id: UUID
    contact_request_id: UUID | None
    specialist_name: str
    client_name: str
    profession_name: str | None
    status: str
    description: str | None
    schedule_text: str | None
    agreed_amount: float | None
    currency: str
    created_at: datetime
    is_client: bool

@dataclass
class ContactThreadVisibilityResult:
    thread_id: UUID
    user_id: UUID
    is_archived: bool
    is_hidden: bool

@dataclass
class ContactThreadCompletionRequestResult:
    thread_id: UUID
    contact_request_id: UUID | None
    notification_id: UUID
    requested_for_user_id: UUID

@dataclass(frozen=True)
class ContactThreadFinishResult:
    thread_id: UUID
    action: str
    contact_request_id: UUID | None = None
    requested_for_user_id: UUID | None = None
    requested_for_role: str | None = None

@dataclass(frozen=True)
class OverdueCompletionRequest:
    contact_request_id: UUID
    tenant_id: UUID
    client_user_id: UUID
    specialist_id: UUID
    requested_at: datetime

@dataclass(frozen=True)
class CompletionEscalationResult:
    processed_count: int
    skipped_count: int
    support_ticket_ids: tuple[UUID, ...]

@dataclass
class ContactThreadListItem:
    thread_id: UUID
    specialist_name: str
    profession_name: str | None
    last_message_text: str | None
    last_message_at: datetime | None
    unread_count: int
    status: str
    cabinet_label: str | None = None
    service_title: str | None = None

def thread_service_title(thread) -> str | None:
    metadata = getattr(thread, "extra_metadata", None)
    title = metadata.get("service_title") if isinstance(metadata, dict) else None
    if isinstance(title, str):
        return title.strip() or None
    return None


@dataclass
class ContactThreadMessageItem:
    text: str
    original_text: str
    is_sent_by_viewer: bool
    is_system: bool
    created_at: datetime
    used_translation: bool = False
    attachment: dict | None = None

@dataclass
class ContactThreadDetail:
    thread_id: UUID
    contact_request_id: UUID | None
    specialist_name: str
    client_name: str
    profession_name: str | None
    request_text: str | None
    request_status: str | None
    thread_status: str
    active_order_id: UUID | None
    active_order_status: str | None
    active_order_created_by: UUID | None
    show_original_button: bool
    messages: list[ContactThreadMessageItem]
    cabinet_label: str | None = None
    service_title: str | None = None

@dataclass(frozen=True)
class ContactThreadNotificationContext:
    thread_id: UUID
    contact_request_id: UUID | None
    specialist_id: UUID
    professional_cabinet_id: UUID
    receiver_role: str
    sender_role: str
    sender_name: str
    profession_name: str | None


@dataclass
class ContactRequestListItem:
    contact_request_id: UUID
    thread_id: UUID | None
    specialist_name: str
    profession_name: str | None
    message: str
    status: str
    created_at: datetime


@dataclass
class ContactRequestDetail:
    contact_request_id: UUID
    thread_id: UUID | None
    specialist_name: str
    profession_name: str | None
    message: str
    status: str
    created_at: datetime

@dataclass(frozen=True)
class SpecialistClientListItem:
    client_id: UUID
    display_name: str
    requests_count: int
    first_request_at: datetime
    last_request_at: datetime
    last_request_status: str
    latest_thread_id: UUID | None


@dataclass
class SpecialistContactRequestListItem:
    contact_request_id: UUID
    thread_id: UUID | None
    client_user_id: UUID
    client_name: str
    profession_name: str | None
    message: str
    status: str
    created_at: datetime

@dataclass
class ServiceOrderFormData:
    description: str
    schedule_text: str | None
    agreed_amount: float | None
    currency: str

CHAT_ATTACHMENT_TYPES = {
    "photo",
    "document",
}
CHAT_ATTACHMENT_MAX_SIZE_BYTES = 20 * 1024 * 1024

class ContactChatService:
    def __init__(
        self,
        repository: ContactChatRepository | None,
        rate_limit_service: RateLimitService | None = None,
        webhook_publisher=None,
    ):
        self.repository = repository
        self.webhook_publisher = webhook_publisher

        if rate_limit_service is not None:
            self.rate_limit_service = rate_limit_service
        elif repository is not None:
            self.rate_limit_service = RateLimitService(
                RateLimitRepository(repository.session)
            )
        else:
            self.rate_limit_service = None

    async def _get_translation_preview_context(
        self,
        *,
        user_id: UUID,
    ) -> tuple[str, str]:
        repository = TranslationRepository(
            self.repository.session
        )

        translation_mode = (
            await repository.get_translation_mode(
                user_id
            )
        )
        message_language = (
            await repository
            .get_user_message_language(
                user_id
            )
        )

        return (
            normalize_translation_mode(
                translation_mode
            ),
            normalize_translation_language(
                message_language
            ),
        )

    async def _get_active_specialist_cabinet_id(
        self,
        *,
        user_id: UUID,
    ) -> UUID | None:
        if self.repository is None:
            return None

        specialist_repository = SpecialistRepository(
            self.repository.session
        )
        specialist = (
            await specialist_repository.get_by_user_id(
                user_id
            )
        )

        if (
            not specialist
            or not specialist
            .active_professional_cabinet_id
        ):
            return None

        cabinet = await (
            specialist_repository
            .get_active_professional_cabinet(
                tenant_id=specialist.tenant_id,
                specialist_id=specialist.id,
            )
        )

        return cabinet.id if cabinet else None

    async def _get_contact_cabinet_context(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID | None,
        professional_cabinet_id: UUID | None = None,
    ) -> ContactCabinetContext:
        specialist = (
            await self.repository
            .get_contactable_specialist(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
            )
        )

        if not specialist:
            raise ContactChatError(
                "Specialist is not available for contact."
            )

        if specialist.user_id == from_user_id:
            raise ContactChatError(
                "You cannot contact your own specialist profile."
            )

        cabinet = (
            await self.repository
            .get_approved_professional_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist.id,
                requested_profession_id=profession_id,
                **({"professional_cabinet_id": professional_cabinet_id} if professional_cabinet_id else {}),
            )
        )

        if not cabinet:
            raise ContactChatError(
                "Specialist profession is not available."
            )

        return ContactCabinetContext(
            specialist_id=specialist.id,
            specialist_user_id=specialist.user_id,
            professional_cabinet_id=cabinet.id,
            profession_id=cabinet.profession_id,
        )

    def parse_service_order_form(self, text: str) -> ServiceOrderFormData:
        lines = [
            line.strip()
            for line in (text or "").splitlines()
            if line.strip()
        ]

        if not lines:
            raise ContactChatError("Order description is required.")

        description = lines[0]
        if len(description) < 5:
            raise ContactChatError("Order description is too short.")

        schedule_text = lines[1] if len(lines) > 1 else None
        amount_line = lines[2] if len(lines) > 2 else "-"

        agreed_amount = None
        currency = "EUR"

        if amount_line and amount_line != "-":
            parts = amount_line.replace(",", ".").split()
            try:
                agreed_amount = float(parts[0])
            except (IndexError, TypeError, ValueError) as exc:
                raise ContactChatError("Order amount must be a number or '-'.") from exc

            if agreed_amount < 0:
                raise ContactChatError("Order amount cannot be negative.")

            if len(parts) > 1:
                currency = parts[1].upper()

            if len(currency) != 3:
                raise ContactChatError("Order currency must use 3 letters, for example EUR.")

        return ServiceOrderFormData(
            description=description,
            schedule_text=schedule_text,
            agreed_amount=agreed_amount,
            currency=currency,
        )

    def _normalize_language(
        self,
        language: str | None,
    ) -> str:
        return (
            language
            if language in {
                "ru",
                "en",
                "pt",
                "uk",
                "pl",
                "de",
                "nl",
            }
            else "ru"
        )

    def _validate_contact_message(self, message: str) -> str:
        normalized = (message or "").strip()

        if not normalized:
            raise ContactChatError("Message cannot be empty.")

        return normalized

    def _validate_thread_message(self, message: str) -> str:
        normalized = (message or "").strip()
        if not normalized:
            raise ContactChatError("Message cannot be empty.")
        return normalized

    def _validate_chat_attachment(
        self,
        attachment: dict | None,
    ) -> dict | None:
        if not attachment:
            return None

        attachment_type = str(
            attachment.get("type") or ""
        ).strip()
        file_id = str(
            attachment.get("file_id") or ""
        ).strip()
        file_unique_id = str(
            attachment.get("file_unique_id") or ""
        ).strip()

        if attachment_type not in CHAT_ATTACHMENT_TYPES:
            raise ContactChatError(
                "Unsupported attachment type."
            )

        if not file_id:
            raise ContactChatError(
                "Attachment file is missing."
            )

        raw_file_size = attachment.get("file_size")
        try:
            file_size = (
                int(raw_file_size)
                if raw_file_size is not None
                else None
            )
        except (TypeError, ValueError) as exc:
            raise ContactChatError(
                "Invalid attachment size."
            ) from exc

        if file_size is not None:
            if file_size < 0:
                raise ContactChatError(
                    "Invalid attachment size."
                )

            if file_size > CHAT_ATTACHMENT_MAX_SIZE_BYTES:
                raise ContactChatError(
                    "Attachment is too large."
                )

        return {
            "type": attachment_type,
            "file_id": file_id,
            "file_unique_id": file_unique_id or None,
            "file_name": (
                str(attachment.get("file_name") or "").strip()
                or None
            ),
            "mime_type": (
                str(attachment.get("mime_type") or "").strip()
                or None
            ),
            "file_size": file_size,
        }

    def _message_attachment(
        self,
        message,
    ) -> dict | None:
        metadata = dict(
            message.extra_metadata or {}
        )
        attachment = metadata.get("attachment")

        if not isinstance(attachment, dict):
            return None

        attachment_type = attachment.get("type")
        file_id = attachment.get("file_id")

        if (
            attachment_type not in CHAT_ATTACHMENT_TYPES
            or not file_id
        ):
            return None

        return dict(attachment)

    async def list_specialist_requests(
        self,
        *,
        specialist_id: UUID,
        status: str = "new",
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
    ) -> list[SpecialistContactRequestListItem]:
        rows = await self.repository.list_contact_requests_for_specialist(
            specialist_id=specialist_id,
            status=status,
            limit=limit,
            offset=offset,
            language=self._normalize_language(language),
        )

        items = []
        for (
            contact_request,
            thread_id,
            client_user_id,
            display_name,
            first_name,
            username,
            profession_name,
        ) in rows:
            client_name = display_name or first_name or username or "Client"
            items.append(
                SpecialistContactRequestListItem(
                    contact_request_id=contact_request.id,
                    thread_id=thread_id,
                    client_user_id=client_user_id,
                    client_name=client_name,
                    profession_name=profession_name,
                    message=contact_request.message,
                    status=contact_request.status,
                    created_at=contact_request.created_at,
                )
            )

        return items

    async def find_existing_contact_chat(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID | None = None,
        professional_cabinet_id: UUID | None = None,
    ) -> ExistingContactChat | None:
        context = await self._get_contact_cabinet_context(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=specialist_id,
            profession_id=profession_id,
            **({"professional_cabinet_id": professional_cabinet_id} if professional_cabinet_id else {}),
        )

        contact_request = (
            await self.repository.get_active_contact_request_for_pair(
                tenant_id=tenant_id,
                from_user_id=from_user_id,
                specialist_id=context.specialist_id,
                professional_cabinet_id=(
                    context.professional_cabinet_id
                ),
            )
        )
        if not contact_request:
            return None

        thread = await self.repository.get_thread_by_contact_request_id(
            contact_request.id,
        )
        if not thread:
            raise ContactChatError("Conversation thread not found.")

        return ExistingContactChat(
            contact_request_id=contact_request.id,
            thread_id=thread.id,
        )

    async def open_contact_chat(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID | None = None,
        original_language: str | None = None,
        service_title_query: str | None = None,
        professional_cabinet_id: UUID | None = None,
    ) -> ExistingContactChat:
        cabinet_scope = {"professional_cabinet_id": professional_cabinet_id} if professional_cabinet_id else {}
        existing_chat = await self.find_existing_contact_chat(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=specialist_id,
            profession_id=profession_id,
            **cabinet_scope,
        )
        if existing_chat:
            return existing_chat

        if self.rate_limit_service is not None:
            try:
                await (
                    self.rate_limit_service
                    .ensure_contact_request_allowed(
                        tenant_id=tenant_id,
                        user_id=from_user_id,
                    )
                )
            except RateLimitError as exc:
                raise ContactChatRateLimitError(
                    str(exc)
                ) from exc

        context = await self._get_contact_cabinet_context(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=specialist_id,
            profession_id=profession_id,
            **cabinet_scope,
        )

        contact_request, thread = await (
            self.repository
            .create_empty_contact_thread(
                tenant_id=tenant_id,
                from_user_id=from_user_id,
                specialist_id=context.specialist_id,
                profession_id=context.profession_id,
                professional_cabinet_id=(
                    context.professional_cabinet_id
                ),
                specialist_user_id=(
                    context.specialist_user_id
                ),
                original_language=self._normalize_language(
                    original_language,
                ),
                **({"service_title_query": service_title_query} if service_title_query else {}),
            )
        )

        return ExistingContactChat(
            contact_request_id=contact_request.id,
            thread_id=thread.id,
        )

    async def create_contact_request(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID | None = None,
        message: str,
        original_language: str | None = None,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ContactRequestResult:
        normalized_message = self._validate_contact_message(message)
        if self.rate_limit_service is not None:
            try:
                await self.rate_limit_service.ensure_contact_request_allowed(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                )
            except RateLimitError as exc:
                raise ContactChatRateLimitError(
                    str(exc)
                ) from exc

        context = await self._get_contact_cabinet_context(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=specialist_id,
            profession_id=profession_id,
        )

        existing_contact_request = await self.repository.get_active_contact_request_for_pair(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=context.specialist_id,
            professional_cabinet_id=(
                context.professional_cabinet_id
            ),
        )
        if existing_contact_request:
            existing_thread = await self.repository.get_thread_by_contact_request_id(
                existing_contact_request.id
            )
            if not existing_thread:
                raise ContactChatError("Conversation thread not found.")

            contact_token = (existing_contact_request.extra_metadata or {}).get(
                "contact_token",
                "",
            )

            return ContactRequestResult(
                contact_request_id=existing_contact_request.id,
                thread_id=existing_thread.id,
                first_message_id=existing_thread.id,
                notification_id=existing_thread.id,
                specialist_user_id=context.specialist_user_id,
                contact_token=contact_token,
                was_existing=True,
            )

        create_kwargs = {
            "tenant_id": tenant_id,
            "from_user_id": from_user_id,
            "specialist_id": context.specialist_id,
            "profession_id": context.profession_id,
            "professional_cabinet_id": (
                context.professional_cabinet_id
            ),
            "specialist_user_id": (
                context.specialist_user_id
            ),
            "message": normalized_message,
            "original_language": (
                self._normalize_language(
                    original_language
                )
            ),
        }
        if platform != "telegram":
            create_kwargs["platform"] = platform
        if (
            not commit
            or self.webhook_publisher is not None
        ):
            create_kwargs["commit"] = False

        contact_request, thread, first_message, notification = (
            await self.repository
            .create_contact_request_with_thread(
                **create_kwargs
            )
        )

        contact_token = (contact_request.extra_metadata or {}).get("contact_token", "")
        try:
            detection_result = await ContactDetectionService(
                ContactDetectionRepository(
                    self.repository.session
                )
            ).process_message(
                first_message.id,
                commit=(
                    commit
                    and self.webhook_publisher is None
                ),
            )

            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "contact_request.created"
                    ),
                    payload={
                        "contact_request_id": str(
                            contact_request.id
                        ),
                        "thread_id": str(
                            thread.id
                        ),
                        "specialist_id": str(
                            context.specialist_id
                        ),
                        "professional_cabinet_id": str(
                            context.professional_cabinet_id
                        ),
                        "status": (
                            contact_request.status
                        ),
                    },
                )
                if commit:
                    await (
                        self.repository.session.commit()
                    )
        except Exception:
            await self.repository.session.rollback()
            raise

        return ContactRequestResult(
            contact_request_id=contact_request.id,
            thread_id=thread.id,
            first_message_id=first_message.id,
            notification_id=notification.id,
            specialist_user_id=context.specialist_user_id,
            contact_token=contact_token,
            message_masked=detection_result.is_masked,
            detection_types=detection_result.detected_types,
            thread_restricted=detection_result.thread_restricted,
        )

    async def start_contact_chat(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID | None = None,
        message: str,
        original_language: str | None = None,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ContactRequestResult:
        create_kwargs = {
            "tenant_id": tenant_id,
            "from_user_id": from_user_id,
            "specialist_id": specialist_id,
            "profession_id": profession_id,
            "message": message,
            "original_language": original_language,
        }
        if platform != "telegram":
            create_kwargs["platform"] = platform
        if not commit:
            create_kwargs["commit"] = False

        result = await self.create_contact_request(
            **create_kwargs
        )

        if not result.was_existing:
            return result

        message_kwargs = {
            "tenant_id": tenant_id,
            "thread_id": result.thread_id,
            "sender_user_id": from_user_id,
            "text": message,
            "original_language": original_language,
        }
        if platform != "telegram":
            message_kwargs["platform"] = platform
        if not commit:
            message_kwargs["commit"] = False

        sent_message = await self.send_thread_message(
            **message_kwargs
        )

        return ContactRequestResult(
            contact_request_id=result.contact_request_id,
            thread_id=result.thread_id,
            first_message_id=sent_message.message_id,
            notification_id=sent_message.notification_id,
            specialist_user_id=result.specialist_user_id,
            contact_token=result.contact_token,
            message_masked=sent_message.message_masked,
            detection_types=sent_message.detection_types,
            thread_restricted=sent_message.thread_restricted,
            was_existing=True,
        )

    async def set_contact_request_status(
        self,
        *,
        contact_request_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        action: str,
        decline_reason: str | None = None,
    ) -> ContactRequestStatusResult:
        if action == "accept":
            status = "accepted"
            thread_status = "open"
        elif action == "reject":
            normalized_reason = (decline_reason or "").strip()
            if len(normalized_reason) < 3:
                raise ContactChatError("Decline reason is required.")

            status = "declined"
            thread_status = "closed"
        else:
            raise ContactChatError("Unsupported contact request action.")

        try:
            contact_request, thread = await self.repository.set_contact_request_status(
                contact_request_id=contact_request_id,
                status=status,
                thread_status=thread_status,
                actor_user_id=actor_user_id,
                tenant_id=tenant_id,
                decline_reason=decline_reason,
            )
        except ValueError as exc:
            raise ContactChatError(str(exc)) from exc

        return ContactRequestStatusResult(
            contact_request_id=contact_request.id,
            thread_id=thread.id,
            status=contact_request.status,
            thread_status=thread.status,
        )

    async def request_thread_completion(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        actor_user_id: UUID,
    ) -> ContactThreadCompletionRequestResult:
        try:
            thread, notification = (
                await self.repository.request_thread_completion(
                    tenant_id=tenant_id,
                    thread_id=thread_id,
                    actor_user_id=actor_user_id,
                )
            )
        except ValueError as exc:
            raise ContactChatError(str(exc)) from exc

        return ContactThreadCompletionRequestResult(
            thread_id=thread.id,
            contact_request_id=thread.context_id,
            notification_id=notification.id,
            requested_for_user_id=notification.user_id,
        )

    async def finish_thread(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        actor_user_id: UUID,
        platform: str = "telegram",
    ) -> ContactThreadFinishResult:
        try:
            requested_by_user_id = (
                await self.repository.get_completion_requester_id(
                    tenant_id=tenant_id,
                    thread_id=thread_id,
                    user_id=actor_user_id,
                )
            )

            if requested_by_user_id:
                if str(actor_user_id) == requested_by_user_id:
                    return ContactThreadFinishResult(
                        thread_id=thread_id,
                        action="pending",
                    )

                thread = await self.repository.complete_thread(
                    tenant_id=tenant_id,
                    thread_id=thread_id,
                    actor_user_id=actor_user_id,
                    platform=platform,
                )
                return ContactThreadFinishResult(
                    thread_id=thread.id,
                    action="completed",
                    contact_request_id=thread.context_id,
                )

            thread, notification = (
                await self.repository.request_thread_completion(
                    tenant_id=tenant_id,
                    thread_id=thread_id,
                    actor_user_id=actor_user_id,
                    platform=platform,
                )
            )
            return ContactThreadFinishResult(
                thread_id=thread.id,
                action="requested",
                contact_request_id=thread.context_id,
                requested_for_user_id=notification.user_id,
                requested_for_role=(
                    str(
                        notification.payload[
                            "requested_for_role"
                        ]
                    )
                    if notification.payload.get(
                        "requested_for_role"
                    )
                    else None
                ),
            ) 
        except ContactThreadNotFoundError as exc:
            raise ContactChatThreadNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            raise ContactChatError(
                str(exc)
            ) from exc

    async def list_overdue_completion_requests(
        self,
        *,
        now: datetime | None = None,
        delay_days: int = 7,
        limit: int = 100,
    ) -> list[OverdueCompletionRequest]:
        normalized_delay_days = max(1, int(delay_days))
        current_time = now or datetime.utcnow()
        deadline = current_time - timedelta(
            days=normalized_delay_days,
        )

        candidates = (
            await self.repository
            .list_completion_escalation_candidates(
                limit=limit,
            )
        )

        overdue: list[OverdueCompletionRequest] = []

        for contact_request in candidates:
            metadata = dict(
                contact_request.extra_metadata or {}
            )
            requested_at_raw = metadata.get(
                "completion_requested_at"
            )

            if not requested_at_raw:
                continue

            try:
                requested_at = datetime.fromisoformat(
                    str(requested_at_raw)
                )
            except (TypeError, ValueError):
                continue

            if requested_at > deadline:
                continue

            overdue.append(
                OverdueCompletionRequest(
                    contact_request_id=contact_request.id,
                    tenant_id=contact_request.tenant_id,
                    client_user_id=contact_request.from_user_id,
                    specialist_id=contact_request.specialist_id,
                    requested_at=requested_at,
                )
            )

        return overdue

    async def process_overdue_completion_escalations(
        self,
        *,
        now: datetime | None = None,
        delay_days: int = 7,
        limit: int = 100,
    ) -> CompletionEscalationResult:
        current_time = now or datetime.utcnow()
        normalized_delay_days = max(1, int(delay_days))
        deadline = current_time - timedelta(
            days=normalized_delay_days,
        )

        overdue = await self.list_overdue_completion_requests(
            now=current_time,
            delay_days=normalized_delay_days,
            limit=limit,
        )

        support_repository = SupportRepository(
            self.repository.session
        )

        ticket_ids: list[UUID] = []
        skipped_count = 0

        try:
            for item in overdue:
                contact_request = (
                    await self.repository
                    .get_completion_escalation_candidate_for_update(
                        contact_request_id=(
                            item.contact_request_id
                        ),
                    )
                )

                if contact_request is None:
                    skipped_count += 1
                    continue

                metadata = dict(
                    contact_request.extra_metadata or {}
                )

                if metadata.get(
                    "completion_escalated_ticket_id"
                ):
                    skipped_count += 1
                    continue

                requested_at_raw = metadata.get(
                    "completion_requested_at"
                )
                if not requested_at_raw:
                    skipped_count += 1
                    continue

                try:
                    requested_at = datetime.fromisoformat(
                        str(requested_at_raw)
                    )
                except (TypeError, ValueError):
                    skipped_count += 1
                    continue

                if requested_at > deadline:
                    skipped_count += 1
                    continue

                ticket = (
                    await support_repository
                    .create_system_ticket(
                        tenant_id=contact_request.tenant_id,
                        user_id=contact_request.from_user_id,
                        subject=(
                            "Contact request completion overdue"
                        ),
                        priority="P1",
                        category="request",
                        message_text=(
                            "Completion confirmation was not "
                            "received within 7 days. "
                            "The request was escalated "
                            "automatically."
                        ),
                    )
                )

                await self.repository.mark_completion_escalated(
                    contact_request=contact_request,
                    support_ticket_id=ticket.id,
                    escalated_at=current_time,
                )

                ticket_ids.append(ticket.id)

            await self.repository.session.commit()

        except Exception as exc:
            await self.repository.session.rollback()
            raise ContactChatError(
                "Failed to escalate overdue completion requests."
            ) from exc

        return CompletionEscalationResult(
            processed_count=len(ticket_ids),
            skipped_count=skipped_count,
            support_ticket_ids=tuple(ticket_ids),
        )

    async def set_contact_request_status_by_token(
        self,
        *,
        contact_token: str,
        actor_user_id: UUID,
        tenant_id: UUID,
        action: str,
    ) -> ContactRequestStatusResult:
        normalized_token = (contact_token or "").strip()
        if not normalized_token:
            raise ContactChatError("Contact request token is required.")

        contact_request = await self.repository.get_contact_request_by_token(normalized_token)
        if not contact_request:
            raise ContactChatError("Contact request not found.")

        return await self.set_contact_request_status(
            contact_request_id=contact_request.id,
            actor_user_id=actor_user_id,
            tenant_id=tenant_id,
            action=action,
        )


    async def cancel_contact_request(
        self,
        *,
        contact_request_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ContactRequestStatusResult:
        repository_kwargs = {
            "contact_request_id": contact_request_id,
            "actor_user_id": actor_user_id,
            "tenant_id": tenant_id,
            "platform": platform,
        }
        if (
            not commit
            or self.webhook_publisher is not None
        ):
            repository_kwargs["commit"] = False

        try:
            contact_request, thread = await (
                self.repository
                .cancel_contact_request_by_client(
                    **repository_kwargs
                )
            )

            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "contact_request.updated"
                    ),
                    payload={
                        "contact_request_id": str(
                            contact_request.id
                        ),
                        "thread_id": str(
                            thread.id
                        ),
                        "status": (
                            contact_request.status
                        ),
                        "thread_status": (
                            thread.status
                        ),
                    },
                )
                if commit:
                    await (
                        self.repository.session.commit()
                    )
        except ValueError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatError(
                str(exc)
            ) from exc
        except Exception:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise

        return ContactRequestStatusResult(
            contact_request_id=contact_request.id,
            thread_id=thread.id,
            status=contact_request.status,
            thread_status=thread.status,
        )

    async def cancel_contact_request_by_admin(
        self,
        *,
        contact_request_id: UUID,
        admin_user_id: UUID,
        tenant_id: UUID,
        reason: str,
    ) -> ContactRequestStatusResult:
        normalized_reason = (reason or "").strip()

        if len(normalized_reason) < 3:
            raise ContactChatError(
                "Cancellation reason is required."
            )

        if len(normalized_reason) > 500:
            raise ContactChatError(
                "Cancellation reason is too long."
            )

        try:
            contact_request, thread = (
                await self.repository
                .cancel_contact_request_by_admin(
                    contact_request_id=contact_request_id,
                    admin_user_id=admin_user_id,
                    tenant_id=tenant_id,
                    reason=normalized_reason,
                )
            )

            await self.repository.session.commit()

        except ValueError as exc:
            await self.repository.session.rollback()
            raise ContactChatError(str(exc)) from exc
        except Exception as exc:
            await self.repository.session.rollback()
            raise ContactChatError(
                "Failed to cancel contact request."
            ) from exc

        return ContactRequestStatusResult(
            contact_request_id=contact_request.id,
            thread_id=thread.id,
            status=contact_request.status,
            thread_status=thread.status,
        )

    async def list_client_requests(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
    ) -> list[ContactRequestListItem]:
        rows = await self.repository.list_contact_requests_for_client(
            tenant_id=tenant_id,
            user_id=user_id,
            limit=limit,
            offset=offset,
            language=language,
        )

        return [
            ContactRequestListItem(
                contact_request_id=request.id,
                thread_id=thread_id,
                specialist_name=specialist_name,
                profession_name=profession_name,
                message=request.message,
                status=request.status,
                created_at=request.created_at,
            )
            for request, thread_id, specialist_name, profession_name in rows
        ]

    async def list_specialist_clients_for_cabinet(
        self,
        *,
        tenant_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> list[SpecialistClientListItem]:
        rows = await (
            self.repository
            .list_specialist_clients_for_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
                limit=limit,
                offset=offset,
            )
        )

        return [
            SpecialistClientListItem(
                client_id=row.client_id,
                display_name=(
                    row.display_name
                    or "Client"
                ),
                requests_count=int(
                    row.requests_count or 0
                ),
                first_request_at=(
                    row.first_request_at
                ),
                last_request_at=(
                    row.last_request_at
                ),
                last_request_status=(
                    row.last_request_status
                ),
                latest_thread_id=(
                    row.latest_thread_id
                ),
            )
            for row in rows
        ]

    async def list_specialist_service_orders_for_cabinet(
        self,
        *,
        tenant_id: UUID,
        specialist_user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        language: str = "ru",
        limit: int = 20,
        offset: int = 0,
    ) -> list[ServiceOrderListItem]:
        rows = await (
            self.repository
            .list_service_orders_for_specialist_cabinet(
                tenant_id=tenant_id,
                specialist_user_id=(
                    specialist_user_id
                ),
                specialist_id=specialist_id,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
                language=language,
                limit=limit,
                offset=offset,
            )
        )

        items: list[ServiceOrderListItem] = []

        for (
            order,
            specialist_name,
            profession_name,
            client_name,
        ) in rows:
            metadata = (
                order.extra_metadata or {}
            )
            items.append(
                ServiceOrderListItem(
                    order_id=order.id,
                    thread_id=order.thread_id,
                    contact_request_id=(
                        order.contact_request_id
                    ),
                    specialist_name=(
                        specialist_name
                    ),
                    client_name=client_name,
                    profession_name=(
                        profession_name
                    ),
                    status=order.status,
                    description=order.description,
                    schedule_text=metadata.get(
                        "schedule_text"
                    ),
                    agreed_amount=(
                        float(order.agreed_amount)
                        if order.agreed_amount
                        is not None
                        else None
                    ),
                    currency=order.currency,
                    created_at=order.created_at,
                    is_client=False,
                )
            )

        return items

    async def list_user_service_orders(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        language: str = "ru",
        limit: int = 10,
        offset: int = 0,
        client_only: bool = False,
    ) -> list[ServiceOrderListItem]:
        rows = await self.repository.list_service_orders_for_user(
            tenant_id=tenant_id,
            user_id=user_id,
            language=language,
            limit=limit,
            offset=offset,
            client_only=client_only,
        )

        items: list[ServiceOrderListItem] = []

        for order, specialist_name, profession_name, client_name in rows:
            metadata = order.extra_metadata or {}
            items.append(
                ServiceOrderListItem(
                    order_id=order.id,
                    thread_id=order.thread_id,
                    contact_request_id=order.contact_request_id,
                    specialist_name=specialist_name,
                    client_name=client_name,
                    profession_name=profession_name,
                    status=order.status,
                    description=order.description,
                    schedule_text=metadata.get("schedule_text"),
                    agreed_amount=float(order.agreed_amount)
                    if order.agreed_amount is not None
                    else None,
                    currency=order.currency,
                    created_at=order.created_at,
                    is_client=order.client_user_id == user_id,
                )
            )

        return items

    async def get_client_request_detail(
        self,
        *,
        tenant_id: UUID,
        contact_request_id: UUID,
        user_id: UUID,
        language: str = "ru",
    ) -> ContactRequestDetail:
        row = await self.repository.get_contact_request_detail_for_client(
            tenant_id=tenant_id,
            contact_request_id=contact_request_id,
            user_id=user_id,
            language=language,
        )
        if not row:
            raise ContactChatError("Contact request not found.")

        request, thread_id, specialist_name, profession_name = row

        return ContactRequestDetail(
            contact_request_id=request.id,
            thread_id=thread_id,
            specialist_name=specialist_name,
            profession_name=profession_name,
            message=request.message,
            status=request.status,
            created_at=request.created_at,
        )

    async def get_thread_detail(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
        language: str = "ru",
        tenant_id: UUID | None = None,
    ) -> ContactThreadDetail:
        effective_tenant_id = tenant_id

        if effective_tenant_id is None:
            thread = await (
                self.repository.get_thread_for_user(
                    thread_id=thread_id,
                    user_id=user_id,
                )
            )
            if not thread:
                raise ContactChatError(
                    "Conversation thread not found."
                )
            effective_tenant_id = thread.tenant_id

        row = await self.repository.get_thread_detail_for_user(
            tenant_id=effective_tenant_id,
            thread_id=thread_id,
            user_id=user_id,
            language=language,
        )
        if not row:
            raise ContactChatError("Conversation thread not found.")

        (
            thread,
            contact_request,
            specialist_name,
            client_name,
            profession_name,
            active_order_id,
            active_order_status,
            active_order_created_by,
            cabinet_label,
            messages,
        ) = row

        translation_settings = await (
            TranslationRepository(
                self.repository.session
            ).get_language_settings(user_id)
        )
        translation_mode = normalize_translation_mode(
            translation_settings.translation_mode
        )
        target_language = (
            normalize_translation_language(
                translation_settings
                .message_language
            )
        )

        message_items = []

        for message in messages:
            is_sent_by_viewer = (
                message.sender_user_id == user_id
            )
            use_translation = bool(
                not is_sent_by_viewer
                and translation_mode != "off"
                and message.translation_status
                == "translated"
                and message.translated_text
                and message.translated_language
                and (
                    normalize_translation_language(
                        message.translated_language
                    )
                    == target_language
                )
            )

            message_items.append(
                ContactThreadMessageItem(
                    text=(
                        message.translated_text
                        if use_translation
                        else message.original_text
                    ),
                    original_text=message.original_text,
                    is_sent_by_viewer=(
                        is_sent_by_viewer
                    ),
                    is_system=message.is_system,
                    created_at=message.created_at,
                    used_translation=use_translation,
                    attachment=(
                        self._message_attachment(
                            message
                        )
                    ),
                )
            )

        request_text = contact_request.message if contact_request else None
        if contact_request and (getattr(contact_request, "extra_metadata", None) or {}).get(
            "initial_message_type"
        ) == "system":
            request_text = None

        return ContactThreadDetail(
            thread_id=thread.id,
            contact_request_id=contact_request.id if contact_request else None,
            specialist_name=specialist_name,
            client_name=client_name or "Client",
            profession_name=profession_name,
            request_text=request_text or None,
            request_status=contact_request.status if contact_request else None,
            thread_status=thread.status,
            active_order_id=active_order_id,
            active_order_status=active_order_status,
            active_order_created_by=active_order_created_by,
            show_original_button=bool(
                translation_settings
                .show_original_button
                and any(
                    item.used_translation
                    for item in message_items
                )
            ),
            messages=message_items,
            cabinet_label=cabinet_label,
            service_title=thread_service_title(thread),
        )

    async def _require_active_thread_cabinet(self, thread, tenant_id: UUID) -> None:
        cabinet = await SpecialistRepository(self.repository.session).get_professional_cabinet(
            tenant_id=tenant_id, specialist_id=thread.specialist_id,
            professional_cabinet_id=thread.professional_cabinet_id,
        )
        if not cabinet or not cabinet[0].is_active:
            raise ContactChatError("Conversation thread not found.")

    async def get_thread_notification_context(
        self,
        *,
        thread_id: UUID,
        receiver_user_id: UUID,
        language: str = "ru",
        tenant_id: UUID | None = None,
    ) -> ContactThreadNotificationContext:
        if self.repository is None:
            raise ContactChatError(
                "Contact repository is not configured."
            )

        thread = await self.repository.get_thread_for_user(
            thread_id=thread_id,
            user_id=receiver_user_id,
        )
        if not thread or (tenant_id is not None and thread.tenant_id != tenant_id):
            raise ContactChatError("Conversation thread not found.")

        if tenant_id is not None and thread.client_user_id != receiver_user_id:
            await self._require_active_thread_cabinet(thread, tenant_id)

        detail = await self.get_thread_detail(
            thread_id=thread_id,
            user_id=receiver_user_id,
            language=language,
        )

        receiver_role = (
            "client"
            if thread.client_user_id
            == receiver_user_id
            else "specialist"
        )
        sender_role = (
            "specialist"
            if receiver_role == "client"
            else "client"
        )
        sender_name = (
            detail.specialist_name
            if sender_role == "specialist"
            else detail.client_name
        )

        return ContactThreadNotificationContext(
            thread_id=thread.id,
            contact_request_id=(
                detail.contact_request_id
            ),
            specialist_id=(
                thread.specialist_id
            ),
            professional_cabinet_id=(
                thread.professional_cabinet_id
            ),
            receiver_role=receiver_role,
            sender_role=sender_role,
            sender_name=(
                sender_name
                or "User"
            ),
            profession_name=(
                detail.profession_name
            ),
        )

    async def get_thread_detail_for_viewer(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
        participant_role: str,
        language: str = "ru",
        tenant_id: UUID | None = None,
        platform: str = "telegram",
        require_active_cabinet: bool = False,
    ) -> ContactThreadDetail:
        thread = await self.repository.get_thread_for_user(
            thread_id=thread_id,
            user_id=user_id,
        )
        if not thread:
            raise ContactChatError(
                "Conversation thread not found."
            )
        if (
            tenant_id is not None
            and thread.tenant_id != tenant_id
        ):
            raise ContactChatError(
                "Conversation thread not found."
            )

        effective_tenant_id = thread.tenant_id
        if require_active_cabinet and participant_role == "specialist":
            await self._require_active_thread_cabinet(thread, effective_tenant_id)

        if participant_role not in {
            "client",
            "specialist",
        }:
            raise ContactChatError(
                "Unsupported conversation role."
            )

        if (
            participant_role == "client"
            and thread.client_user_id != user_id
        ):
            raise ContactChatError(
                "Conversation thread not found."
            )

        if (
            participant_role == "specialist"
            and thread.client_user_id == user_id
        ):
            raise ContactChatError(
                "Conversation thread not found."
            )

        detail = await self.get_thread_detail(
            tenant_id=effective_tenant_id,
            thread_id=thread_id,
            user_id=user_id,
            language=language,
        )

        try:
            await EventRepository(
                self.repository.session
            ).create_event(
                event_type="dialog_opened",
                tenant_id=effective_tenant_id,
                user_id=user_id,
                entity_type="conversation_thread",
                entity_id=thread_id,
                payload={
                    "role": participant_role,
                    "thread_status": (
                        detail.thread_status
                    ),
                    "request_status": (
                        detail.request_status
                    ),
                    "professional_cabinet_id": str(
                        thread.professional_cabinet_id
                    ),
                },
                platform=platform,
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise

        return detail

    async def send_thread_message(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        sender_user_id: UUID,
        text: str,
        original_language: str | None = None,
        attachment: dict | None = None,
        platform: str = "telegram",
        commit: bool = True,
        telegram_message_id: UUID | None = None,
    ) -> ContactThreadMessageResult:
        normalized_attachment = (
            self._validate_chat_attachment(attachment)
        )
        normalized_text = (text or "").strip()

        if normalized_text:
            normalized_text = self._validate_thread_message(
                normalized_text
            )
        elif normalized_attachment:
            normalized_text = (
                normalized_attachment.get("file_name")
                or "📎 Attachment"
            )
        else:
            raise ContactChatError(
                "Message cannot be empty."
            )

        if telegram_message_id is not None:
            if platform != "telegram":
                raise ContactChatError("Invalid Telegram message identity.")
            if await self.repository.telegram_message_already_received(telegram_message_id):
                raise ContactChatMessageReplay("Telegram message was already received.")

        if self.rate_limit_service is not None:
            try:
                thread = await self.repository.get_thread_for_user(
                    thread_id=thread_id,
                    user_id=sender_user_id,
                )
                if (
                    not thread
                    or thread.tenant_id != tenant_id
                ):
                    raise ContactChatThreadNotFoundError(
                        "Conversation thread not found."
                    )

                await self.rate_limit_service.ensure_chat_message_allowed(
                    tenant_id=thread.tenant_id,
                    user_id=sender_user_id,
                )
            except RateLimitError as exc:
                raise ContactChatRateLimitError(
                    str(exc)
                ) from exc

        try:
            message_kwargs = {
                "tenant_id": tenant_id,
                "thread_id": thread_id,
                "sender_user_id": sender_user_id,
                "original_text": normalized_text,
                "original_language": (
                    self._normalize_language(
                        original_language
                    )
                ),
                "message_metadata": (
                    {
                        "attachment": (
                            normalized_attachment
                        ),
                    }
                    if normalized_attachment
                    else None
                ),
                "platform": platform,
            }
            if not commit or telegram_message_id is not None:
                message_kwargs["commit"] = False
            if telegram_message_id is not None:
                message_kwargs["message_id"] = telegram_message_id

            thread, message, notification = (
                await self.repository
                .create_thread_message(
                    **message_kwargs
                )
            )
        except ContactThreadNotFoundError as exc:
            raise ContactChatThreadNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            raise ContactChatError(
                str(exc)
            ) from exc
        detection = ContactDetectionService(ContactDetectionRepository(self.repository.session))
        if telegram_message_id is not None:
            detection_result = await detection.process_message(message.id, commit=False)
            if commit:
                await self.repository.session.commit()
        else:
            detection_result = await detection.process_message(message.id)
        return ContactThreadMessageResult(
            thread_id=thread.id,
            message_id=message.id,
            notification_id=notification.id,
            sender_user_id=message.sender_user_id,
            receiver_user_id=message.receiver_user_id,
            thread_status=thread.status,
            message_masked=detection_result.is_masked,
            detection_types=detection_result.detected_types,
            thread_restricted=detection_result.thread_restricted,
        )
    
    async def mark_thread_read(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        user_id: UUID,
    ) -> int:
        try:
            return await (
                self.repository.mark_thread_read(
                    tenant_id=tenant_id,
                    thread_id=thread_id,
                    user_id=user_id,
                )
            )
        except ValueError as exc:
            raise ContactChatError(
                str(exc)
            ) from exc

    async def mark_thread_message_read(
        self,
        *,
        thread_id: UUID,
        message_id: UUID,
        user_id: UUID,
    ) -> ContactReadReceiptResult:
        try:
            thread, receipt = await self.repository.mark_thread_message_read(
                thread_id=thread_id,
                message_id=message_id,
                user_id=user_id,
            )
        except ValueError as exc:
            raise ContactChatError(str(exc)) from exc

        return ContactReadReceiptResult(
            thread_id=thread.id,
            message_id=receipt.message_id,
            user_id=receipt.user_id,
            receipt_id=receipt.id,
        )

    async def create_service_order_draft_from_thread(
        self,
        *,
        thread_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        description: str | None = None,
        schedule_text: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        agreed_amount: float | None = None,
        currency: str = "EUR",
        platform: str = "telegram",
        commit: bool = True,
        dialog_cabinet: bool = False,
    ) -> ServiceOrderDraftResult:
        try:
            create_kwargs = {
                "thread_id": thread_id,
                "actor_user_id": actor_user_id,
                "tenant_id": tenant_id,
                "description": description,
                "schedule_text": schedule_text,
                "start_at": start_at,
                "end_at": end_at,
                "agreed_amount": agreed_amount,
                "currency": currency,
                "platform": platform,
            }
            if dialog_cabinet:
                create_kwargs["dialog_cabinet"] = True
            if (
                not commit
                or self.webhook_publisher is not None
            ):
                create_kwargs["commit"] = False

            order = await (
                self.repository
                .create_service_order_draft_from_thread(
                    **create_kwargs
                )
            )
            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "service_order.created"
                    ),
                    payload={
                        "service_order_id": str(
                            order.id
                        ),
                        "thread_id": str(
                            order.thread_id
                        ),
                        "contact_request_id": (
                            str(
                                order.contact_request_id
                            )
                            if order.contact_request_id
                            is not None
                            else None
                        ),
                        "status": order.status,
                    },
                )

                if commit:
                    await (
                        self.repository.session.commit()
                    )
        except ContactThreadNotFoundError as exc:
            raise ContactChatOrderNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            raise ContactChatError(str(exc)) from exc

        return ServiceOrderDraftResult(
            order_id=order.id,
            thread_id=order.thread_id,
            contact_request_id=order.contact_request_id,
            status=order.status,
        )

    async def update_service_order_draft(
        self,
        *,
        tenant_id: UUID,
        actor_user_id: UUID,
        order_id: UUID,
        description: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
        agreed_amount: float | None,
        currency: str,
        platform: str = "telegram",
    ) -> ServiceOrderStatusResult:
        try:
            order = await (
                self.repository
                .update_service_order_draft(
                    tenant_id=tenant_id,
                    actor_user_id=actor_user_id,
                    order_id=order_id,
                    description=description,
                    start_at=start_at,
                    end_at=end_at,
                    agreed_amount=agreed_amount,
                    currency=currency,
                    platform=platform,
                )
            )
        except ServiceOrderNotFoundError as exc:
            raise ContactChatOrderNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            raise ContactChatError(
                str(exc)
            ) from exc

        return ServiceOrderStatusResult(
            order_id=order.id,
            thread_id=order.thread_id,
            contact_request_id=(
                order.contact_request_id
            ),
            status=order.status,
        )

    async def confirm_service_order(
        self,
        *,
        order_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
        dialog_cabinet: bool = False,
    ) -> ServiceOrderStatusResult:
        repository_kwargs = {
            "order_id": order_id,
            "actor_user_id": actor_user_id,
            "tenant_id": tenant_id,
            "platform": platform,
        }
        if dialog_cabinet:
            repository_kwargs["dialog_cabinet"] = True
        if (
            not commit
            or self.webhook_publisher is not None
        ):
            repository_kwargs["commit"] = False

        try:
            order = await (
                self.repository.confirm_service_order(
                    **repository_kwargs
                )
            )

            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "service_order.confirmed"
                    ),
                    payload={
                        "service_order_id": str(
                            order.id
                        ),
                        "thread_id": str(
                            order.thread_id
                        ),
                        "contact_request_id": (
                            str(order.contact_request_id)
                            if order.contact_request_id
                            is not None
                            else None
                        ),
                        "status": order.status,
                    },
                )
                if commit:
                    await (
                        self.repository.session.commit()
                    )
        except ServiceOrderNotFoundError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatOrderNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatError(
                str(exc)
            ) from exc
        except Exception:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise

        return ServiceOrderStatusResult(
            order_id=order.id,
            thread_id=order.thread_id,
            contact_request_id=(
                order.contact_request_id
            ),
            status=order.status,
        )

    async def cancel_service_order(
        self,
        *,
        order_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ServiceOrderStatusResult:
        repository_kwargs = {
            "order_id": order_id,
            "actor_user_id": actor_user_id,
            "tenant_id": tenant_id,
            "platform": platform,
        }
        if (
            not commit
            or self.webhook_publisher is not None
        ):
            repository_kwargs["commit"] = False

        try:
            order = await (
                self.repository.cancel_service_order(
                    **repository_kwargs
                )
            )

            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "service_order.cancelled"
                    ),
                    payload={
                        "service_order_id": str(
                            order.id
                        ),
                        "thread_id": str(
                            order.thread_id
                        ),
                        "contact_request_id": (
                            str(order.contact_request_id)
                            if order.contact_request_id
                            is not None
                            else None
                        ),
                        "status": order.status,
                    },
                )
                if commit:
                    await (
                        self.repository.session.commit()
                    )
        except ServiceOrderNotFoundError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatOrderNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatError(
                str(exc)
            ) from exc
        except Exception:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise

        return ServiceOrderStatusResult(
            order_id=order.id,
            thread_id=order.thread_id,
            contact_request_id=(
                order.contact_request_id
            ),
            status=order.status,
        )

    async def complete_service_order(
        self,
        *,
        order_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ServiceOrderStatusResult:
        repository_kwargs = {
            "order_id": order_id,
            "actor_user_id": actor_user_id,
            "tenant_id": tenant_id,
            "platform": platform,
        }
        if (
            not commit
            or self.webhook_publisher is not None
        ):
            repository_kwargs["commit"] = False

        try:
            order = await (
                self.repository.complete_service_order(
                    **repository_kwargs
                )
            )

            if self.webhook_publisher is not None:
                await self.webhook_publisher.publish(
                    tenant_id=tenant_id,
                    event_type=(
                        "service_order.completed"
                    ),
                    payload={
                        "service_order_id": str(
                            order.id
                        ),
                        "thread_id": str(
                            order.thread_id
                        ),
                        "contact_request_id": (
                            str(order.contact_request_id)
                            if order.contact_request_id
                            is not None
                            else None
                        ),
                        "status": order.status,
                    },
                )
                if commit:
                    await (
                        self.repository.session.commit()
                    )
        except ServiceOrderNotFoundError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatOrderNotFoundError(
                str(exc)
            ) from exc
        except ValueError as exc:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise ContactChatError(
                str(exc)
            ) from exc
        except Exception:
            if self.webhook_publisher is not None:
                await self.repository.session.rollback()
            raise

        return ServiceOrderStatusResult(
            order_id=order.id,
            thread_id=order.thread_id,
            contact_request_id=(
                order.contact_request_id
            ),
            status=order.status,
        )

    async def complete_thread(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        actor_user_id: UUID,
        platform: str = "telegram",
    ) -> ContactThreadStatusResult:
        try:
            thread = await self.repository.complete_thread(
                tenant_id=tenant_id,
                thread_id=thread_id,
                actor_user_id=actor_user_id,
                platform=platform,
            )
        except ValueError as exc:
            raise ContactChatError(str(exc)) from exc

        return ContactThreadStatusResult(
            thread_id=thread.id,
            status=thread.status,
        )
    
    async def set_thread_visibility(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
        is_archived: bool | None = None,
        is_hidden: bool | None = None,
    ) -> ContactThreadVisibilityResult:
        if is_archived is None and is_hidden is None:
            raise ContactChatError("No visibility change requested.")

        try:
            thread, participant = await self.repository.set_thread_participant_visibility(
                thread_id=thread_id,
                user_id=user_id,
                is_archived=is_archived,
                is_hidden=is_hidden,
            )
        except ValueError as exc:
            raise ContactChatError(str(exc)) from exc

        return ContactThreadVisibilityResult(
            thread_id=thread.id,
            user_id=participant.user_id,
            is_archived=participant.is_archived,
            is_hidden=participant.is_hidden,
        )
    async def archive_thread_after_review(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
    ) -> ContactThreadVisibilityResult:
        return await self.set_thread_visibility(
            thread_id=thread_id,
            user_id=user_id,
            is_archived=True,
        )
    async def list_client_threads(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        view: str = "active",
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
        search_query: str | None = None,
    ) -> list[ContactThreadListItem]:
        (
            translation_mode,
            message_language,
        ) = await (
            self._get_translation_preview_context(
                user_id=user_id
            )
        )

        rows = await self.repository.list_threads_for_user(
            tenant_id=tenant_id,
            user_id=user_id,
            participant_role="client",
            view=view,
            limit=limit,
            offset=offset,
            language=language,
            translation_mode=translation_mode,
            message_language=message_language,
            search_query=search_query,
        )

        return [
            ContactThreadListItem(
                thread_id=thread.id,
                specialist_name=specialist_name,
                profession_name=profession_name,
                last_message_text=last_message_text,
                last_message_at=last_message_at,
                service_title=thread_service_title(thread),
                unread_count=int(participant.unread_count or 0),
                status=thread.status,
            )
            for (
                thread,
                participant,
                specialist_name,
                profession_name,
                last_message_text,
                last_message_at,
            ) in rows
        ]
    
    async def list_specialist_threads(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        view: str = "active",
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
        search_query: str | None = None,
        professional_cabinet_id: UUID | None = None,
        all_cabinets: bool = False,
    ) -> list[ContactThreadListItem]:
        if professional_cabinet_id is None and not all_cabinets:
            professional_cabinet_id = await (
                self._get_active_specialist_cabinet_id(
                    user_id=user_id,
                )
            )

        if not professional_cabinet_id and not all_cabinets:
            return []

        (
            translation_mode,
            message_language,
        ) = await (
            self._get_translation_preview_context(
                user_id=user_id
            )
        )

        rows = await self.repository.list_threads_for_user(
            tenant_id=tenant_id,
            user_id=user_id,
            participant_role="specialist",
            view=view,
            limit=limit,
            offset=offset,
            language=language,
            translation_mode=translation_mode,
            message_language=message_language,
            search_query=search_query,
            professional_cabinet_id=(
                professional_cabinet_id
            ),
            **({"all_specialist_cabinets": True} if all_cabinets else {}),
        )

        return [
            ContactThreadListItem(
                thread_id=thread.id,
                specialist_name=specialist_name,
                profession_name=profession_name,
                last_message_text=last_message_text,
                last_message_at=last_message_at,
                service_title=thread_service_title(thread),
                unread_count=int(
                    participant.unread_count or 0
                ),
                status=thread.status,
                cabinet_label=cabinet_labels[0] if cabinet_labels else None,
            )
            for (
                thread,
                participant,
                specialist_name,
                profession_name,
                last_message_text,
                last_message_at,
                *cabinet_labels,
            ) in rows
        ]

    async def count_unread_messages(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        participant_role: str,
        all_cabinets: bool = False,
    ) -> int:
        professional_cabinet_id = None

        if participant_role == "specialist" and not all_cabinets:
            professional_cabinet_id = (
                await self
                ._get_active_specialist_cabinet_id(
                    user_id=user_id,
                )
            )

            if not professional_cabinet_id:
                return 0

        return await (
            self.repository
            .count_unread_messages_for_user(
                tenant_id=tenant_id,
                user_id=user_id,
                participant_role=participant_role,
                professional_cabinet_id=(
                    professional_cabinet_id
                ),
                **({"all_specialist_cabinets": True} if all_cabinets and participant_role == "specialist" else {}),
            )
        )
    
    async def record_messages_opened(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        participant_role: str,
        view: str,
        page: int,
        items_count: int | None = None,
        platform: str = "telegram",
    ) -> None:
        payload = {
            "view": view,
            "page": page,
            "participant_role": participant_role,
        }

        if items_count is not None:
            payload["items_count"] = items_count

        try:
            await EventRepository(
                self.repository.session
            ).create_event(
                tenant_id=tenant_id,
                user_id=user_id,
                event_type="messages_opened",
                entity_type="messages",
                payload=payload,
                platform=platform,
            )

            await self.repository.session.commit()

        except Exception:
            await self.repository.session.rollback()
            raise