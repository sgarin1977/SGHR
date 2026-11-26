"""Telegram screens for vacancy applications and private messages."""
from uuid import NAMESPACE_URL, UUID, uuid5

from api.telegram_auth import TelegramAuthenticationError
from handlers.marketplace_jobs import job_api, job_button, selectable, step_update
from services.construction.construction_api_client import ConstructionApiClientError
from ui.texts import t
from utils.telegram_cleanup import split_telegram_text


HOME = "job_app_home"
LIST = "job_app_list"
CARD = "job_app_card"
CHAT = "job_app_chat"
APPLY_REVIEW = "job_app_apply_review"
PENDING = "job_app_pending"


def routes_screen(form, action):
    return (
        form["step"].startswith("job_app_")
        or (form["step"] == "home" and action == "job-applications")
        or (form["step"] == "job_detail" and action == "job-apply")
    )


def change_screen(form, action):
    step = form["step"]
    if step == "home" and action == "job-applications":
        return step_update(form, HOME)
    if step == "job_detail" and action == "job-apply" and form["job_item"].get("id"):
        return step_update(form, APPLY_REVIEW, vacancy_to_apply=form["job_item"]["id"], job_apply_notice=None)
    if step == HOME:
        roles = {"job-app-sent": "applicant", "job-app-incoming": "employer"}
        if action in roles:
            return step_update(form, LIST, app_role=roles[action], pages=[None])
    if step == LIST:
        selected = selectable(form.get("app_choices", []), action, "job-app-open-")
        if selected is not None:
            return step_update(form, CARD, application_id=selected)
        if action == "next" and form["next"] is not None:
            return step_update(form, LIST, pages=[*form["pages"], form["next"]])
        if action == "previous" and len(form["pages"]) > 1:
            return step_update(form, LIST, pages=form["pages"][:-1])
    if step == CARD and action == "job-app-chat":
        return step_update(form, CHAT, app_before_id=None, app_chat_ready=False)
    if step == CHAT:
        if action == "job-app-refresh":
            return step_update(form, CHAT, app_before_id=None)
        if action == "job-app-older" and form.get("app_older_id") is not None:
            return step_update(form, CHAT, app_before_id=form["app_older_id"])
    if action == "retry" and step in (LIST, CARD, CHAT):
        return form
    if action == "back":
        previous = {
            HOME: "home", LIST: HOME, CARD: LIST, CHAT: CARD,
            APPLY_REVIEW: "job_detail", PENDING: HOME,
        }.get(step)
        if previous is not None:
            return step_update(form, previous, app_notice=None)
    return None


def decision_action(form, action):
    if form["step"] != CARD or not form.get("app_can_decide"):
        return None
    return {"job-app-accept": "accepted", "job-app-decline": "declined"}.get(action)


async def submit_application(form, *, app, bot, event_update):
    try:
        item = await job_api(
            app=app, bot=bot, event_update=event_update, method="submit_job_application",
            vacancy_id=UUID(form["vacancy_to_apply"]),
        )
    except ConstructionApiClientError as error:
        notice = "jobs_app_own_vacancy" if error.status_code == 422 else "jobs_app_action_unconfirmed"
        return step_update(form, "job_detail", job_apply_notice=notice)
    except TelegramAuthenticationError:
        return step_update(form, "job_detail", job_apply_notice="jobs_app_action_unconfirmed")
    return step_update(form, CARD, application_id=str(item.id), app_role="applicant", pages=[None])


async def decide_application(form, *, app, bot, event_update, decision):
    notice = None
    try:
        await job_api(
            app=app, bot=bot, event_update=event_update, method="decide_job_application",
            application_id=UUID(form["application_id"]), expected_row_version=form["app_version"],
            decision=decision,
        )
    except (ConstructionApiClientError, TelegramAuthenticationError):
        notice = "jobs_app_action_unconfirmed"
    return step_update(form, CARD, app_notice=notice)


async def send_message(form, *, app, bot, event_update, message, body):
    application_id = UUID(form["application_id"])
    message_id = uuid5(NAMESPACE_URL, f"sghr:jobs:{application_id}:{message.chat.id}:{message.message_id}")
    notice = None
    try:
        await job_api(
            app=app, bot=bot, event_update=event_update, method="send_job_application_message",
            application_id=application_id, message_id=message_id, body=body,
        )
    except (ConstructionApiClientError, TelegramAuthenticationError):
        notice = "rental_booking_send_uncertain"
    return step_update(form, CHAT, app_before_id=None, app_notice=notice)


def application_title(item, language):
    status = t("jobs_app_status_" + item.status, language)
    return f"{item.vacancy_title[:160]}\n{status} · {str(item.id)[:8]}"


async def render_applications(form, *, button, app, bot, event_update):
    lang, step = form["language"], form["step"]
    title = t("jobs_applications", lang)
    if step == HOME:
        return title, [
            job_button(form, button, "jobs_my_applications_btn", "job-app-sent"),
            job_button(form, button, "jobs_app_incoming", "job-app-incoming"),
        ], []
    if step == APPLY_REVIEW:
        return form["job_item"]["title"][:160] + "\n\n" + t("jobs_apply_review", lang), [
            job_button(form, button, "jobs_apply_send", "job-apply-confirm"),
        ], []
    if step == PENDING:
        return title + "\n\n" + t("jobs_app_action_unconfirmed", lang), [], []

    context = {"app": app, "bot": bot, "event_update": event_update}
    form.update(app_can_decide=False, app_older_id=None, app_chat_ready=False)
    notice = form.pop("app_notice", None)
    try:
        if step == LIST:
            role = form["app_role"]
            title = t("jobs_my_applications_btn" if role == "applicant" else "jobs_app_incoming", lang)
            form["app_choices"] = []
            page = await job_api(**context, method="job_applications", role=role, cursor=form["pages"][-1])
            form["app_choices"] = [str(item.id) for item in page.data]
            form["next"] = page.meta.next_cursor
            rows = [
                [button(form, application_title(item, lang).replace("\n", " · ")[:78], f"job-app-open-{index}")]
                for index, item in enumerate(page.data)
            ]
            navigation = []
            if len(form["pages"]) > 1:
                navigation.append(button(form, "←", "previous"))
            if form["next"] is not None:
                navigation.append(button(form, "→", "next"))
            if not page.data:
                title += "\n\n" + t("jobs_app_empty", lang)
            return title, rows + ([navigation] if navigation else []), []

        item = await job_api(**context, method="job_application", application_id=UUID(form["application_id"]))
        title = application_title(item, lang)
        if notice:
            title += "\n\n" + t(notice, lang)
        if step == CARD:
            form["app_version"] = item.row_version
            form["app_can_decide"] = item.viewer_role == "employer" and item.status == "pending"
            rows = [job_button(form, button, "rental_booking_chat", "job-app-chat")]
            if form["app_can_decide"]:
                rows.append([
                    button(form, t("jobs_app_accept", lang), "job-app-accept"),
                    button(form, t("rental_booking_reject", lang), "job-app-decline"),
                ])
            return title, rows, []

        before = form.get("app_before_id")
        page = await job_api(
            **context, method="job_application_messages", application_id=item.id,
            before_id=UUID(before) if before is not None else None,
        )
    except (ConstructionApiClientError, TelegramAuthenticationError):
        return title + "\n\n" + t("rental_load_failed", lang), [
            job_button(form, button, "search_geo_retry", "retry"),
        ], []

    cursor = page.meta.next_before_id
    form["app_older_id"] = str(cursor) if cursor is not None else None
    form["app_chat_ready"] = True
    rows = [job_button(form, button, "rental_booking_refresh", "job-app-refresh")]
    if cursor is not None:
        rows.insert(0, job_button(form, button, "rental_booking_older", "job-app-older"))
    entries = []
    for item_message in page.data:
        label = "contact_chat_you_label" if item_message.sender_role == item.viewer_role else (
            "jobs_app_sender_" + item_message.sender_role
        )
        entries.append(f"{t(label, lang)}\n{item_message.body}")
    if not entries:
        title += "\n\n" + t("rental_booking_chat_empty", lang)
    title += "\n\n" + t("rental_booking_type_message", lang)
    return title, rows, split_telegram_text("\n\n".join(entries), limit=1950)
