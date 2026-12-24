from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import re
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from database.models import ServiceOrder
from database.repositories.contact import ContactChatRepository, ContactThreadNotFoundError, current_order_proposer
from database.repositories.user import UserRepository
from database.repositories.webhooks import WebhookRepository
from services.contact_chat import ContactChatError, ContactChatService
from services.user_settings import UserSettingsService
from services.webhooks import WebhookEventPublisher


class TelegramOrderTermsChanged(ContactChatError):
    pass


@dataclass(frozen=True)
class TelegramOrderTerms:
    description: str
    amount: Decimal
    currency: str
    schedule_text: str | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None

    def __post_init__(self):
        description = self.description.strip()
        currency = self.currency.strip().upper()
        schedule = (self.schedule_text or "").strip()
        if not description or len(description) > 1000 or len(schedule) > 250:
            raise ValueError("Invalid order description or schedule.")
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("Invalid order currency.")
        if (
            not self.amount.is_finite() or self.amount < 0
            or self.amount > Decimal("9999999999.99")
            or self.amount != self.amount.quantize(Decimal("0.01"))
        ):
            raise ValueError("Invalid order amount.")
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "schedule_text", schedule or None)


def order_terms_revision(order: ServiceOrder) -> str:
    updated = order.updated_at.isoformat()
    return sha256(f"{order.id.hex}:{updated}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class TelegramOrderAction:
    order_id: UUID
    thread_id: UUID
    other_user_id: UUID
    status: str
    changed: bool


class TelegramDialogOrdersService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repository = ContactChatRepository(session)
        self.user_repository = UserRepository(session)
        self.settings = UserSettingsService(session)
        self.chats = ContactChatService(
            self.repository,
            webhook_publisher=WebhookEventPublisher(repository=WebhookRepository(session)),
        )

    async def _participants(self, actor, thread_id: UUID, *, for_update: bool = False):
        try:
            thread, specialist = await self.repository.get_order_dialog_participants(
                tenant_id=actor.tenant_id, thread_id=thread_id, user_id=actor.user_id, for_update=for_update,
            )
        except (ContactThreadNotFoundError, ValueError) as error:
            raise ContactChatError(str(error)) from error
        role = "client" if thread.client_user_id == actor.user_id else "specialist"
        roles = await self.user_repository.list_active_roles(actor.user_id, tenant_id=actor.tenant_id)
        if role not in roles:
            raise ContactChatError("Conversation role is not available.")
        other_user = specialist.user_id if role == "client" else thread.client_user_id
        return thread, specialist, other_user

    async def open_form(self, *, platform_user_id: int, thread_id: UUID) -> tuple[str, UUID | None]:
        actor = await self.settings.get_context(platform_user_id=platform_user_id)
        thread, _, _ = await self._participants(actor, thread_id)
        order = await self.repository.find_open_service_order(
            tenant_id=actor.tenant_id, contact_request_id=thread.context_id,
        )
        return actor.interface_language, order.id if order else None

    async def propose(
        self, *, platform_user_id: int, thread_id: UUID, terms: TelegramOrderTerms,
    ) -> TelegramOrderAction:
        actor = await self.settings.get_context(platform_user_id=platform_user_id)
        thread, _, other_user = await self._participants(actor, thread_id, for_update=True)
        existing = await self.repository.find_open_service_order(
            tenant_id=actor.tenant_id, contact_request_id=thread.context_id,
        )
        if existing:
            return TelegramOrderAction(existing.id, existing.thread_id, other_user, existing.status, changed=False)
        result = await self.chats.create_service_order_draft_from_thread(
            thread_id=thread_id, actor_user_id=actor.user_id, tenant_id=actor.tenant_id,
            description=terms.description, schedule_text=terms.schedule_text, start_at=terms.start_at,
            end_at=terms.end_at, agreed_amount=terms.amount, currency=terms.currency,
            commit=False, dialog_cabinet=True,
        )
        await self.session.commit()
        return TelegramOrderAction(result.order_id, result.thread_id, other_user, result.status, changed=True)

    async def _locked_order(self, actor, order_id: UUID) -> tuple[ServiceOrder, UUID]:
        order = await self.repository.get_service_order_for_update(
            tenant_id=actor.tenant_id, actor_user_id=actor.user_id, order_id=order_id,
        )
        if order is None:
            raise ContactChatError("Service order not found.")
        thread, specialist, other_user = await self._participants(actor, order.thread_id)
        if (
            thread.professional_cabinet_id != order.professional_cabinet_id
            or thread.context_id != order.contact_request_id
            or thread.client_user_id != order.client_user_id
            or specialist.user_id != order.specialist_user_id
        ):
            raise ContactChatError("Service order not found.")
        return order, other_user

    async def revise(
        self, *, platform_user_id: int, order_id: UUID, revision: str,
        terms: TelegramOrderTerms, keep_schedule: bool,
    ) -> TelegramOrderAction:
        actor = await self.settings.get_context(platform_user_id=platform_user_id)
        order, other_user = await self._locked_order(actor, order_id)
        if order.status not in {"draft", "confirmed"}:
            raise TelegramOrderTermsChanged("Order terms changed.")

        old_amount = Decimal(str(order.agreed_amount)) if order.agreed_amount is not None else None
        same_schedule = keep_schedule or (
            (order.extra_metadata or {}).get("schedule_text") == terms.schedule_text
            and order.start_at == terms.start_at and order.end_at == terms.end_at
            and order.scheduled_at is None and order.due_date is None
        )
        same_terms = (
            order.description == terms.description and old_amount == terms.amount
            and order.currency == terms.currency and same_schedule
        )
        if same_terms and (
            revision == order_terms_revision(order) or current_order_proposer(order) == actor.user_id
        ):
            return TelegramOrderAction(order.id, order.thread_id, other_user, order.status, changed=False)
        if revision != order_terms_revision(order):
            raise TelegramOrderTermsChanged("Order terms changed.")

        try:
            updated = await self.repository.update_service_order_draft(
                tenant_id=actor.tenant_id, actor_user_id=actor.user_id, order_id=order_id,
                description=terms.description, start_at=terms.start_at, end_at=terms.end_at,
                agreed_amount=terms.amount, currency=terms.currency, schedule_text=terms.schedule_text,
                repropose=True, keep_schedule=keep_schedule, commit=False,
            )
        except ValueError as error:
            raise ContactChatError(str(error)) from error
        await self.session.commit()
        return TelegramOrderAction(updated.id, updated.thread_id, other_user, updated.status, changed=True)

    async def confirm(
        self, *, platform_user_id: int, order_id: UUID, revision: str,
    ) -> TelegramOrderAction:
        actor = await self.settings.get_context(platform_user_id=platform_user_id)
        order, other_user = await self._locked_order(actor, order_id)
        if actor.user_id == current_order_proposer(order):
            raise ContactChatError("Order must be confirmed by the other side.")
        if order.status == "confirmed" and order.confirmed_by == actor.user_id:
            return TelegramOrderAction(order.id, order.thread_id, other_user, order.status, changed=False)
        if order.status != "draft" or revision != order_terms_revision(order):
            raise TelegramOrderTermsChanged("Order terms changed.")
        result = await self.chats.confirm_service_order(
            order_id=order_id, actor_user_id=actor.user_id, tenant_id=actor.tenant_id,
            commit=False, dialog_cabinet=True,
        )
        await self.session.commit()
        return TelegramOrderAction(result.order_id, result.thread_id, other_user, result.status, changed=True)
