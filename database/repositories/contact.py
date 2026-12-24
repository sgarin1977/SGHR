import secrets
from uuid import UUID

from sqlalchemy import BigInteger, and_, case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import UTC, datetime
from database.models import (
    Blacklist,
    ContactRequest,
    ConversationParticipant,
    ConversationThread,
    EventLog,
    ServiceOrder,
    Message,
    MessageReadReceipt,
    Notification,
    Profession,
    ProfessionalCabinet,
    Specialist,
    TranslationJob,
    User,
    UserAccount,
    UserRoleMapping,
)
from database.repositories.admin_scope import (
    AdminScopeRepository,
)
from database.repositories.translation import (
    TranslationRepository,
    normalize_translation_language,
)
from database.repositories.search import (
    PUBLIC_CABINET_MODERATION_STATUSES,
    SpecialistSearchRepository,
)
class ContactThreadNotFoundError(
    ValueError
):
    pass


class ServiceOrderNotFoundError(
    ValueError
):
    pass


def current_order_proposer(order: ServiceOrder) -> UUID:
    value = (getattr(order, "extra_metadata", None) or {}).get("terms_proposed_by")
    if value is not None:
        for participant in (order.client_user_id, order.specialist_user_id):
            if value == str(participant):
                return participant
    return order.created_by


class ContactChatRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _visible_dialog_message():
        return or_(
            Message.is_system.is_(False),
            Message.extra_metadata["message_type"].astext.is_distinct_from("chat_prompt"),
        )

    @staticmethod
    def _last_message_display_expression(
        *,
        user_id: UUID,
        translation_mode: str,
        message_language: str,
    ):
        normalized_mode = (
            translation_mode
            if translation_mode
            in {"off", "standard", "detect"}
            else "standard"
        )
        normalized_language = (
            normalize_translation_language(
                message_language
            )
        )

        if normalized_mode == "off":
            return Message.original_text

        return case(
            (
                and_(
                    Message.receiver_user_id
                    == user_id,
                    Message.translation_status
                    == "translated",
                    Message.translated_text
                    .is_not(None),
                    Message.translated_language
                    == normalized_language,
                ),
                Message.translated_text,
            ),
            else_=Message.original_text,
        )

    async def user_has_contact_admin_access(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
    ) -> bool:
        result = await self.session.execute(
            select(UserRoleMapping.id)
            .where(
                UserRoleMapping.tenant_id == tenant_id,
                UserRoleMapping.user_id == user_id,
                UserRoleMapping.status == "active",
                UserRoleMapping.role.in_(
                    {"admin", "super_admin"}
                ),
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def _create_translation_job_if_needed(
        self,
        *,
        tenant_id: UUID,
        message_id: UUID,
        source_language: str,
        receiver_user_id: UUID,
    ) -> TranslationJob | None:
        message = await self.session.get(
            Message,
            message_id,
        )

        if (
            not message
            or message.tenant_id != tenant_id
            or message.receiver_user_id
            != receiver_user_id
        ):
            return None

        translation_repository = (
            TranslationRepository(
                self.session
            )
        )
        translation_mode = (
            await translation_repository
            .get_translation_mode(
                receiver_user_id
            )
        )
        target_language = (
            await translation_repository
            .get_user_message_language(
                receiver_user_id
            )
        )
        normalized_source_language = (
            normalize_translation_language(
                source_language
            )
        )

        existing_job = (
            await translation_repository
            .get_pending_job_for_message(
                message_id
            )
        )

        if existing_job:
            return existing_job

        translation_not_needed = (
            translation_mode == "off"
            or (
                translation_mode == "standard"
                and normalized_source_language
                == target_language
            )
        )

        if translation_not_needed:
            message.translation_status = (
                "not_needed"
            )
            message.translated_text = None
            message.translated_language = None
            await self.session.flush()
            return None

        message.translation_status = "pending"
        message.translated_text = None
        message.translated_language = None

        translation_job = TranslationJob(
            tenant_id=tenant_id,
            message_id=message_id,
            source_language=(
                normalized_source_language
            ),
            target_language=target_language,
            status="pending",
            retry_count=0,
            max_retries=3,
        )
        self.session.add(translation_job)
        await self.session.flush()

        return translation_job

    async def get_contactable_specialist(
        self,
        *,
        tenant_id: UUID,
        specialist_id: UUID,
    ) -> Specialist | None:
        result = await self.session.execute(
            select(
                Specialist
            )
            .join(
                User,
                User.id == Specialist.user_id,
            )
            .where(
                Specialist.id == specialist_id,
                Specialist.tenant_id == tenant_id,
                Specialist.status
                != "deleted",
                User.tenant_id == tenant_id,
                User.status.notin_(
                    [
                        "blocked",
                        "deleted",
                    ]
                ),
            )
        )

        return result.scalar_one_or_none()

    async def get_approved_professional_cabinet(
        self,
        *,
        tenant_id: UUID,
        specialist_id: UUID,
        requested_profession_id: UUID | None = None,
        professional_cabinet_id: UUID | None = None,
    ) -> ProfessionalCabinet | None:
        query = select(
            ProfessionalCabinet
        ).where(
            ProfessionalCabinet.tenant_id
            == tenant_id,
            ProfessionalCabinet.specialist_id
            == specialist_id,
            ProfessionalCabinet.is_active.is_(
                True
            ),
            ProfessionalCabinet.moderation_status.in_(
                PUBLIC_CABINET_MODERATION_STATUSES
            ),
        )

        if requested_profession_id is not None:
            query = query.where(
                ProfessionalCabinet.profession_id
                == requested_profession_id,
            )
        if professional_cabinet_id is not None:
            query = query.where(ProfessionalCabinet.id == professional_cabinet_id)
        elif requested_profession_id is None:
            specialist = await self.session.get(
                Specialist,
                specialist_id,
            )
            if (
                not specialist
                or specialist.tenant_id != tenant_id
                or not specialist.active_professional_cabinet_id
            ):
                return None

            query = query.where(
                ProfessionalCabinet.id
                == specialist.active_professional_cabinet_id,
            )

        result = await self.session.execute(
            query.limit(1)
        )
        return result.scalar_one_or_none()
    async def get_active_contact_request_for_pair(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
    ) -> ContactRequest | None:
        result = await self.session.execute(
            select(ContactRequest)
            .where(
                ContactRequest.tenant_id == tenant_id,
                ContactRequest.from_user_id == from_user_id,
                ContactRequest.specialist_id == specialist_id,
                ContactRequest.professional_cabinet_id
                == professional_cabinet_id,
                ContactRequest.status.in_(["new", "accepted"]),
            )
            .order_by(ContactRequest.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()
    
    async def count_client_active_requests_by_status(
        self,
        *,
        user_id: UUID,
    ) -> dict[str, int]:
        result = await self.session.execute(
            select(ContactRequest.status, func.count(ContactRequest.id))
            .where(
                ContactRequest.from_user_id == user_id,
                ContactRequest.status.in_(["new", "accepted"]),
            )
            .group_by(ContactRequest.status)
        )

        return {
            status: int(count or 0)
            for status, count in result.all()
        }

    async def count_new_requests_for_specialist(
        self,
        *,
        specialist_id: UUID,
        professional_cabinet_id: UUID | None = None,
    ) -> int:
        conditions = [
            ContactRequest.specialist_id == specialist_id,
            ContactRequest.status == "new",
        ]

        if professional_cabinet_id is not None:
            conditions.append(
                ContactRequest.professional_cabinet_id
                == professional_cabinet_id
            )

        result = await self.session.execute(
            select(func.count(ContactRequest.id)).where(
                *conditions
            )
        )
        return int(result.scalar_one() or 0)

    async def get_completion_requester_id(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        user_id: UUID,
    ) -> str | None:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=user_id,
        )
        if (
            not thread
            or thread.tenant_id != tenant_id
            or thread.context_type
            != "contact_request"
            or not thread.context_id
        ):
            return None

        contact_request = await self.session.get(
            ContactRequest,
            thread.context_id,
        )
        if (
            not contact_request
            or contact_request.tenant_id
            != tenant_id
        ):
            return None

        metadata = dict(
            contact_request.extra_metadata or {}
        )
        requested_by_user_id = metadata.get(
            "completion_requested_by_user_id",
        )

        return (
            str(requested_by_user_id)
            if requested_by_user_id
            else None
        )

    async def request_thread_completion(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        actor_user_id: UUID,
        platform: str = "telegram",
    ) -> tuple[ConversationThread, Notification]:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=actor_user_id,
        )

        if not thread or thread.tenant_id != tenant_id:
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        if (
            thread.context_type != "contact_request"
            or not thread.context_id
        ):
            raise ValueError(
                "Conversation thread is not linked to a contact request."
            )

        specialist = await self.session.get(
            Specialist,
            thread.specialist_id,
        )
        if not specialist:
            raise ContactThreadNotFoundError(
                "Specialist not found."
            )

        if (
            actor_user_id == specialist.user_id
            and (
                not specialist
                .active_professional_cabinet_id
                or specialist
                .active_professional_cabinet_id
                != thread.professional_cabinet_id
            )
        ):
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        participant_user_ids = {
            thread.client_user_id,
            specialist.user_id,
        }
        if actor_user_id not in participant_user_ids:
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        requested_for_user_id = (
            specialist.user_id
            if actor_user_id == thread.client_user_id
            else thread.client_user_id
        )

        requested_for_role = (
            "specialist"
            if actor_user_id == thread.client_user_id
            else "client"
        )

        contact_request = await self.session.get(
            ContactRequest,
            thread.context_id,
        )
        if (
            not contact_request
            or contact_request.tenant_id != tenant_id
        ):
            raise ContactThreadNotFoundError(
                "Contact request not found."
            )

        if contact_request.status not in {"new", "accepted"}:
            raise ValueError(
                "Conversation cannot be completed."
            )

        if thread.status in {
            "closed",
            "completed",
            "restricted",
            "disputed",
        }:
            raise ValueError(
                "Conversation thread completion is not available."
            )

        requested_at = datetime.utcnow()

        metadata = dict(contact_request.extra_metadata or {})
        if metadata.get("completion_requested_at"):
            raise ValueError(
                "Completion has already been requested."
            )

        metadata["completion_requested_at"] = (
            requested_at.isoformat()
        )
        metadata["completion_requested_by_user_id"] = str(
            actor_user_id
        )
        contact_request.extra_metadata = metadata
        contact_request.updated_at = requested_at

        notification = Notification(
            tenant_id=tenant_id,
            user_id=requested_for_user_id,
            notification_type="completion_requested",
            channel=platform,
            payload={
                "thread_id": str(thread.id),
                "contact_request_id": str(contact_request.id),
                "requested_by_user_id": str(actor_user_id),
                "requested_for_role": requested_for_role,
                "requested_at": requested_at.isoformat(),
            },
            status="pending",
        )
        self.session.add(notification)

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type="completion_requested",
                entity_type="contact_request",
                entity_id=contact_request.id,
                payload={
                    "thread_id": str(thread.id),
                    "requested_for_user_id": str(
                        requested_for_user_id
                    ),
                    "requested_at": requested_at.isoformat(),
                },
                platform=platform,
            )
        )

        await self.session.commit()
        return thread, notification

    async def list_completion_escalation_candidates(
        self,
        *,
        limit: int = 100,
    ) -> list[ContactRequest]:
        result = await self.session.execute(
            select(ContactRequest)
            .where(
                ContactRequest.status == "accepted",
                ContactRequest.extra_metadata[
                    "completion_requested_at"
                ].astext.isnot(None),
                ContactRequest.extra_metadata[
                    "completion_escalated_ticket_id"
                ].astext.is_(None),
            )
            .order_by(ContactRequest.updated_at.asc())
            .limit(max(1, min(int(limit), 500)))
        )
        return list(result.scalars().all())

    async def get_completion_escalation_candidate_for_update(
        self,
        *,
        contact_request_id: UUID,
    ) -> ContactRequest | None:
        result = await self.session.execute(
            select(ContactRequest)
            .where(
                ContactRequest.id == contact_request_id,
                ContactRequest.status == "accepted",
            )
            .with_for_update(skip_locked=True)
        )
        return result.scalar_one_or_none()

    async def mark_completion_escalated(
        self,
        *,
        contact_request: ContactRequest,
        support_ticket_id: UUID,
        escalated_at: datetime,
    ) -> None:
        metadata = dict(
            contact_request.extra_metadata or {}
        )

        if metadata.get("completion_escalated_ticket_id"):
            raise ValueError(
                "Completion request is already escalated."
            )

        metadata["completion_escalated_ticket_id"] = str(
            support_ticket_id
        )
        metadata["completion_escalated_at"] = (
            escalated_at.isoformat()
        )

        contact_request.extra_metadata = metadata
        contact_request.updated_at = escalated_at

        self.session.add(
            EventLog(
                tenant_id=contact_request.tenant_id,
                user_id=contact_request.from_user_id,
                event_type="completion_escalated",
                entity_type="contact_request",
                entity_id=contact_request.id,
                platform="system",
                payload={
                    "support_ticket_id": str(
                        support_ticket_id
                    ),
                    "escalated_at": (
                        escalated_at.isoformat()
                    ),
                },
            )
        )

        await self.session.flush()

    async def get_contact_request_by_escalated_ticket_id(
        self,
        *,
        tenant_id: UUID,
        support_ticket_id: UUID,
    ) -> ContactRequest | None:
        result = await self.session.execute(
            select(ContactRequest)
            .where(
                ContactRequest.tenant_id == tenant_id,
                ContactRequest.extra_metadata[
                    "completion_escalated_ticket_id"
                ].astext == str(support_ticket_id),
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def complete_contact_request_by_admin(
        self,
        *,
        contact_request: ContactRequest,
        thread: ConversationThread,
        admin_user_id: UUID,
        reason: str,
        completed_at: datetime,
        platform: str = "telegram",
    ) -> None:
        thread.status = "completed"
        thread.completed_at = completed_at
        thread.updated_at = completed_at

        contact_request.status = "completed"
        contact_request.updated_at = completed_at

        metadata = dict(
            contact_request.extra_metadata or {}
        )
        metadata["completed_at"] = completed_at.isoformat()
        metadata["completed_by_user_id"] = str(
            admin_user_id
        )
        metadata["completion_source"] = "admin_escalation"
        metadata["completion_reason"] = reason
        contact_request.extra_metadata = metadata

        self.session.add_all(
            [
                EventLog(
                    tenant_id=contact_request.tenant_id,
                    user_id=admin_user_id,
                    event_type="thread_completed",
                    entity_type="conversation_thread",
                    entity_id=thread.id,
                    platform=platform,
                    payload={
                        "contact_request_id": str(
                            contact_request.id
                        ),
                        "completion_source": (
                            "admin_escalation"
                        ),
                        "reason": reason,
                    },
                ),
                EventLog(
                    tenant_id=contact_request.tenant_id,
                    user_id=admin_user_id,
                    event_type="request_completed",
                    entity_type="contact_request",
                    entity_id=contact_request.id,
                    platform=platform,
                    payload={
                        "thread_id": str(thread.id),
                        "completion_source": (
                            "admin_escalation"
                        ),
                        "reason": reason,
                    },
                ),
            ]
        )

        await self.session.flush()

    async def get_thread_by_contact_request_id(
        self,
        contact_request_id: UUID,
    ) -> ConversationThread | None:
        result = await self.session.execute(
            select(ConversationThread).where(
                ConversationThread.context_type == "contact_request",
                ConversationThread.context_id == contact_request_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_contact_request_by_token(
        self,
        token: str,
    ) -> ContactRequest | None:
        result = await self.session.execute(
            select(ContactRequest).where(
                ContactRequest.extra_metadata["contact_token"].astext == token,
            )
        )
        return result.scalar_one_or_none()

    async def set_contact_request_status(
        self,
        *,
        contact_request_id: UUID,
        status: str,
        thread_status: str,
        actor_user_id: UUID,
        tenant_id: UUID,
        decline_reason: str | None = None,
        platform: str = "telegram",
    ) -> tuple[ContactRequest, ConversationThread]:
        contact_request = await self.session.get(ContactRequest, contact_request_id)
        if not contact_request:
            raise ValueError("Contact request not found.")
        
        specialist = await self.session.get(Specialist, contact_request.specialist_id)
        if not specialist or specialist.user_id != actor_user_id:
            raise ValueError("Only specialist can change contact request status.")

        if contact_request.status != "new":
            raise ValueError("Contact request is not new.")

        thread = await self.get_thread_by_contact_request_id(contact_request_id)
        if not thread:
            raise ValueError("Conversation thread not found.")

        contact_request.status = status
        thread.status = thread_status
        if status == "declined":
            metadata = dict(contact_request.extra_metadata or {})
            metadata["decline_reason"] = (decline_reason or "").strip()
            metadata["declined_by_user_id"] = str(actor_user_id)
            metadata["declined_at"] = datetime.utcnow().isoformat()
            contact_request.extra_metadata = metadata

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type=f"contact_request_{status}",
                entity_type="contact_request",
                entity_id=contact_request.id,
                platform=platform,
                payload={
                    "thread_id": str(thread.id),
                    "thread_status": thread_status,
                    "decline_reason": (
                        (decline_reason or "").strip()
                        if status == "declined"
                        else None
                    ),
                },
            )
        )

        await self.session.commit()
        return contact_request, thread


    async def cancel_contact_request_by_client(
        self,
        *,
        contact_request_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
    ) -> tuple[ContactRequest, ConversationThread]:
        contact_request = await self.session.get(ContactRequest, contact_request_id)
        if not contact_request or contact_request.tenant_id != tenant_id:
            raise ValueError("Contact request not found.")

        if contact_request.from_user_id != actor_user_id:
            raise ValueError("Only request owner can cancel contact request.")

        if contact_request.status not in {"new", "accepted"}:
            raise ValueError("Contact request cannot be cancelled.")

        thread = await self.get_thread_by_contact_request_id(contact_request_id)
        if not thread:
            raise ValueError("Conversation thread not found.")

        previous_status = contact_request.status
        contact_request.status = "cancelled"
        contact_request.updated_at = datetime.utcnow()

        if thread.status not in {"completed", "closed", "restricted", "disputed"}:
            thread.status = "closed"
            thread.updated_at = datetime.utcnow()

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type="request_cancelled",
                entity_type="contact_request",
                entity_id=contact_request.id,
                platform=platform,
                payload={
                    "thread_id": str(thread.id),
                    "thread_status": thread.status,
                    "previous_status": previous_status,
                    "cancelled_by": "client",
                },
            )
        )

        if commit:
            await self.session.commit()
        return contact_request, thread

    async def cancel_contact_request_by_admin(
        self,
        *,
        contact_request_id: UUID,
        admin_user_id: UUID,
        tenant_id: UUID,
        reason: str,
        platform: str = "telegram",
    ) -> tuple[ContactRequest, ConversationThread]:
        has_access = await self.user_has_contact_admin_access(
            tenant_id=tenant_id,
            user_id=admin_user_id,
        )
        if not has_access:
            raise ValueError("Admin access denied.")

        scope_context = await AdminScopeRepository(
            self.session
        ).get_context(
            admin_user_id=admin_user_id,
            tenant_id=tenant_id,
        )

        result = await self.session.execute(
            select(
                ContactRequest,
                ProfessionalCabinet.country_id,
                User.language_code,
            )
            .select_from(ContactRequest)
            .join(
                ProfessionalCabinet,
                ProfessionalCabinet.id
                == ContactRequest
                .professional_cabinet_id,
            )
            .join(
                Specialist,
                Specialist.id
                == ProfessionalCabinet.specialist_id,
            )
            .join(
                User,
                User.id == Specialist.user_id,
            )
            .where(
                ContactRequest.id
                == contact_request_id,
                ContactRequest.tenant_id
                == tenant_id,
                ProfessionalCabinet.tenant_id
                == tenant_id,
                Specialist.tenant_id == tenant_id,
                User.tenant_id == tenant_id,
                scope_context.sql_predicate(
                    country_column=(
                        ProfessionalCabinet.country_id
                    ),
                    language_column=(
                        User.language_code
                    ),
                ),
            )
            .with_for_update()
        )
        row = result.one_or_none()

        if row:
            (
                contact_request,
                scope_country_id,
                scope_language_code,
            ) = row
        else:
            contact_request = None
            scope_country_id = None
            scope_language_code = None

        if not contact_request:
            raise ValueError("Contact request not found.")

        if contact_request.status not in {
            "new",
            "accepted",
        }:
            raise ValueError(
                "Contact request cannot be cancelled."
            )

        thread = await self.get_thread_by_contact_request_id(
            contact_request.id
        )
        if not thread:
            raise ValueError("Conversation thread not found.")

        cancelled_at = datetime.utcnow()
        previous_status = contact_request.status

        contact_request.status = "cancelled"
        contact_request.updated_at = cancelled_at

        metadata = dict(
            contact_request.extra_metadata or {}
        )
        metadata["cancelled_at"] = cancelled_at.isoformat()
        metadata["cancelled_by_user_id"] = str(
            admin_user_id
        )
        metadata["cancelled_by"] = "admin"
        metadata["cancellation_reason"] = reason
        contact_request.extra_metadata = metadata

        if thread.status not in {
            "completed",
            "closed",
            "restricted",
            "disputed",
        }:
            thread.status = "closed"
            thread.updated_at = cancelled_at

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=admin_user_id,
                event_type="request_cancelled",
                entity_type="contact_request",
                entity_id=contact_request.id,
                platform=platform,
                scope_country_id=scope_country_id,
                scope_language_code=(
                    scope_language_code
                ),
                payload={
                    "thread_id": str(thread.id),
                    "previous_status": previous_status,
                    "cancelled_by": "admin",
                    "reason": reason,
                },
            )
        )

        await self.session.flush()
        return contact_request, thread

    async def create_empty_contact_thread(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID,
        professional_cabinet_id: UUID,
        specialist_user_id: UUID,
        original_language: str,
        platform: str = "telegram",
        service_title_query: str | None = None,
    ) -> tuple[ContactRequest, ConversationThread]:
        topic = {}
        if service_title_query:
            title = await SpecialistSearchRepository(self.session).get_published_service_title(
                tenant_id=tenant_id, specialist_id=specialist_id,
                cabinet_id=professional_cabinet_id, title=service_title_query.strip(),
            )
            if title:
                topic["service_title"] = title.strip()

        contact_token = secrets.token_urlsafe(9)

        contact_request = ContactRequest(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=specialist_id,
            profession_id=profession_id,
            professional_cabinet_id=professional_cabinet_id,
            message="",
            original_language=original_language,
            status="new",
            extra_metadata={
                "contact_token": contact_token,
                "initial_message_type": "none",
            },
        )
        self.session.add(contact_request)
        await self.session.flush()

        thread = ConversationThread(
            tenant_id=tenant_id,
            context_type="contact_request",
            context_id=contact_request.id,
            client_user_id=from_user_id,
            specialist_id=specialist_id,
            professional_cabinet_id=professional_cabinet_id,
            status="open",
            extra_metadata=topic,
        )
        self.session.add(thread)
        await self.session.flush()

        client_participant = ConversationParticipant(
            thread_id=thread.id,
            user_id=from_user_id,
            participant_role="client",
            unread_count=0,
        )
        specialist_participant = ConversationParticipant(
            thread_id=thread.id,
            user_id=specialist_user_id,
            participant_role="specialist",
            unread_count=0,
        )
        self.session.add_all(
            [
                client_participant,
                specialist_participant,
            ]
        )

        self.session.add_all(
            [
                EventLog(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                    event_type="contact_request_created",
                    entity_type="contact_request",
                    entity_id=contact_request.id,
                    platform=platform,
                    payload={
                        "specialist_id": str(specialist_id),
                        "thread_id": str(thread.id),
                        "source": "chat_opened",
                    },
                ),
                EventLog(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                    event_type="thread_created",
                    entity_type="conversation_thread",
                    entity_id=thread.id,
                    platform=platform,
                    payload={
                        "contact_request_id": str(
                            contact_request.id
                        ),
                        "specialist_id": str(specialist_id),
                        "initial_message_type": "none",
                    },
                ),
            ]
        )

        await self.session.commit()

        return contact_request, thread

    async def create_contact_request_with_thread(
        self,
        *,
        tenant_id: UUID,
        from_user_id: UUID,
        specialist_id: UUID,
        profession_id: UUID,
        professional_cabinet_id: UUID,
        specialist_user_id: UUID,
        message: str,
        original_language: str,
        platform: str = "telegram",
        commit: bool = True,
    ) -> tuple[ContactRequest, ConversationThread, Message, Notification]:
        
        contact_token = secrets.token_urlsafe(9)
        contact_request = ContactRequest(
            tenant_id=tenant_id,
            from_user_id=from_user_id,
            specialist_id=specialist_id,
            profession_id=profession_id,
            professional_cabinet_id=professional_cabinet_id,
            message=message,
            original_language=original_language,
            status="new",
            extra_metadata={
                "contact_token": contact_token,
            },
        )
        self.session.add(contact_request)
        await self.session.flush()

        thread = ConversationThread(
            tenant_id=tenant_id,
            context_type="contact_request",
            context_id=contact_request.id,
            client_user_id=from_user_id,
            specialist_id=specialist_id,
            professional_cabinet_id=professional_cabinet_id,
            status="waiting_specialist",
        )
        self.session.add(thread)
        await self.session.flush()

        self.session.add_all(
            [
                ConversationParticipant(
                    thread_id=thread.id,
                    user_id=from_user_id,
                    participant_role="client",
                    unread_count=0,
                ),
                ConversationParticipant(
                    thread_id=thread.id,
                    user_id=specialist_user_id,
                    participant_role="specialist",
                    unread_count=1,
                ),
            ]
        )

        first_message = Message(
            tenant_id=tenant_id,
            thread_id=thread.id,
            sender_user_id=from_user_id,
            receiver_user_id=specialist_user_id,
            original_text=message,
            original_language=original_language,
            translation_status="pending",
            is_system=False,
            is_masked=False,
        )
        self.session.add(first_message)
        await self.session.flush()

        await self._create_translation_job_if_needed(
            tenant_id=tenant_id,
            message_id=first_message.id,
            source_language=original_language,
            receiver_user_id=specialist_user_id,
        )

        notification = Notification(
            tenant_id=tenant_id,
            user_id=specialist_user_id,
            notification_type="contact_request_created",
            channel=platform,
            payload={
                "contact_request_id": str(contact_request.id),
                "thread_id": str(thread.id),
                "message_id": str(first_message.id) if first_message.id else None,
                "specialist_id": str(specialist_id),
                "from_user_id": str(from_user_id),
                "contact_token": contact_token,
            },
            status="pending",
        )
        self.session.add(notification)

        self.session.add_all(
            [
                EventLog(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                    event_type="contact_request_created",
                    entity_type="contact_request",
                    entity_id=contact_request.id,
                    platform=platform,
                    payload={
                        "specialist_id": str(specialist_id),
                        "thread_id": str(thread.id),
                    },
                ),
                EventLog(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                    event_type="request_created",
                    entity_type="contact_request",
                    entity_id=contact_request.id,
                    platform=platform,
                    payload={
                        "specialist_id": str(specialist_id),
                        "thread_id": str(thread.id),
                    },
                ),
                EventLog(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                    event_type="thread_created",
                    entity_type="conversation_thread",
                    entity_id=thread.id,
                    platform=platform,
                    payload={
                        "contact_request_id": str(contact_request.id),
                        "specialist_id": str(specialist_id),
                    },
                ),
                EventLog(
                    tenant_id=tenant_id,
                    user_id=from_user_id,
                    event_type="message_sent",
                    entity_type="message",
                    entity_id=first_message.id,
                    platform=platform,
                    payload={
                        "thread_id": str(thread.id),
                        "receiver_user_id": str(specialist_user_id),
                    },
                ),
            ]
        )

        if commit:
            await self.session.commit()
        return contact_request, thread, first_message, notification

    async def get_thread_for_user(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
        tenant_id: UUID | None = None,
        for_update: bool = False,
    ) -> ConversationThread | None:
        statement = select(ConversationThread).where(
                ConversationThread.id == thread_id,
                (
                    (ConversationThread.client_user_id == user_id)
                    | (
                        ConversationThread.specialist_id.in_(
                            select(Specialist.id).where(Specialist.user_id == user_id)
                        )
                    )
                ),
            )
        if tenant_id is not None:
            statement = statement.where(ConversationThread.tenant_id == tenant_id)
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def _get_conversation_participant(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
    ) -> ConversationParticipant | None:
        result = await self.session.execute(
            select(ConversationParticipant).where(
                ConversationParticipant.thread_id == thread_id,
                ConversationParticipant.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _active_owned_dialog_cabinet(tenant_id: UUID, user_id: UUID):
        return and_(
            ProfessionalCabinet.tenant_id == tenant_id,
            ProfessionalCabinet.specialist_id == Specialist.id,
            ProfessionalCabinet.is_active.is_(True),
            Specialist.tenant_id == tenant_id,
            Specialist.user_id == user_id,
        )

    async def list_threads_for_user(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        participant_role: str,
        view: str = "active",
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
        translation_mode: str = "standard",
        message_language: str = "ru",
        search_query: str | None = None,
        professional_cabinet_id: UUID | None = None,
        all_specialist_cabinets: bool = False,
    ) -> list[tuple]:
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        last_message_display = (
            self._last_message_display_expression(
                user_id=user_id,
                translation_mode=translation_mode,
                message_language=message_language,
            )
        )
        dialog_messages = (
            Message.thread_id == ConversationThread.id,
            self._visible_dialog_message(),
        )
        last_message_text = (
            select(last_message_display)
            .where(*dialog_messages)
            .order_by(
                Message.created_at.desc()
            )
            .limit(1)
            .scalar_subquery()
        )
        last_message_at = (
            select(Message.created_at)
            .where(*dialog_messages)
            .order_by(Message.created_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        counterparty_name = (
            func.coalesce(
                UserAccount.display_name,
                UserAccount.first_name,
                UserAccount.username,
                literal("Client"),
            ).label("counterparty_name")
            if participant_role == "specialist"
            else Specialist.display_name.label(
                "counterparty_name"
            )
        )
        profession_name_expression = func.coalesce(
            localized_profession_name,
            Profession.name_ru,
            Profession.name_en,
            Profession.name_pt,
            Profession.name,
        )
        stmt = (
            select(
                ConversationThread,
                ConversationParticipant,
                counterparty_name,
                profession_name_expression.label(
                    "profession_name",
                ),
                last_message_text.label("last_message_text"),
                last_message_at.label("last_message_at"),
            )
            .join(
                ConversationParticipant,
                ConversationParticipant.thread_id == ConversationThread.id,
            )
            .join(
                Specialist,
                Specialist.id == ConversationThread.specialist_id,
            )
            .outerjoin(
                ContactRequest,
                (ConversationThread.context_type == "contact_request")
                & (ConversationThread.context_id == ContactRequest.id),
            )
            .outerjoin(
                UserAccount,
                (UserAccount.user_id == ContactRequest.from_user_id)
                & (UserAccount.platform == "telegram"),
            )
            .join(
                ProfessionalCabinet,
                ProfessionalCabinet.id
                == ConversationThread.professional_cabinet_id,
            )
            .join(
                Profession,
                Profession.id
                == ProfessionalCabinet.profession_id,
            )
            .where(
                ConversationThread.tenant_id
                == tenant_id,
                ConversationParticipant.user_id
                == user_id,
                ConversationParticipant.participant_role
                == participant_role,
            )
        )
        if all_specialist_cabinets and participant_role == "specialist":
            cabinet_label = func.coalesce(
                func.nullif(func.btrim(ProfessionalCabinet.title), ""), profession_name_expression,
            )
            stmt = stmt.add_columns(cabinet_label.label("cabinet_label")).where(
                self._active_owned_dialog_cabinet(tenant_id, user_id),
            )
        if professional_cabinet_id is not None:
            stmt = stmt.where(
                ConversationThread.professional_cabinet_id
                == professional_cabinet_id
            )
        opened_without_message = func.coalesce(
            ContactRequest.extra_metadata["initial_message_type"].astext, "",
        ).in_(("system", "none"))
        if participant_role == "specialist":
            stmt = stmt.where(or_(~opened_without_message, last_message_at.is_not(None)))

        normalized_search_query = (search_query or "").strip()

        if normalized_search_query:
            search_pattern = f"%{normalized_search_query}%"

            message_matches = (
                select(Message.id)
                .where(
                    *dialog_messages,
                    Message.original_text.ilike(search_pattern),
                )
                .exists()
            )

            stmt = stmt.where(
                or_(
                    counterparty_name.ilike(search_pattern),
                    profession_name_expression.ilike(search_pattern),
                    ConversationThread.extra_metadata["service_title"].astext.ilike(search_pattern),
                    and_(~opened_without_message, ContactRequest.message.ilike(search_pattern)),
                    message_matches,
                )
            )
        messageable_statuses = {
            "open",
            "waiting_client",
            "waiting_specialist",
            "in_discussion",
        }
        waiting_for_current_user_status = (
            "waiting_client"
            if participant_role == "client"
            else "waiting_specialist"
        )

        if view == "new":
            stmt = stmt.where(
                ConversationParticipant.unread_count > 0,
                ConversationParticipant.is_archived.is_(False),
                ConversationParticipant.is_hidden.is_(False),
                ConversationThread.status.in_(messageable_statuses),
            )
        elif view == "completed":
            stmt = stmt.where(
                ConversationParticipant.is_archived.is_(False),
                ConversationParticipant.is_hidden.is_(False),
                ConversationThread.status.in_({"completed", "closed"}),
            )
        elif view == "archive":
            stmt = stmt.where(ConversationParticipant.is_archived.is_(True))
        elif view == "hidden":
            stmt = stmt.where(ConversationParticipant.is_hidden.is_(True))
        else:
            stmt = stmt.where(
                ConversationParticipant.is_archived.is_(False),
                ConversationParticipant.is_hidden.is_(False),
                ConversationThread.status.in_(messageable_statuses),
            )

        stmt = (
            stmt.order_by(
                ConversationParticipant.unread_count.desc(),
                case(
                    (
                        ConversationThread.status
                        == waiting_for_current_user_status,
                        0,
                    ),
                    else_=1,
                ).asc(),
                last_message_at.desc().nullslast(),
                ConversationThread.created_at.desc(),
                ConversationThread.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )

        result = await self.session.execute(stmt)
        return list(result.all())

    async def count_specialist_cabinet_unread(
        self, *, tenant_id: UUID, user_id: UUID, specialist_id: UUID, professional_cabinet_id: UUID,
    ) -> tuple[int, int]:
        unread = ConversationParticipant.unread_count
        current = ProfessionalCabinet.id == professional_cabinet_id
        statement = (
            select(
                func.coalesce(func.sum(case((current, unread), else_=0)), 0),
                func.coalesce(func.sum(case((current, 0), else_=unread)), 0),
            )
            .select_from(ConversationParticipant)
            .join(ConversationThread, ConversationThread.id == ConversationParticipant.thread_id)
            .join(ProfessionalCabinet, ProfessionalCabinet.id == ConversationThread.professional_cabinet_id)
            .where(
                ConversationThread.tenant_id == tenant_id,
                ProfessionalCabinet.tenant_id == tenant_id,
                ProfessionalCabinet.specialist_id == specialist_id,
                ProfessionalCabinet.is_active.is_(True),
                ConversationParticipant.user_id == user_id,
                ConversationParticipant.participant_role == "specialist",
                ConversationParticipant.is_archived.is_(False),
                ConversationParticipant.is_hidden.is_(False),
            )
        )
        own, other = (await self.session.execute(statement)).one()
        return int(own), int(other)

    async def count_unread_messages_for_user(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        participant_role: str,
        professional_cabinet_id: UUID | None = None,
        all_specialist_cabinets: bool = False,
    ) -> int:
        stmt = (
            select(
                func.coalesce(
                    func.sum(
                        ConversationParticipant.unread_count
                    ),
                    0,
                )
            )
            .join(
                ConversationThread,
                ConversationThread.id
                == ConversationParticipant.thread_id,
            )
            .where(
                ConversationThread.tenant_id
                == tenant_id,
                ConversationParticipant.user_id
                == user_id,
                ConversationParticipant.participant_role
                == participant_role,
                ConversationParticipant.is_archived.is_(
                    False
                ),
                ConversationParticipant.is_hidden.is_(
                    False
                ),
            )
        )

        if all_specialist_cabinets and participant_role == "specialist":
            stmt = (
                stmt.join(Specialist, Specialist.id == ConversationThread.specialist_id)
                .join(ProfessionalCabinet, ProfessionalCabinet.id == ConversationThread.professional_cabinet_id)
                .where(self._active_owned_dialog_cabinet(tenant_id, user_id))
            )
        if professional_cabinet_id is not None:
            stmt = stmt.where(
                ConversationThread.professional_cabinet_id
                == professional_cabinet_id
            )

        result = await self.session.execute(stmt)
        return int(result.scalar_one() or 0)

    async def list_contact_requests_for_client(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
    ) -> list[tuple]:
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        result = await self.session.execute(
            select(
                ContactRequest,
                ConversationThread.id.label("thread_id"),
                Specialist.display_name,
                func.coalesce(
                    localized_profession_name,
                    Profession.name_ru,
                    Profession.name_en,
                    Profession.name_pt,
                    Profession.name,
                ).label("profession_name"),
            )
            .join(Specialist, Specialist.id == ContactRequest.specialist_id)
            .outerjoin(
                ConversationThread,
                (ConversationThread.context_type == "contact_request")
                & (ConversationThread.context_id == ContactRequest.id),
            )
            .outerjoin(
                ProfessionalCabinet,
                ProfessionalCabinet.id
                == ContactRequest.professional_cabinet_id,
            )
            .outerjoin(
                Profession,
                Profession.id
                == ProfessionalCabinet.profession_id,
            )
            .where(
                ContactRequest.tenant_id
                == tenant_id,
                ContactRequest.from_user_id
                == user_id,
            )
            .order_by(ContactRequest.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.all())

    async def count_active_service_orders_for_specialist_cabinet(
        self,
        *,
        tenant_id: UUID,
        specialist_user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
    ) -> int:
        return await self.session.scalar(
            select(func.count(ServiceOrder.id)).where(
                ServiceOrder.tenant_id == tenant_id,
                ServiceOrder.specialist_user_id == specialist_user_id,
                ServiceOrder.specialist_id == specialist_id,
                ServiceOrder.professional_cabinet_id == professional_cabinet_id,
                ServiceOrder.status.in_({"draft", "confirmed"}),
            )
        )

    async def list_service_orders_for_specialist_cabinet(
        self,
        *,
        tenant_id: UUID,
        specialist_user_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        limit: int = 20,
        offset: int = 0,
        language: str = "ru",
    ) -> list[tuple]:
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        result = await self.session.execute(
            select(
                ServiceOrder,
                Specialist.display_name.label(
                    "specialist_name"
                ),
                func.coalesce(
                    localized_profession_name,
                    Profession.name_ru,
                    Profession.name_en,
                    Profession.name_pt,
                    Profession.name,
                ).label("profession_name"),
                func.coalesce(
                    UserAccount.display_name,
                    UserAccount.first_name,
                    UserAccount.username,
                    literal("Client"),
                ).label("client_name"),
            )
            .join(
                Specialist,
                Specialist.id
                == ServiceOrder.specialist_id,
            )
            .outerjoin(
                Profession,
                Profession.id
                == ServiceOrder.profession_id,
            )
            .outerjoin(
                UserAccount,
                (
                    UserAccount.user_id
                    == ServiceOrder.client_user_id
                )
                & (
                    UserAccount.platform
                    == "telegram"
                ),
            )
            .where(
                ServiceOrder.tenant_id
                == tenant_id,
                ServiceOrder.specialist_user_id
                == specialist_user_id,
                ServiceOrder.specialist_id
                == specialist_id,
                ServiceOrder
                .professional_cabinet_id
                == professional_cabinet_id,
            )
            .order_by(
                ServiceOrder.created_at.desc(),
                ServiceOrder.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )

        return list(result.all())

    @staticmethod
    def _select_labeled_service_orders(language: str):
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        return (
            select(
                ServiceOrder,
                Specialist.display_name.label("specialist_name"),
                func.coalesce(
                    localized_profession_name,
                    Profession.name_ru,
                    Profession.name_en,
                    Profession.name_pt,
                    Profession.name,
                ).label("profession_name"),
                func.coalesce(
                    UserAccount.display_name,
                    UserAccount.first_name,
                    UserAccount.username,
                    literal("Client"),
                ).label("client_name"),
            )
            .join(Specialist, Specialist.id == ServiceOrder.specialist_id)
            .outerjoin(Profession, Profession.id == ServiceOrder.profession_id)
            .outerjoin(
                UserAccount,
                (UserAccount.user_id == ServiceOrder.client_user_id)
                & (UserAccount.platform == "telegram"),
            )
        )

    async def list_service_orders_for_user(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        limit: int = 10,
        offset: int = 0,
        language: str = "ru",
        client_only: bool = False,
    ) -> list[tuple]:
        participant = ServiceOrder.client_user_id == user_id
        if not client_only:
            participant = participant | (ServiceOrder.specialist_user_id == user_id)

        result = await self.session.execute(
            self._select_labeled_service_orders(language)
            .where(
                ServiceOrder.tenant_id == tenant_id,
                participant,
            )
            .order_by(ServiceOrder.created_at.desc(), ServiceOrder.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.all())

    async def list_service_order_agreement_events(self, *, tenant_id: UUID, order_id: UUID) -> list[tuple]:
        result = await self.session.execute(
            select(EventLog.event_type, EventLog.user_id, EventLog.created_at)
            .where(
                EventLog.tenant_id == tenant_id,
                EventLog.entity_type == "service_order",
                EventLog.entity_id == order_id,
                EventLog.event_type.in_({
                    "service_order_created", "service_order_updated", "service_order_reproposed",
                    "service_order_confirmed",
                }),
            )
            .order_by(EventLog.created_at.desc(), EventLog.id.desc())
            .limit(8)
        )
        return list(reversed(result.all()))

    async def get_linked_service_order(
        self, *, tenant_id: UUID, user_id: UUID, order_id: UUID, language: str, roles: set[str],
    ) -> tuple | None:
        allowed_participants = []
        if "client" in roles:
            allowed_participants.append(ServiceOrder.client_user_id == user_id)
        if "specialist" in roles:
            active_cabinet = select(ProfessionalCabinet.id).where(
                ProfessionalCabinet.id == ServiceOrder.professional_cabinet_id,
                ProfessionalCabinet.tenant_id == tenant_id,
                ProfessionalCabinet.specialist_id == ServiceOrder.specialist_id,
                ProfessionalCabinet.is_active.is_(True),
            ).exists()
            allowed_participants.append(and_(
                ServiceOrder.specialist_user_id == user_id,
                Specialist.user_id == user_id,
                Specialist.tenant_id == tenant_id,
                active_cabinet,
            ))
        if not allowed_participants:
            return None
        result = await self.session.execute(
            self._select_labeled_service_orders(language)
            .where(
                ServiceOrder.id == order_id,
                ServiceOrder.tenant_id == tenant_id,
                or_(*allowed_participants),
                select(User.id).where(User.id == user_id, User.tenant_id == tenant_id, User.status == "active").exists(),
            )
            .order_by(UserAccount.id)
            .limit(1)
        )
        return result.first()

    async def list_specialist_clients_for_cabinet(
        self,
        *,
        tenant_id: UUID,
        specialist_id: UUID,
        professional_cabinet_id: UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> list[tuple]:
        client_rows = (
            select(
                ContactRequest.from_user_id.label(
                    "client_id"
                ),
                func.count(ContactRequest.id)
                .over(
                    partition_by=(
                        ContactRequest.from_user_id
                    )
                )
                .label("requests_count"),
                func.min(ContactRequest.created_at)
                .over(
                    partition_by=(
                        ContactRequest.from_user_id
                    )
                )
                .label("first_request_at"),
                ContactRequest.created_at.label(
                    "last_request_at"
                ),
                ContactRequest.status.label(
                    "last_request_status"
                ),
                ConversationThread.id.label(
                    "latest_thread_id"
                ),
                func.row_number()
                .over(
                    partition_by=(
                        ContactRequest.from_user_id
                    ),
                    order_by=(
                        ContactRequest.created_at.desc(),
                        ContactRequest.id.desc(),
                    ),
                )
                .label("client_row_number"),
            )
            .outerjoin(
                ConversationThread,
                (
                    ConversationThread.context_type
                    == "contact_request"
                )
                & (
                    ConversationThread.context_id
                    == ContactRequest.id
                )
                & (
                    ConversationThread.tenant_id
                    == tenant_id
                )
                & (
                    ConversationThread.specialist_id
                    == specialist_id
                )
                & (
                    ConversationThread
                    .professional_cabinet_id
                    == professional_cabinet_id
                ),
            )
            .where(
                ContactRequest.tenant_id == tenant_id,
                ContactRequest.specialist_id
                == specialist_id,
                ContactRequest
                .professional_cabinet_id
                == professional_cabinet_id,
            )
            .subquery()
        )

        client_names = (
            select(
                UserAccount.user_id.label(
                    "client_id"
                ),
                func.coalesce(
                    func.max(
                        UserAccount.display_name
                    ),
                    func.max(
                        UserAccount.first_name
                    ),
                    func.max(
                        UserAccount.username
                    ),
                    literal("Client"),
                ).label("display_name"),
            )
            .group_by(UserAccount.user_id)
            .subquery()
        )

        result = await self.session.execute(
            select(
                client_rows.c.client_id,
                client_names.c.display_name,
                client_rows.c.requests_count,
                client_rows.c.first_request_at,
                client_rows.c.last_request_at,
                client_rows.c.last_request_status,
                client_rows.c.latest_thread_id,
            )
            .outerjoin(
                client_names,
                client_names.c.client_id
                == client_rows.c.client_id,
            )
            .where(
                client_rows.c.client_row_number
                == 1
            )
            .order_by(
                client_rows.c.last_request_at.desc(),
                client_rows.c.client_id,
            )
            .limit(limit)
            .offset(offset)
        )

        return list(result.all())

    async def list_contact_requests_for_specialist(
        self,
        *,
        specialist_id: UUID,
        status: str = "new",
        limit: int = 5,
        offset: int = 0,
        language: str = "ru",
    ) -> list[tuple]:
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        result = await self.session.execute(
            select(
                ContactRequest,
                ConversationThread.id.label("thread_id"),
                User.id.label("client_user_id"),
                UserAccount.display_name,
                UserAccount.first_name,
                UserAccount.username,
                func.coalesce(
                    localized_profession_name,
                    Profession.name_ru,
                    Profession.name_en,
                    Profession.name_pt,
                    Profession.name,
                ).label("profession_name"),
            )
            .join(User, User.id == ContactRequest.from_user_id)
            .outerjoin(
                UserAccount,
                (UserAccount.user_id == User.id)
                & (UserAccount.platform == "telegram"),
            )
            .join(Specialist, Specialist.id == ContactRequest.specialist_id)
            .outerjoin(
                ConversationThread,
                (ConversationThread.context_type == "contact_request")
                & (ConversationThread.context_id == ContactRequest.id),
            )
            .outerjoin(
                ProfessionalCabinet,
                ProfessionalCabinet.id
                == ContactRequest.professional_cabinet_id,
            )
            .outerjoin(
                Profession,
                Profession.id
                == ProfessionalCabinet.profession_id,
            )
            .where(
                ContactRequest.specialist_id == specialist_id,
                ContactRequest.status == status,
            )
            .order_by(ContactRequest.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.all())

    async def get_contact_request_detail_for_client(
        self,
        *,
        tenant_id: UUID,
        contact_request_id: UUID,
        user_id: UUID,
        language: str = "ru",
    ) -> tuple | None:
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        result = await self.session.execute(
            select(
                ContactRequest,
                ConversationThread.id.label("thread_id"),
                Specialist.display_name,
                func.coalesce(
                    localized_profession_name,
                    Profession.name_ru,
                    Profession.name_en,
                    Profession.name_pt,
                    Profession.name,
                ).label("profession_name"),
            )
            .join(Specialist, Specialist.id == ContactRequest.specialist_id)
            .outerjoin(
                ConversationThread,
                (ConversationThread.context_type == "contact_request")
                & (ConversationThread.context_id == ContactRequest.id),
            )
            .outerjoin(
                ProfessionalCabinet,
                ProfessionalCabinet.id
                == ContactRequest.professional_cabinet_id,
            )
            .outerjoin(
                Profession,
                Profession.id
                == ProfessionalCabinet.profession_id,
            )
            .where(
                ContactRequest.id
                == contact_request_id,
                ContactRequest.tenant_id
                == tenant_id,
                ContactRequest.from_user_id
                == user_id,
            )
        )
        return result.one_or_none()

    async def get_thread_detail_for_user(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        user_id: UUID,
        language: str = "ru",
        messages_limit: int | None = None,
    ) -> tuple | None:
        localized_profession_name = {
            "ru": Profession.name_ru,
            "en": Profession.name_en,
            "pt": Profession.name_pt,
            "uk": Profession.name_uk,
            "pl": Profession.name_pl,
            "de": Profession.name_de,
            "nl": Profession.name_nl,
        }.get(
            language,
            Profession.name_ru,
        )

        result = await self.session.execute(
            select(
                ConversationThread,
                ContactRequest,
                Specialist.display_name,
                func.coalesce(
                    UserAccount.display_name,
                    UserAccount.first_name,
                    UserAccount.username,
                    literal("Client"),
                ).label("client_name"),
                func.coalesce(
                    localized_profession_name,
                    Profession.name_ru,
                    Profession.name_en,
                    Profession.name_pt,
                    Profession.name,
                ).label("profession_name"),
                ServiceOrder.id.label("active_order_id"),
                ServiceOrder.status.label("active_order_status"),
                ServiceOrder.created_by.label("active_order_created_by"),
                func.nullif(func.btrim(ProfessionalCabinet.title), "").label("cabinet_label"),
            )
            .join(ContactRequest, ContactRequest.id == ConversationThread.context_id)
            .join(Specialist, Specialist.id == ConversationThread.specialist_id)
            .outerjoin(
                ProfessionalCabinet,
                (ProfessionalCabinet.id == ConversationThread.professional_cabinet_id)
                & (ProfessionalCabinet.tenant_id == ConversationThread.tenant_id),
            )
            .outerjoin(
                UserAccount,
                (UserAccount.user_id == ContactRequest.from_user_id)
                & (UserAccount.platform == "telegram"),
            )
            .outerjoin(Profession, Profession.id == ContactRequest.profession_id)
            .outerjoin(
                ServiceOrder,
                (ServiceOrder.thread_id == ConversationThread.id)
                & (ServiceOrder.status.in_({"draft", "confirmed", "completed"})),
            )
            .where(
                ConversationThread.tenant_id == tenant_id,
                ConversationThread.id == thread_id,
                ConversationThread.context_type == "contact_request",
                (
                    (ConversationThread.client_user_id == user_id)
                    | (
                        ConversationThread.specialist_id.in_(
                            select(Specialist.id).where(Specialist.user_id == user_id)
                        )
                    )
                ),
            )
        )
        detail = result.one_or_none()
        if not detail:
            return None

        messages_query = (
            select(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.thread_id == thread_id,
                self._visible_dialog_message(),
            )
            .order_by(Message.created_at.desc())
        )

        if messages_limit is not None:
            messages_query = messages_query.limit(
                max(1, int(messages_limit))
            )

        messages_result = await self.session.execute(
            messages_query
        )
        messages = list(
            reversed(messages_result.scalars().all())
        )

        return (*detail, messages)

    async def _is_user_blacklisted_or_blocked(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
    ) -> bool:
        user = await self.session.get(User, user_id)
        if not user or user.status in {"blocked", "deleted"}:
            return True

        result = await self.session.execute(
            select(Blacklist.id).where(
                Blacklist.tenant_id == tenant_id,
                Blacklist.user_id == user_id,
                Blacklist.status == "active",
            )
        )
        return result.scalar_one_or_none() is not None

    async def telegram_message_already_received(self, message_id: UUID) -> bool:
        key = int.from_bytes(message_id.bytes[:8], "big", signed=True)
        await self.session.execute(select(func.pg_advisory_xact_lock(literal(key, type_=BigInteger))))
        result = await self.session.execute(select(Message.id).where(Message.id == message_id))
        return result.scalar_one_or_none() is not None

    async def create_thread_message(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        sender_user_id: UUID,
        original_text: str,
        original_language: str,
        message_metadata: dict | None = None,
        platform: str = "telegram",
        commit: bool = True,
        message_id: UUID | None = None,
    ) -> tuple[ConversationThread, Message, Notification]:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=sender_user_id,
        )
        if (
            not thread
            or thread.tenant_id != tenant_id
        ):
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        if thread.status not in {"open", "waiting_client", "waiting_specialist", "in_discussion"}:
            raise ValueError("Conversation thread is not open for messages.")
        if await self._is_user_blacklisted_or_blocked(
            tenant_id=thread.tenant_id,
            user_id=sender_user_id,
        ):
            raise ValueError("Conversation thread is read-only for blacklisted users.")

        specialist = await self.session.get(Specialist, thread.specialist_id)
        if not specialist:
            raise ContactThreadNotFoundError(
                "Specialist not found."
            )

        if sender_user_id == thread.client_user_id:
            receiver_user_id = specialist.user_id

        elif sender_user_id == specialist.user_id:
            cabinet_query = self._select_active_dialog_cabinet(
                tenant_id=tenant_id,
                specialist_id=specialist.id,
                cabinet_id=thread.professional_cabinet_id,
            )
            active_cabinet = await self.session.scalar(
                cabinet_query.with_for_update(read=True, of=ProfessionalCabinet)
            )
            if active_cabinet is None:
                raise ContactThreadNotFoundError("Conversation thread not found.")
            receiver_user_id = thread.client_user_id

        else:
            raise ContactThreadNotFoundError(
                "User is not a thread participant."
            )
        if await self._is_user_blacklisted_or_blocked(
            tenant_id=thread.tenant_id,
            user_id=receiver_user_id,
        ):
            raise ValueError("Conversation thread is read-only for blacklisted users.")


        message = Message(
            **({"id": message_id} if message_id is not None else {}),
            tenant_id=thread.tenant_id,
            thread_id=thread.id,
            sender_user_id=sender_user_id,
            receiver_user_id=receiver_user_id,
            original_text=original_text,
            original_language=original_language,
            translation_status="pending",
            is_system=False,
            is_masked=False,
            extra_metadata=dict(message_metadata or {}),
        )
        self.session.add(message)
        await self.session.flush()

        sender_participant = await self._get_conversation_participant(
            thread_id=thread.id,
            user_id=sender_user_id,
        )
        receiver_participant = await self._get_conversation_participant(
            thread_id=thread.id,
            user_id=receiver_user_id,
        )

        if sender_participant:
            sender_participant.unread_count = 0
            sender_participant.last_read_message_id = message.id
            sender_participant.last_read_at = datetime.utcnow()
            sender_participant.updated_at = datetime.utcnow()

        if receiver_participant:
            receiver_participant.unread_count += 1

            receiver_participant.is_archived = False
            receiver_participant.archived_at = None

            receiver_participant.is_hidden = False
            receiver_participant.hidden_at = None

            receiver_participant.updated_at = datetime.utcnow()

        await self._create_translation_job_if_needed(
            tenant_id=thread.tenant_id,
            message_id=message.id,
            source_language=original_language,
            receiver_user_id=receiver_user_id,
        )


        notification = Notification(
            tenant_id=thread.tenant_id,
            user_id=receiver_user_id,
            notification_type="message_received",
            channel=platform,
            payload={
                "thread_id": str(thread.id),
                "message_id": str(message.id),
                "sender_user_id": str(sender_user_id),
            },
            status="pending",
        )
        self.session.add(notification)

        thread.status = "in_discussion"

        self.session.add(
            EventLog(
                tenant_id=thread.tenant_id,
                user_id=sender_user_id,
                event_type="message_sent",
                entity_type="message",
                entity_id=message.id,
                platform=platform,
                payload={
                    "thread_id": str(thread.id),
                    "receiver_user_id": str(receiver_user_id),
                },
            )
        )

        if commit:
            await self.session.commit()
        return thread, message, notification

    async def mark_thread_read(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        user_id: UUID,
    ) -> int:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=user_id,
        )

        if (
            not thread
            or thread.tenant_id != tenant_id
        ):
            raise ValueError(
                "Conversation thread not found."
            )

        messages_result = (
            await self.session.execute(
                select(Message)
                .where(
                    Message.tenant_id
                    == tenant_id,
                    Message.thread_id
                    == thread.id,
                    Message.receiver_user_id
                    == user_id,
                )
                .order_by(
                    Message.created_at.asc(),
                    Message.id.asc(),
                )
            )
        )
        received_messages = list(
            messages_result.scalars().all()
        )

        existing_message_ids: set[UUID] = set()

        if received_messages:
            receipt_result = (
                await self.session.execute(
                    select(
                        MessageReadReceipt.message_id
                    ).where(
                        MessageReadReceipt.user_id
                        == user_id,
                        MessageReadReceipt.message_id.in_(
                            [
                                message.id
                                for message
                                in received_messages
                            ]
                        ),
                    )
                )
            )
            existing_message_ids = set(
                receipt_result.scalars().all()
            )

        new_receipts = 0

        for message in received_messages:
            if (
                message.id
                in existing_message_ids
            ):
                continue

            self.session.add(
                MessageReadReceipt(
                    message_id=message.id,
                    user_id=user_id,
                )
            )
            new_receipts += 1

        participant = await (
            self._get_conversation_participant(
                thread_id=thread.id,
                user_id=user_id,
            )
        )

        if participant:
            participant.unread_count = 0
            participant.last_read_at = (
                datetime.utcnow()
            )
            participant.updated_at = (
                datetime.utcnow()
            )

            if received_messages:
                participant.last_read_message_id = (
                    received_messages[-1].id
                )

        await self.session.commit()

        return new_receipts

    async def mark_thread_message_read(
        self,
        *,
        thread_id: UUID,
        message_id: UUID,
        user_id: UUID,
    ) -> tuple[ConversationThread, MessageReadReceipt]:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=user_id,
        )
        if not thread:
            raise ValueError("Conversation thread not found.")

        message = await self.session.get(Message, message_id)
        if not message or message.thread_id != thread.id:
            raise ValueError("Message not found in conversation thread.")

        if message.receiver_user_id != user_id:
            raise ValueError("Only message receiver can mark it as read.")

        existing_result = await self.session.execute(
            select(MessageReadReceipt).where(
                MessageReadReceipt.message_id == message_id,
                MessageReadReceipt.user_id == user_id,
            )
        )
        existing_receipt = existing_result.scalar_one_or_none()
        if existing_receipt:
            return thread, existing_receipt

        receipt = MessageReadReceipt(
            message_id=message_id,
            user_id=user_id,
        )
        self.session.add(receipt)

        participant = await self._get_conversation_participant(
            thread_id=thread.id,
            user_id=user_id,
        )
        if participant:
            participant.unread_count = 0
            participant.last_read_message_id = message.id
            participant.last_read_at = datetime.utcnow()
            participant.updated_at = datetime.utcnow()

        await self.session.commit()

        return thread, receipt

    async def set_thread_participant_visibility(
        self,
        *,
        thread_id: UUID,
        user_id: UUID,
        is_archived: bool | None = None,
        is_hidden: bool | None = None,
        platform: str = "telegram",
    ) -> tuple[ConversationThread, ConversationParticipant]:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=user_id,
        )
        if not thread:
            raise ValueError("Conversation thread not found.")

        participant = await self._get_conversation_participant(
            thread_id=thread.id,
            user_id=user_id,
        )
        if not participant:
            raise ValueError("Conversation participant not found.")

        now = datetime.utcnow()

        if is_archived is not None:
            participant.is_archived = is_archived
            participant.archived_at = now if is_archived else None

        if is_hidden is not None:
            participant.is_hidden = is_hidden
            participant.hidden_at = now if is_hidden else None

        participant.updated_at = now

        events = [
            EventLog(
                tenant_id=thread.tenant_id,
                user_id=user_id,
                event_type="thread_visibility_changed",
                entity_type="conversation_thread",
                entity_id=thread.id,
                platform=platform,
                payload={
                    "is_archived": participant.is_archived,
                    "is_hidden": participant.is_hidden,
                },
            )
        ]

        if is_archived is True:
            events.append(
                EventLog(
                    tenant_id=thread.tenant_id,
                    user_id=user_id,
                    event_type="dialog_archived",
                    entity_type="conversation_thread",
                    entity_id=thread.id,
                    platform=platform,
                    payload={
                        "is_archived": participant.is_archived,
                        "is_hidden": participant.is_hidden,
                    },
                )
            )

        self.session.add_all(events)
        await self.session.commit()
        return thread, participant

    async def get_service_order_for_update(
        self,
        *,
        tenant_id: UUID,
        actor_user_id: UUID,
        order_id: UUID,
    ) -> ServiceOrder | None:
        result = await self.session.execute(
            select(ServiceOrder)
            .where(
                ServiceOrder.id == order_id,
                ServiceOrder.tenant_id == tenant_id,
                (
                    ServiceOrder.client_user_id
                    == actor_user_id
                )
                | (
                    ServiceOrder.specialist_user_id
                    == actor_user_id
                ),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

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
        repropose: bool = False,
        keep_schedule: bool = False,
        schedule_text: str | None = None,
        commit: bool = True,
    ) -> ServiceOrder:
        order = await self.get_service_order_for_update(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            order_id=order_id,
        )
        if order is None:
            raise ServiceOrderNotFoundError(
                "Service order not found."
            )

        allowed = {"draft", "confirmed"} if repropose else {"draft"}
        if order.status not in allowed:
            raise ValueError(
                "Only draft order can be updated."
            )

        if (start_at is None) != (end_at is None):
            raise ValueError(
                "Order start and end must be "
                "provided together."
            )

        if start_at is not None and end_at is not None:
            if (
                start_at.tzinfo is None
                or start_at.utcoffset() is None
                or end_at.tzinfo is None
                or end_at.utcoffset() is None
            ):
                raise ValueError(
                    "Order interval must be "
                    "timezone-aware."
                )

            if end_at <= start_at:
                raise ValueError(
                    "Order end must be after start."
                )

        if (
            agreed_amount is not None
            and agreed_amount < 0
        ):
            raise ValueError(
                "Order amount cannot be negative."
            )

        normalized_currency = (
            currency or ""
        ).strip().upper()
        if (
            len(normalized_currency) != 3
            or not normalized_currency.isalpha()
        ):
            raise ValueError(
                "Order currency is invalid."
            )

        updated_at = datetime.now(UTC)

        order.description = (
            (description or "").strip() or None
        )
        metadata = {**(getattr(order, "extra_metadata", None) or {}), "terms_proposed_by": str(actor_user_id)}
        if not keep_schedule:
            order.start_at = start_at
            order.end_at = end_at
            if repropose:
                order.scheduled_at = None
                order.due_date = None
                metadata["schedule_text"] = schedule_text
        if repropose:
            order.status = "draft"
            order.confirmed_by = None
            order.confirmed_at = None
        order.extra_metadata = metadata
        order.agreed_amount = agreed_amount
        order.currency = normalized_currency
        order.updated_at = updated_at

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type="service_order_reproposed" if repropose else "service_order_updated",
                entity_type="service_order",
                entity_id=order.id,
                platform=platform,
                payload={
                    "thread_id": str(order.thread_id),
                    "contact_request_id": (
                        str(order.contact_request_id)
                        if order.contact_request_id
                        else None
                    ),
                    "status": order.status,
                },
            )
        )

        if commit:
            await self.session.commit()
        return order

    async def find_open_service_order(self, *, tenant_id: UUID, contact_request_id: UUID) -> ServiceOrder | None:
        result = await self.session.execute(select(ServiceOrder).where(
            ServiceOrder.tenant_id == tenant_id,
            ServiceOrder.contact_request_id == contact_request_id,
            ServiceOrder.status.in_({"draft", "confirmed"}),
        ))
        return result.scalar_one_or_none()

    @staticmethod
    def _select_active_dialog_cabinet(*, tenant_id: UUID, specialist_id: UUID, cabinet_id: UUID):
        return select(ProfessionalCabinet.id).where(
            ProfessionalCabinet.id == cabinet_id,
            ProfessionalCabinet.tenant_id == tenant_id,
            ProfessionalCabinet.specialist_id == specialist_id,
            ProfessionalCabinet.is_active.is_(True),
        )

    async def require_order_cabinet(
        self, *, tenant_id: UUID, specialist: Specialist | None, cabinet_id: UUID, dialog_cabinet: bool,
    ) -> None:
        if specialist is not None:
            if dialog_cabinet:
                active = await self.session.scalar(self._select_active_dialog_cabinet(
                    tenant_id=tenant_id, specialist_id=specialist.id, cabinet_id=cabinet_id,
                ))
                if active is not None:
                    return
            elif specialist.active_professional_cabinet_id == cabinet_id:
                return
        raise ValueError("Service order belongs to another professional cabinet.")

    async def get_order_dialog_participants(
        self, *, tenant_id: UUID, thread_id: UUID, user_id: UUID, for_update: bool = False,
    ) -> tuple[ConversationThread, Specialist]:
        thread = await self.get_thread_for_user(
            thread_id=thread_id, user_id=user_id, tenant_id=tenant_id, for_update=for_update,
        )
        if not thread or thread.tenant_id != tenant_id or thread.context_type != "contact_request" or not thread.context_id:
            raise ContactThreadNotFoundError("Conversation thread not found.")
        specialist = await self.session.get(Specialist, thread.specialist_id)
        if specialist is None or specialist.tenant_id != tenant_id or user_id not in {thread.client_user_id, specialist.user_id}:
            raise ContactThreadNotFoundError("Conversation thread not found.")
        if thread.status not in {"open", "waiting_client", "waiting_specialist", "in_discussion"}:
            raise ValueError("Conversation thread is not open for order agreement.")
        await self.require_order_cabinet(
            tenant_id=tenant_id, specialist=specialist, cabinet_id=thread.professional_cabinet_id, dialog_cabinet=True,
        )
        for participant in (thread.client_user_id, specialist.user_id):
            if await self._is_user_blacklisted_or_blocked(tenant_id=tenant_id, user_id=participant):
                raise ValueError("Conversation thread is read-only for blacklisted users.")
        return thread, specialist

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
    ) -> ServiceOrder:
        if (start_at is None) != (end_at is None):
            raise ValueError(
                "Order start and end must be "
                "provided together."
            )

        if start_at is not None and end_at is not None:
            if (
                start_at.tzinfo is None
                or start_at.utcoffset() is None
                or end_at.tzinfo is None
                or end_at.utcoffset() is None
            ):
                raise ValueError(
                    "Order interval must be "
                    "timezone-aware."
                )

            if end_at <= start_at:
                raise ValueError(
                    "Order end must be after start."
                )

        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=actor_user_id,
            tenant_id=tenant_id,
            for_update=True,
        )
        if not thread or thread.tenant_id != tenant_id:
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        if thread.context_type != "contact_request" or not thread.context_id:
            raise ValueError("Conversation thread is not linked to a contact request.")

        if thread.status not in {
            "open",
            "waiting_client",
            "waiting_specialist",
            "in_discussion",
        }:
            raise ValueError("Conversation thread is not open for order creation.")

        contact_request = await self.session.get(ContactRequest, thread.context_id)
        if not contact_request:
            raise ValueError("Contact request not found.")

        specialist = await self.session.get(Specialist, thread.specialist_id)
        if not specialist:
            raise ValueError("Specialist not found.")
        if actor_user_id == specialist.user_id:
            await self.require_order_cabinet(
                tenant_id=tenant_id, specialist=specialist, cabinet_id=thread.professional_cabinet_id,
                dialog_cabinet=dialog_cabinet,
            )
        existing_order = await self.find_open_service_order(
            tenant_id=tenant_id, contact_request_id=contact_request.id,
        )
        if existing_order:
            return existing_order

        order = ServiceOrder(
            tenant_id=tenant_id,
            thread_id=thread.id,
            contact_request_id=contact_request.id,
            client_user_id=thread.client_user_id,
            specialist_user_id=specialist.user_id,
            specialist_id=thread.specialist_id,
            profession_id=contact_request.profession_id,
            professional_cabinet_id=thread.professional_cabinet_id,
            status="draft",
            description=(
                description
                or contact_request.message
                or ""
            ).strip() or None,
            start_at=start_at,
            end_at=end_at,
            agreed_amount=agreed_amount,
            currency=currency,
            created_by=actor_user_id,
            extra_metadata={
                "source": "dialog",
                "schedule_text": schedule_text,
            },
        )

        self.session.add(order)
        await self.session.flush()

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type="service_order_created",
                entity_type="service_order",
                entity_id=order.id,
                platform=platform,
                payload={
                    "thread_id": str(thread.id),
                    "contact_request_id": str(contact_request.id),
                    "status": order.status,
                    "source": "dialog",
                },
            )
        )

        if commit:
            await self.session.commit()
        return order

    async def confirm_service_order(
        self,
        *,
        order_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
        dialog_cabinet: bool = False,
    ) -> ServiceOrder:
        order = await self.get_service_order_for_update(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            order_id=order_id,
        )
        if order is None:
            raise ServiceOrderNotFoundError(
                "Service order not found."
            )

        if order.status != "draft":
            raise ValueError("Only draft order can be confirmed.")

        if actor_user_id == current_order_proposer(order):
            raise ValueError("Order must be confirmed by the other side.")

        if actor_user_id not in {
            order.client_user_id,
            order.specialist_user_id,
        }:
            raise ValueError("Only order participants can confirm the order.")
        if actor_user_id == order.specialist_user_id:
            specialist = await self.session.get(
                Specialist,
                order.specialist_id,
            )
            await self.require_order_cabinet(
                tenant_id=tenant_id, specialist=specialist, cabinet_id=order.professional_cabinet_id,
                dialog_cabinet=dialog_cabinet,
            )
        confirmed_at = datetime.now(UTC)
        order.status = "confirmed"
        order.confirmed_by = actor_user_id
        order.confirmed_at = confirmed_at
        order.updated_at = confirmed_at

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type="service_order_confirmed",
                entity_type="service_order",
                entity_id=order.id,
                platform=platform,
                payload={
                    "thread_id": str(order.thread_id),
                    "contact_request_id": (
                        str(order.contact_request_id)
                        if order.contact_request_id
                        else None
                    ),
                    "status": order.status,
                },
            )
        )

        if commit:
            await self.session.commit()
        return order

    async def cancel_service_order(
        self,
        *,
        order_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ServiceOrder:
        order = await self.get_service_order_for_update(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            order_id=order_id,
        )
        if order is None:
            raise ServiceOrderNotFoundError(
                "Service order not found."
            )

        if order.status not in {
            "draft",
            "confirmed",
        }:
            raise ValueError(
                "Only draft or confirmed order "
                "can be cancelled."
            )

        cancelled_at = datetime.now(UTC)
        order.status = "cancelled"
        order.cancelled_by = actor_user_id
        order.cancelled_at = cancelled_at
        order.updated_at = cancelled_at

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type=(
                    "service_order_cancelled"
                ),
                entity_type="service_order",
                entity_id=order.id,
                platform=platform,
                payload={
                    "thread_id": str(order.thread_id),
                    "contact_request_id": (
                        str(order.contact_request_id)
                        if order.contact_request_id
                        else None
                    ),
                    "status": order.status,
                },
            )
        )

        if commit:
            await self.session.commit()
        return order

    async def complete_service_order(
        self,
        *,
        order_id: UUID,
        actor_user_id: UUID,
        tenant_id: UUID,
        platform: str = "telegram",
        commit: bool = True,
    ) -> ServiceOrder:
        order = await self.get_service_order_for_update(
                       tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            order_id=order_id,
        )
        if order is None:
            raise ServiceOrderNotFoundError(
                "Service order not found."
            )

        if order.status != "confirmed":
            raise ValueError("Only confirmed order can be completed.")

        if actor_user_id not in {
            order.client_user_id,
            order.specialist_user_id,
        }:
            raise ValueError("Only order participants can complete the order.")
        if actor_user_id == order.specialist_user_id:
            specialist = await self.session.get(
                Specialist,
                order.specialist_id,
            )
            if (
                not specialist
                or not specialist
                .active_professional_cabinet_id
                or specialist
                .active_professional_cabinet_id
                != order.professional_cabinet_id
            ):
                raise ValueError(
                    "Service order belongs to another "
                    "professional cabinet."
                )
        completed_at = datetime.now(UTC)
        order.status = "completed"
        order.completed_by = actor_user_id
        order.completed_at = completed_at
        order.updated_at = completed_at

        self.session.add(
            EventLog(
                tenant_id=tenant_id,
                user_id=actor_user_id,
                event_type="service_order_completed",
                entity_type="service_order",
                entity_id=order.id,
                platform=platform,
                payload={
                    "thread_id": str(order.thread_id),
                    "contact_request_id": (
                        str(order.contact_request_id)
                        if order.contact_request_id
                        else None
                    ),
                    "status": order.status,
                },
            )
        )

        if commit:
            await self.session.commit()
        return order

    async def complete_thread(
        self,
        *,
        tenant_id: UUID,
        thread_id: UUID,
        actor_user_id: UUID,
        platform: str = "telegram",
    ) -> ConversationThread:
        thread = await self.get_thread_for_user(
            thread_id=thread_id,
            user_id=actor_user_id,
        )
        if (
            not thread
            or thread.tenant_id != tenant_id
        ):
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        specialist = await self.session.get(
            Specialist,
            thread.specialist_id,
        )
        if not specialist:
            raise ContactThreadNotFoundError(
                "Specialist not found."
            )
        if (
            actor_user_id == specialist.user_id
            and (
                not specialist
                .active_professional_cabinet_id
                or specialist
                .active_professional_cabinet_id
                != thread.professional_cabinet_id
            )
        ):
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )
        participant_user_ids = {
            thread.client_user_id,
            specialist.user_id,
        }
        if actor_user_id not in participant_user_ids:
            raise ContactThreadNotFoundError(
                "Conversation thread not found."
            )

        if (
            thread.context_type != "contact_request"
            or not thread.context_id
        ):
            raise ValueError(
                "Conversation thread is not linked to a contact request."
            )

        contact_request = await self.session.get(
            ContactRequest,
            thread.context_id,
        )
        if (
            not contact_request
            or contact_request.tenant_id
            != tenant_id
        ):
            raise ContactThreadNotFoundError(
                "Contact request not found."
            )

        if contact_request.status not in {"new", "accepted"}:
            raise ValueError(
                "Conversation cannot be completed."
            )

        metadata = dict(
            contact_request.extra_metadata or {}
        )
        requested_by_user_id = metadata.get(
            "completion_requested_by_user_id",
        )
        if not requested_by_user_id:
            raise ValueError(
                "Completion has not been requested."
            )

        if str(actor_user_id) == str(requested_by_user_id):
            raise ValueError(
                "The other participant must confirm completion."
            )

        if thread.status in {
            "closed",
            "completed",
            "restricted",
            "disputed",
        }:
            raise ValueError(
                "Conversation thread cannot be completed."
            )

        completed_at = datetime.now(UTC)

        thread.status = "completed"
        thread.completed_at = completed_at
        thread.updated_at = completed_at

        contact_request.status = "completed"
        contact_request.updated_at = completed_at

        metadata["completed_at"] = completed_at.isoformat()
        metadata["completed_by_user_id"] = str(actor_user_id)
        completion_source = (
            "client"
            if actor_user_id == thread.client_user_id
            else "specialist"
        )
        metadata["completion_source"] = completion_source
        contact_request.extra_metadata = metadata

        self.session.add_all(
            [
                EventLog(
                    tenant_id=thread.tenant_id,
                    user_id=actor_user_id,
                    event_type="thread_completed",
                    entity_type="conversation_thread",
                    entity_id=thread.id,
                    platform=platform,
                    payload={
                        "contact_request_id": str(
                            contact_request.id
                        ),
                    },
                ),
                EventLog(
                    tenant_id=thread.tenant_id,
                    user_id=actor_user_id,
                    event_type="request_completed",
                    entity_type="contact_request",
                    entity_id=contact_request.id,
                    platform=platform,
                    payload={
                        "thread_id": str(thread.id),
                        "completion_source": completion_source,
                    },
                ),
            ]
        )

        await self.session.commit()
        return thread
    
    async def mark_message_read(
        self,
        *,
        message_id: UUID,
        user_id: UUID,
    ) -> MessageReadReceipt:
        receipt = MessageReadReceipt(
            message_id=message_id,
            user_id=user_id,
        )
        self.session.add(receipt)
        await self.session.commit()
        return receipt