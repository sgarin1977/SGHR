"""Vacancy screens using the shared Telegram marketplace place selector."""
import logging
from uuid import UUID

from api.platform_bot_context import make_platform_bot_api_context
from api.telegram_auth import TelegramAuthenticationError
from services.construction.construction_api_client import ConstructionApiClientError
from services.platform_bot_api_client import PlatformBotApiClient
from ui.texts import t


logger = logging.getLogger(__name__)
ENTRY = "M_JOBS"
TEXT_LIMITS = {
    "job_search_title": 160, "job_title": 160, "job_description": 4000,
    "job_salary": 120, "job_schedule": 300, "job_experience": 10,
    "job_owned_title": 160, "job_owned_description": 4000, "job_owned_salary_text": 120,
    "job_owned_work_schedule": 300, "job_owned_experience_years": 10,
}
TEXT_STEPS = tuple(TEXT_LIMITS)
PUBLICATION_STEPS = {
    "job_title": ("title", "job_description"),
    "job_description": ("description", "job_salary"),
    "job_salary": ("salary_text", "job_schedule"),
    "job_schedule": ("work_schedule", "job_experience"),
    "job_experience": ("experience_years", "job_review"),
}
REVIEW_FIELDS = {
    "job_title": "jobs_change_title",
    "job_description": "jobs_review_description",
    "job_salary": "jobs_label_salary",
    "job_schedule": "jobs_label_schedule",
    "job_experience": "jobs_label_experience",
}


def job_button(form, button, key, action):
    return [button(form, t(key, form["language"]), action)]


def step_update(form, step, **fields):
    return {**form, "step": step, **fields}


def has_jobs(form):
    return form.get("marketplace_section") == "jobs"


def choose_city(form, choice):
    if form.get("job_edit_location"):
        return patch_owned_draft(
            {**form, "job_edit_location": False},
            country_id=form["country"]["id"], country_name=form["country"]["name"],
            city_id=choice["id"], city_name=choice["name"],
        )
    if form.get("job_review_location"):
        return step_update(form, "job_review", city=choice, query=None, pages=[None], job_review_location=None)
    step = "job_results" if form["job_intent"] == "job-find" else "job_title"
    return step_update(form, step, city=choice, query=None, pages=[None], job_title_query=None)


def selectable(choices, action, prefix):
    if not action.startswith(prefix):
        return None
    return next((item for index, item in enumerate(choices) if action == f"{prefix}{index}"), None)


def change_job_screen(form, action):
    owned = move_owned_job(form, action)
    if owned is not None:
        return owned
    step = form["step"]
    if step == "home" and action == "job-seek":
        return step_update(form, "job_seeker")
    if step == "home" and action == "job-hire":
        return step_update(form, "job_employer", job_mine_back="job_employer")
    if step in ("job_seeker", "job_employer") and action == "back":
        return step_update(form, "home")
    if step == "job_review" and action == "job-review-edit":
        return step_update(form, "job_review_edit")
    if step == "job_review_edit":
        if action == "back":
            return step_update(form, "job_review")
        if action == "job-review-location":
            saved_location = {key: form.get(key) for key in ("job_work_mode", "country", "city")}
            return step_update(form, "job_mode", job_review_location=saved_location)
        field_step = action.removeprefix("job-review-")
        if action.startswith("job-review-") and field_step in REVIEW_FIELDS:
            return step_update(form, field_step, return_to_review=True)
        return None
    if form.get("return_to_review") and step in REVIEW_FIELDS and action == "back":
        return step_update(form, "job_review", return_to_review=False)
    if (step in ("home", "job_seeker") and action == "job-find") or (
        step in ("home", "job_employer", "job_mine") and action == "job-publish"
    ):
        return step_update(
            form, "job_mode", job_intent=action, job_mode_back=step,
            country=None, city=None, query=None, pages=[None], return_to_review=False,
        )
    saved_location = form.get("job_review_location")
    if step == "job_mode" and saved_location and action == "back":
        return step_update(form, "job_review", **saved_location, job_review_location=None)
    if step == "job_mode" and action in ("job-office", "job-remote"):
        mode = action.removeprefix("job-")
        if saved_location:
            return step_update(
                form, "country" if mode == "office" else "job_review",
                job_work_mode=mode, country=None, city=None, query=None, pages=[None],
                job_review_location=saved_location if mode == "office" else None,
            )
        destination = "job_results" if form["job_intent"] == "job-find" else "job_title"
        return step_update(
            form, "country" if mode == "office" else destination, job_work_mode=mode,
            country=None, city=None, query=None, pages=[None], job_title_query=None, job_publication={},
        )
    if step == "job_search_title" and action == "back":
        return step_update(form, "job_results")
    if step == "job_title" and action == "back":
        if form.get("job_work_mode") == "remote":
            return step_update(form, "job_mode")
        return step_update(form, "city", city=None, query=None, pages=[None])
    if step == "job_search_title" and action == "job-any":
        return step_update(form, "job_results", job_title_query=None, pages=[None])
    if step == "job_salary" and action == "job-salary-skip":
        return update_publication(form, "job_schedule", salary_text=None)
    if step == "job_experience" and action == "job-experience-none":
        return update_publication(form, "job_review", experience_years=0)
    if step == "job_results":
        if action == "back":
            return step_update(form, "job_mode", pages=[None])
        if action == "job-filter-title":
            return step_update(form, "job_search_title")
        if action == "job-any" and form.get("job_title_query"):
            return step_update(form, "job_results", job_title_query=None, pages=[None])
        selected = selectable(form.get("job_results", []), action, "job-open-")
        if selected is not None:
            return step_update(form, "job_detail", job_item=selected)
        if action == "next" and form["next"] is not None:
            return step_update(form, step, pages=[*form["pages"], form["next"]])
        if action == "previous" and len(form["pages"]) > 1:
            return step_update(form, step, pages=form["pages"][:-1])
    if action == "retry" and step == "job_results":
        return form
    if action == "back":
        previous = {
            "job_detail": "job_results",
            "job_mode": form.get("job_mode_back", "job_mine" if form.get("job_intent") == "job-publish" else "home"),
            "job_description": "job_title",
            "job_salary": "job_description",
            "job_schedule": "job_salary",
            "job_experience": "job_schedule",
            "job_review": "job_experience",
            "job_done": "job_mine",
            "job_uncertain": "job_mine",
            "job_pending": "job_mine",
        }.get(step)
        if previous is not None:
            return step_update(form, previous, job_notice=None)
    return None


def update_publication(form, next_step, **fields):
    if form.get("return_to_review"):
        next_step = "job_review"
    return step_update(
        form, next_step, job_publication={**form["job_publication"], **fields},
        job_notice=None, return_to_review=False,
    )


def invalid_input_text(form):
    step, language = form["step"], form["language"]
    if step in ("job_experience", "job_owned_experience_years"):
        return t("jobs_enter_experience", language)
    return t("jobs_text_invalid", language).format(limit=TEXT_LIMITS[step])


def accept_text(form, value):
    step = form["step"]
    if not value or len(value) > TEXT_LIMITS[step] or "\x00" in value:
        return None
    if step == "job_search_title":
        return step_update(form, "job_results", job_title_query=value, pages=[None])
    owned = step.startswith("job_owned_")
    field = step.removeprefix("job_owned_") if owned else PUBLICATION_STEPS[step][0]
    if field == "experience_years":
        if not value.isascii() or not value.isdecimal() or int(value) > 2**31 - 1:
            return None
        value = int(value)
    if owned:
        return patch_owned_draft(form, **{field: value})
    return update_publication(form, PUBLICATION_STEPS[step][1], **{field: value})


async def job_api(*, app, bot, event_update, method, **params):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=app(), context=context) as client:
        return await getattr(client, method)(**params)


def location(form):
    if form.get("job_work_mode") == "remote":
        return {"work_mode": "remote"}
    return {
        "work_mode": "office",
        "country_id": UUID(form["country"]["id"]),
        "city_id": UUID(form["city"]["id"]),
    }


async def publish(form, *, app, bot, event_update):
    try:
        await job_api(
            app=app, bot=bot, event_update=event_update, method="publish_job_vacancy",
            **location(form), **form["job_publication"],
        )
    except TelegramAuthenticationError:
        return step_update(form, "job_review", job_notice="rental_pub_rejected")
    except ConstructionApiClientError as error:
        if error.status_code in (401, 403, 422, 429):
            return step_update(form, "job_review", job_notice="rental_pub_rejected")
        return step_update(form, "job_uncertain")
    return step_update(form, "job_done")


async def render_job_screen(form, *, button, app, bot, event_update):
    step = form["step"]
    lang = form["language"]
    if step.startswith("job_owned_"):
        return render_owned_job(form, button=button)
    if step == "job_review_edit":
        return t("jobs_pick_review_field", lang), [
            job_button(form, button, label, f"job-review-{field_step}")
            for field_step, label in REVIEW_FIELDS.items()
        ] + [job_button(form, button, "jobs_review_location", "job-review-location")]
    if step == "job_seeker":
        return t("jobs_seek_work", lang), [
            job_button(form, button, "jobs_search_work", "job-find"),
            job_button(form, button, "jobs_my_applications_btn", "job-app-sent"),
        ]
    if step == "job_employer":
        return t("jobs_hire_people", lang), [
            job_button(form, button, "jobs_app_incoming", "job-app-incoming"),
            job_button(form, button, "post_vacancy", "job-publish"),
            job_button(form, button, "jobs_my_vacancies_btn", "job-mine"),
        ]
    if step == "job_mode":
        return t("jobs_choose_mode", lang), [
            job_button(form, button, "jobs_mode_office", "job-office"),
            job_button(form, button, "jobs_mode_remote", "job-remote"),
        ]
    place = job_location_label(form)
    context = {"app": app, "bot": bot, "event_update": event_update}
    rows = []
    if step == "job_search_title":
        return place + "\n\n" + t("jobs_search_by_title", lang), [
            job_button(form, button, "jobs_show_all", "job-any"),
        ]

    if step == "job_results":
        form["job_results"] = []
        title_query = form.get("job_title_query")
        filters = [job_button(form, button, "jobs_filter_by_title_btn", "job-filter-title")]
        if title_query:
            place += f"\n{t('jobs_filter_by_title_btn', lang)}: {title_query}"
            filters.append(job_button(form, button, "jobs_show_all", "job-any"))
        try:
            page = await job_api(
                **context, method="search_job_vacancies", **location(form),
                title_query=title_query,
                cursor=form["pages"][-1], limit=5,
            )
        except (TelegramAuthenticationError, ConstructionApiClientError) as error:
            logger.warning(
                "marketplace_job_search_failed type=%s status=%s code=%s request_id=%s",
                type(error).__name__, getattr(error, "status_code", None),
                getattr(error, "code", None), getattr(error, "request_id", None),
            )
            return place + "\n\n" + t("rental_load_failed", lang), [
                job_button(form, button, "search_geo_retry", "retry"),
                *filters,
            ]
        form["next"] = page.meta.next_cursor
        form["job_results"] = [item.model_dump(mode="json") for item in page.data]
        if not page.data:
            return place + "\n\n" + t("jobs_no_vacancies", lang), filters
        navigation = []
        if len(form["pages"]) > 1:
            navigation.append(button(form, "←", "previous"))
        if form["next"] is not None:
            navigation.append(button(form, "→", "next"))
        if navigation:
            rows.append(navigation)
        return place + "\n\n" + t("jobs_found_vacancies", lang), rows + filters

    if step == "job_detail":
        item = form["job_item"]
        text = format_public_job_card(item, place=place, language=lang)
        notice = form.pop("job_apply_notice", None)
        if notice:
            text += "\n\n" + t(notice, lang)
        actions = [job_button(form, button, "jobs_apply", "job-apply")] if item.get("id") else []
        return text, actions
    if step == "job_review":
        draft = form["job_publication"]
        text = (
            f"{place}\n\n{t('jobs_review_vacancy', lang)}\n\n{draft['title']}"
            f"\n\n{format_job_details(draft, lang)}\n\n{draft['description']}"
        )
        if form.get("job_notice"):
            text += "\n\n" + t(form["job_notice"], lang)
        return text, [
            job_button(form, button, "jobs_publish_confirm", "job-save"),
            job_button(form, button, "jobs_review_edit_details", "job-review-edit"),
        ]
    if step == "job_done":
        return t("jobs_vacancy_published", lang) + "\n\n" + form["job_publication"]["title"], []

    prompt = {
        "job_title": "jobs_enter_title",
        "job_description": "jobs_enter_description",
        "job_salary": "jobs_enter_salary",
        "job_schedule": "jobs_enter_schedule",
        "job_experience": "jobs_enter_experience",
        "job_pending": "rental_publish_uncertain",
        "job_uncertain": "rental_publish_uncertain",
    }[step]
    if step == "job_salary":
        rows.append(job_button(form, button, "jobs_skip_salary", "job-salary-skip"))
    if step == "job_experience":
        rows.append(job_button(form, button, "jobs_experience_not_required", "job-experience-none"))
    text = place + "\n\n" + t(prompt, lang)
    if form.get("return_to_review") and step in REVIEW_FIELDS:
        field = PUBLICATION_STEPS[step][0]
        current = form["job_publication"].get(field)
        label = t("jobs_review_current_value", lang)
        value = str(current) if current is not None else t("jobs_field_unspecified", lang)
        text += f"\n\n{label}\n{value}"
    return text, rows


OWNED_FIELDS = (
    "country_id", "city_id", "profession_id", "profession_text", "title", "description",
    "salary_text", "work_schedule", "experience_years",
)


def job_location_label(form):
    language = form["language"]
    if form.get("job_work_mode") == "remote":
        return t("jobs_mode_remote", language)
    country = form["country"]["name"][:120]
    city = form["city"]["name"][:120]
    return f"{t('jobs_mode_office', language)} · {country} · {city}"


def format_public_job_card(item, *, place, language, preview=False):
    description = item["description"]
    if preview:
        description = " ".join(description.split())
        if len(description) > 150:
            description = description[:150].rstrip() + "…"
    return (
        f"{item['title']}\n{place}\n\n{format_job_details(item, language)}"
        f"\n\n{t('jobs_review_description', language)}\n{description}"
    )


def format_job_details(item, language):
    unspecified = t("jobs_field_unspecified", language)
    experience = item.get("experience_years")
    return "\n".join((
        f"{t('jobs_label_salary', language)}: {item.get('salary_text') or unspecified}",
        f"{t('jobs_label_schedule', language)}: {item.get('work_schedule') or unspecified}",
        f"{t('jobs_label_experience', language)}: {experience if experience is not None else unspecified}",
    ))


def owned_job_place(item, language):
    if item.get("work_mode") == "remote":
        return t("jobs_mode_remote", language)
    return f"{t('jobs_mode_office', language)} · {item['country_name'][:120]} · {item['city_name'][:120]}"


def format_owned_job(item, language, *, full_description=False):
    place = owned_job_place(item, language)
    description = item["description"] if full_description else item["description"][:1000]
    return f"{item['title']}\n{place}\n\n{format_job_details(item, language)}\n\n{description}"


def patch_owned_draft(form, **fields):
    return step_update(form, "job_owned_edit", job_draft={**form["job_draft"], **fields})


def move_owned_job(form, action):
    step = form["step"]
    if step in ("home", "job_employer") and action == "job-mine":
        return step_update(form, "job_mine", pages=[None], job_item=None, job_mine_back=step)
    if step == "job_mine":
        selected = selectable(form.get("owned_items", []), action, "owned-open-")
        if selected is not None:
            return step_update(form, "job_owned_card", job_item=selected)
        if action == "back":
            return step_update(form, form.get("job_mine_back", "job_employer"))
        if action == "retry":
            return form
        if action == "next" and form["next"] is not None:
            return step_update(form, step, pages=[*form["pages"], form["next"]])
        if action == "previous" and len(form["pages"]) > 1:
            return step_update(form, step, pages=form["pages"][:-1])
    if step == "job_owned_card":
        if action == "job-edit":
            return step_update(form, "job_owned_edit", job_draft=dict(form["job_item"]))
        if action == "job-withdraw":
            return step_update(form, "job_owned_withdraw")
        if action == "back":
            return step_update(form, "job_mine")
    if step == "job_owned_edit":
        if action == "job-edit-place" and form["job_draft"].get("work_mode") != "remote":
            return step_update(
                form, "country", country=None, city=None, query=None, pages=[None], job_edit_location=True,
            )
        edit_steps = {
            "job-edit-title": "job_owned_title",
            "job-edit-description": "job_owned_description",
            "job-edit-salary": "job_owned_salary_text",
            "job-edit-schedule": "job_owned_work_schedule",
            "job-edit-experience": "job_owned_experience_years",
        }
        if action in edit_steps:
            return step_update(form, edit_steps[action])
        if action == "job-edit-review" and form["job_draft"] != form["job_item"]:
            return step_update(form, "job_owned_review")
    if step == "job_owned_salary_text" and action == "job-salary-skip":
        return patch_owned_draft(form, salary_text=None)
    if action == "back":
        previous = {
            "job_owned_edit": "job_owned_card",
            "job_owned_title": "job_owned_edit",
            "job_owned_description": "job_owned_edit",
            "job_owned_salary_text": "job_owned_edit",
            "job_owned_work_schedule": "job_owned_edit",
            "job_owned_experience_years": "job_owned_edit",
            "job_owned_review": "job_owned_edit",
            "job_owned_withdraw": "job_owned_card",
            "job_owned_pending": "job_mine",
        }.get(step)
        if previous is not None:
            return step_update(form, previous, job_notice=None)
    return None


async def load_owned_job_page(form, *, button, app, bot, event_update):
    lang = form["language"]
    title = t("jobs_my_vacancies_btn", lang)
    rows = [job_button(form, button, "post_vacancy", "job-publish")]
    notice = form.pop("job_notice", None)
    if notice:
        title += "\n\n" + t(notice, lang)
    form["owned_items"] = []
    try:
        page = await job_api(
            app=app, bot=bot, event_update=event_update, method="my_job_vacancies",
            language=lang, cursor=form["pages"][-1],
        )
    except (TelegramAuthenticationError, ConstructionApiClientError):
        rows.append(job_button(form, button, "search_geo_retry", "retry"))
        return title + "\n\n" + t("rental_load_failed", lang), rows
    form["owned_items"] = [item.model_dump(mode="json") for item in page.data]
    form["next"] = page.meta.next_cursor
    if not page.data:
        title += "\n\n" + t("jobs_no_owned", lang)
    navigation = []
    if len(form["pages"]) > 1:
        navigation.append(button(form, "←", "previous"))
    if form["next"] is not None:
        navigation.append(button(form, "→", "next"))
    if navigation:
        rows.append(navigation)
    return title, rows


def render_owned_job(form, *, button):
    step, lang = form["step"], form["language"]
    draft = form["job_item"]
    if step not in ("job_owned_card", "job_owned_withdraw"):
        draft = form.get("job_draft") or draft
    text = format_owned_job(draft, lang, full_description=True)
    if step == "job_owned_card":
        actions = [("edit_vacancy", "job-edit"), ("jobs_withdraw", "job-withdraw")]
    elif step == "job_owned_withdraw":
        text += "\n\n" + t("jobs_withdraw_confirm", lang)
        actions = [("jobs_withdraw", "job-withdraw-confirm")]
    elif step == "job_owned_edit":
        actions = [
            ("rental_edit_place", "job-edit-place"),
            ("jobs_change_title", "job-edit-title"),
            ("rental_edit_description", "job-edit-description"),
            ("jobs_label_salary", "job-edit-salary"),
            ("jobs_label_schedule", "job-edit-schedule"),
            ("jobs_label_experience", "job-edit-experience"),
        ]
        if draft.get("work_mode") != "remote":
            actions.insert(0, ("rental_edit_place", "job-edit-place"))
        if draft != form["job_item"]:
            actions.append(("rental_save_mine", "job-edit-review"))
    elif step == "job_owned_review":
        actions = [("confirm", "job-edit-confirm")]
    else:
        prompt = {
            "job_owned_title": "jobs_enter_title",
            "job_owned_description": "jobs_enter_description",
            "job_owned_salary_text": "jobs_enter_salary",
            "job_owned_work_schedule": "jobs_enter_schedule",
            "job_owned_experience_years": "jobs_enter_experience",
            "job_owned_pending": "rental_mine_refresh",
        }[step]
        text += "\n\n" + t(prompt, lang)
        actions = [("jobs_skip_salary", "job-salary-skip")] if step == "job_owned_salary_text" else []
    return text, [job_button(form, button, key, action) for key, action in actions]


async def change_owned_job(form, *, app, bot, event_update, withdraw):
    item = form["job_item"]
    draft = form.get("job_draft")
    fields = None if withdraw else {key: draft.get(key) for key in OWNED_FIELDS}
    if fields is not None:
        fields["work_mode"] = draft.get("work_mode", "office")
    try:
        await job_api(
            app=app, bot=bot, event_update=event_update, method="change_my_job_vacancy",
            vacancy_id=UUID(item["id"]), expected_row_version=item["row_version"], fields=fields,
        )
    except (TelegramAuthenticationError, ConstructionApiClientError):
        notice = "rental_mine_refresh"
    else:
        notice = "jobs_withdrawn" if withdraw else "rental_mine_saved"
    return step_update(
        form, "job_mine", pages=[None], job_item=None, job_draft=None, job_notice=notice,
    )
