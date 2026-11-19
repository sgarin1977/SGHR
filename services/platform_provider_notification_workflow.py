"""Verified payment notification workflow with one final commit.

No public endpoint, provider selection, checkout issuance or additional
idempotency principal is introduced. Persistent replay uses payments metadata.
The caller supplies a clean active outer transaction.
"""
# CON_B016_PROVIDER_NOTIFICATION_WORKFLOW_V1
from dataclasses import replace

from sqlalchemy import event

from services.platform_payment_notifications import (
    PaymentNotificationRejected, PaymentNotificationUnavailable,
    exact_text,
)
from services.platform_provider_activation import (
    PlatformProviderActivationService, ProviderActivationOperationError,
    ProviderActivationResult, build_platform_provider_activation_service,
)

GUARD_KEY = "_platform_provider_notification_workflow_guard_v1"


class ProviderNotificationWorkflowError(ProviderActivationOperationError):
    pass


class PlatformProviderNotificationWorkflow:
    def __init__(self, *, session, activation_service):
        if (
            not isinstance(activation_service, PlatformProviderActivationService)
            or activation_service.session is not session
            or not callable(getattr(session, "commit", None))
        ):
            raise ValueError("An explicit shared-session provider service is required.")
        self.session = session
        self.service = activation_service
        self.sync = activation_service.sync
        self.gateway = activation_service.gateway

    def _check(self, transaction, frame, notification=None):
        if (
            frame["commit_attempted"]
            or transaction is None or transaction.is_active is not True
            or self.session.get_transaction() is not transaction
            or self.session.in_transaction() is not True
            or self.session.get_nested_transaction() is not None
            or self.service.session is not self.session
            or self.service.sync is not self.sync
            or self.service.gateway is not self.gateway
            or any(getattr(port, "session", None) is not self.session for port in (
                self.service.payments, self.service.repository, self.service.events,
            ))
            or any(bool(getattr(self.session, name)) for name in (
                "new", "dirty", "deleted",
            ))
        ):
            raise ProviderNotificationWorkflowError(
                "A clean unchanged outer notification transaction is required."
            )
        if notification is not None:
            return self.service._check(transaction, frame, notification)
        return None

    async def handle(
        self, *, provider_code, raw_body, headers, trace_id=None,
    ):
        if self.sync.info.get(GUARD_KEY) is not None:
            raise ProviderNotificationWorkflowError(
                "Nested payment notification workflow is unavailable."
            )
        transaction = self.session.get_transaction()
        frame = {
            "commit_attempted": False,
            "allow_commit": False,
            "commit_events": 0,
        }
        token = object()
        installed = False

        def guard_commit(_session):
            if not frame["allow_commit"] or frame["commit_events"] != 0:
                frame["commit_attempted"] = True
                raise ProviderNotificationWorkflowError(
                    "Only the completed notification workflow may commit."
                )
            frame["commit_events"] += 1

        self.sync.info[GUARD_KEY] = token
        try:
            event.listen(self.sync, "before_commit", guard_commit)
            installed = True
            self._check(transaction, frame)
            if trace_id is not None:
                exact_text(trace_id, 255)

            # Authenticate the original bytes before payment queries or writes.
            notification = await self.gateway.verify(
                provider_code=provider_code,
                raw_body=raw_body,
                headers=headers,
            )
            self._check(transaction, frame, notification)

            with self.session.no_autoflush:
                result = await self.service.process(
                    notification=notification, trace_id=trace_id,
                )
                data = self._check(transaction, frame, notification)
                if (
                    type(result) is not ProviderActivationResult
                    or type(result.replayed) is not bool
                ):
                    raise ProviderNotificationWorkflowError(
                        "Notification activation result type differs."
                    )

                # Check persisted completion at the workflow boundary.
                n = data.notification
                row = await self.service.payments.get_for_notification(
                    payment_id=n.server_payment_id,
                    provider_code=data.provider_code,
                    provider_payment_id=n.provider_payment_id,
                )
                self._check(transaction, frame, notification)
                if row is None:
                    raise ProviderNotificationWorkflowError(
                        "Completed notification payment is unavailable."
                    )
                selected = self.service._match(row, data)
                if selected["status"] != "paid":
                    raise ProviderNotificationWorkflowError(
                        "Notification payment is not completed."
                    )
                await self.service._target(selected)
                self._check(transaction, frame, notification)
                saved = await self.service._read_result(selected)
                self._check(transaction, frame, notification)
                if replace(result, replayed=True) != saved:
                    raise ProviderNotificationWorkflowError(
                        "Activation result differs from its persistent receipt."
                    )

                current = await self.service.payments.get_for_notification(
                    payment_id=n.server_payment_id,
                    provider_code=data.provider_code,
                    provider_payment_id=n.provider_payment_id,
                )
                self._check(transaction, frame, notification)
                if current is None or dict(current) != selected:
                    raise ProviderNotificationWorkflowError(
                        "Payment changed before notification completion."
                    )

                frame["allow_commit"] = True
                await self.session.commit()
                if (
                    self.session.in_transaction()
                    or frame["commit_events"] != 1
                    or frame["commit_attempted"]
                ):
                    raise ProviderNotificationWorkflowError(
                        "Notification transaction did not complete once."
                    )
                return result
        except BaseException as error:
            try:
                if self.session.in_transaction():
                    await self.session.rollback()
            except Exception:
                if not isinstance(error, Exception):
                    raise error
                raise ProviderNotificationWorkflowError(
                    "Payment notification rollback failed."
                ) from None
            if not isinstance(error, Exception) or isinstance(error, (
                PaymentNotificationRejected, PaymentNotificationUnavailable,
                ProviderActivationOperationError,
            )):
                raise
            raise ProviderNotificationWorkflowError(
                "Payment notification workflow failed."
            ) from None
        finally:
            try:
                if installed:
                    event.remove(self.sync, "before_commit", guard_commit)
            finally:
                if self.sync.info.get(GUARD_KEY) is token:
                    self.sync.info.pop(GUARD_KEY)


def build_platform_provider_notification_workflow(
    *, session, gateway, now_provider=None, grace_period_seconds=0,
):
    return PlatformProviderNotificationWorkflow(
        session=session,
        activation_service=build_platform_provider_activation_service(
            session=session, gateway=gateway, now_provider=now_provider,
            grace_period_seconds=grace_period_seconds,
        ),
    )

# CON_B009_ACTIVATION_WINDOW_INTEGRATION_20261118_V1
