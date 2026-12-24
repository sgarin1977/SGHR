"""Vacancy screens using the shared Telegram marketplace place selector."""
import logging
from datetime import datetime
from uuid import UUID

from api.platform_bot_context import make_platform_bot_api_context
from api.telegram_auth import TelegramAuthenticationError
from handlers.marketplace_search_pagination import load_marketplace_result_page
from services.construction.construction_api_client import ConstructionApiClientError
from services.marketplace_job_vacancies import normalize_vacancy_company, salary_has_terms, salary_search_values
from services.platform_bot_api_client import PlatformBotApiClient
from ui.texts import t


logger = logging.getLogger(__name__)
ENTRY = "M_JOBS"
TEXT_LIMITS = {
    "job_search_title": 160, "job_title": 160, "job_description": 4000,
    "job_search_salary": 120,
    "job_company_name": 160, "job_owned_company_name": 160,
    "job_salary": 120, "job_schedule": 300, "job_experience": 10,
    "job_owned_title": 160, "job_owned_description": 4000, "job_owned_salary_text": 120,
    "job_owned_work_schedule": 300, "job_owned_experience_years": 10,
}
TEXT_STEPS = tuple(TEXT_LIMITS)
DIRECT_SEARCH_MODES = {
    "all": "marketplace_job_any_mode",
    "on_site": "marketplace_job_on_site",
    "remote": "jobs_mode_remote",
    "hybrid": "marketplace_job_hybrid",
}
SCHEDULE_LABELS = {
    "full_time": "jobs_schedule_full_time",
    "part_time": "jobs_schedule_part_time",
}
PHYSICAL_MODE_LABELS = {
    "office": DIRECT_SEARCH_MODES["on_site"],
    "hybrid": DIRECT_SEARCH_MODES["hybrid"],
}
PUBLICATION_STEPS = {
    "job_title": ("title", "job_description"),
    "job_company_name": ("company_name", "job_review"),
    "job_description": ("description", "job_salary"),
    "job_salary": ("salary_text", "job_schedule"),
    "job_schedule": ("work_schedule", "job_experience"),
    "job_experience": ("experience_years", "job_review"),
}
REVIEW_FIELDS = {
    "job_title": "jobs_change_title",
    "job_company_name": "jobs_company_name",
    "job_description": "jobs_review_description",
    "job_salary": "jobs_label_salary",
    "job_schedule": "jobs_label_schedule",
    "job_experience": "jobs_label_experience",
}


def job_button(form, button, key, action):
    return [button(form, t(key, form["language"]), action)]


def schedule_choice_rows(form, button, *, search=False):
    rows = [job_button(form, button, label, f"job-schedule-choice-{code}") for code, label in SCHEDULE_LABELS.items()]
    if search:
        rows.append(job_button(form, button, "jobs_schedule_any", "job-clear-schedule"))
    else:
        rows.append(job_button(form, button, "jobs_schedule_unspecified", "job-schedule-choice-none"))
    return rows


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


def review_location(form):
    return {key: form.get(key) for key in (
        "job_work_mode", "country", "city", "job_remote_scope", "job_remote_country",
    )}


def finish_remote_scope(form, choice):
    scope = "country" if choice else "any_country"
    if form["step"] == "job_owned_remote_scope":
        return patch_owned_draft(
            form, remote_scope=scope,
            remote_country_id=choice["id"] if choice else None,
            remote_country_name=choice["name"] if choice else None,
        )
    return step_update(
        form, "job_review" if form.get("job_review_location") else "job_title",
        job_remote_scope=scope, job_remote_country=choice, job_review_location=None,
    )


def change_job_country(form, action):
    purpose = form["job_country_purpose"]
    lookup = {"job_country_purpose": None, "query": None, "pages": [None]}
    if action == "back":
        if purpose == "candidate":
            return step_update(form, "job_results", **{
                **lookup, "pages": form["job_candidate_previous_pages"],
            })
        return step_update(form, purpose, **lookup)
    if purpose == "candidate" and action == "job-candidate-clear":
        return step_update(form, "job_results", **lookup, job_candidate_country=None)
    choice = selectable(form["options"], action, "pick-")
    if choice is None:
        return None
    if purpose == "candidate":
        return step_update(form, "job_results", **lookup, job_candidate_country=choice)
    return finish_remote_scope(step_update(form, purpose, **lookup), choice)


def change_job_screen(form, action):
    step = form["step"]
    if step in ("job_remote_scope", "job_owned_remote_scope"):
        if action == "job-remote-any":
            return finish_remote_scope(form, None)
        if action == "job-remote-country":
            return step_update(form, "country", job_country_purpose=step, query=None, pages=[None])
        if action == "back":
            return step_update(form, "job_mode" if step == "job_remote_scope" else "job_owned_edit")
        return None
    if step == "job_results" and form.get("direct_search") and form.get("job_search_mode") == "remote":
        if action == "job-candidate-country":
            return step_update(
                form, "country", job_country_purpose="candidate",
                job_candidate_previous_pages=form["pages"], query=None, pages=[None],
            )
    if step in ("job_schedule", "job_owned_work_schedule", "job_search_schedule"):
        if action.startswith("job-schedule-choice-") or (step == "job_search_schedule" and action == "job-clear-schedule"):
            choice = action.removeprefix("job-schedule-choice-")
            if choice not in SCHEDULE_LABELS and action not in ("job-clear-schedule", "job-schedule-choice-none"):
                return None
            code = choice if choice in SCHEDULE_LABELS else None
            if step == "job_search_schedule":
                same = code == form.get("job_schedule_code") and not form.get("job_schedule_query")
                return step_update(
                    form, "job_results", job_schedule_code=code, job_schedule_query=None,
                    pages=form["pages"] if same else [None],
                )
            fields = {"work_schedule_code": code, "work_schedule": None}
            if step == "job_owned_work_schedule":
                return patch_owned_draft(form, **fields)
            return update_publication(form, "job_experience", **fields)
    owned = move_owned_job(form, action)
    if owned is not None:
        return owned
    if step == "home" and action == "job-seek":
        return step_update(form, "job_seeker")
    if step == "home" and action == "job-hire":
        return step_update(form, "job_employer", job_mine_back="job_employer")
    if step in ("job_seeker", "job_employer") and action == "back":
        return step_update(form, "home")
    if step == "job_review" and action == "job-review-job_company_name":
        return step_update(form, "job_company_name", return_to_review=True)
    if step == "job_company_name" and action == "job-company-clear":
        return update_publication(form, "job_review", company_name=None)
    if step == "job_review" and action == "job-review-edit":
        return step_update(form, "job_review_edit")
    if step == "job_review_edit":
        if action == "back":
            return step_update(form, "job_review")
        if action == "job-review-location":
            saved_location = review_location(form)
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
            job_remote_scope=None, job_remote_country=None, job_publication={},
        )
    saved_location = form.get("job_review_location")
    if step == "job_mode" and saved_location and action == "back":
        return step_update(form, "job_review", **saved_location, job_review_location=None)
    if step == "job_mode" and action in ("job-office", "job-remote", "job-hybrid"):
        mode = action.removeprefix("job-")
        physical = mode in PHYSICAL_MODE_LABELS
        if mode == "remote" and form["job_intent"] == "job-publish":
            return step_update(
                form, "job_remote_scope", job_work_mode=mode, country=None, city=None,
                query=None, pages=[None], job_publication=form.get("job_publication") or {},
            )
        if saved_location:
            return step_update(
                form, "country" if physical else "job_review",
                job_work_mode=mode, country=None, city=None, query=None, pages=[None],
                job_review_location=saved_location if physical else None,
                job_remote_scope=None, job_remote_country=None,
            )
        destination = "job_results" if form["job_intent"] == "job-find" else "job_title"
        return step_update(
            form, "country" if physical else destination, job_work_mode=mode,
            country=None, city=None, query=None, pages=[None], job_title_query=None, job_publication={},
        )
    if step == "job_phrase_places" and form.get("direct_search"):
        if action == "back":
            return step_update(form, "job_search_title", job_phrase_places=[], job_phrase_role=None)
        updated = step_update(form, "job_results", job_title_query=form["job_phrase_role"], pages=[None])
        if action == "job-phrase-keep":
            return step_update(updated, "job_results", job_phrase_places=[], job_phrase_role=None)
        selected = selectable(form["job_phrase_places"], action, "job-phrase-city-")
        return apply_job_phrase_place(updated, selected) if selected is not None else None
    if step == "job_search_title" and action == "back":
        return step_update(form, "job_results")
    if step == "job_title" and action == "back":
        if form.get("job_work_mode") == "remote":
            return step_update(form, "job_remote_scope")
        return step_update(form, "city", city=None, query=None, pages=[None])
    if step == "job_search_title" and action == "job-any":
        return step_update(form, "job_results", job_title_query=None, pages=[None])
    if step == "job_salary" and action == "job-details-skip" and not form.get("return_to_review"):
        return update_publication(form, "job_review")
    if step == "job_salary" and action == "job-salary-skip":
        return update_publication(form, "job_schedule", salary_text=None)
    if step == "job_experience" and action == "job-experience-none":
        return update_publication(form, "job_review", experience_years=0)
    if form.get("direct_search") and step == "job_search_filters":
        if action == "back":
            return step_update(form, "job_results")
        if action == "job-filter-mode":
            return step_update(form, "job_search_mode")
        if action == "job-filter-schedule":
            return step_update(form, "job_search_schedule")
        if action == "job-filter-salary":
            return step_update(form, "job_search_salary")
        return None
    if form.get("direct_search") and step == "job_search_schedule":
        if action == "back":
            return step_update(form, "job_search_filters")
        return None
    if form.get("direct_search") and step == "job_search_salary":
        if action == "back":
            return step_update(form, "job_search_filters")
        if action == "job-clear-salary" and form.get("job_salary_filter"):
            return step_update(form, "job_results", job_salary_filter=None, pages=[None])
        return None
    if form.get("direct_search") and step == "job_search_mode":
        if action == "back":
            return step_update(form, "job_search_filters")
        if action.startswith("job-search-mode-"):
            mode = action.removeprefix("job-search-mode-")
            if mode in DIRECT_SEARCH_MODES:
                pages = form["pages"] if mode == form.get("job_search_mode", "all") else [None]
                return step_update(form, "job_results", job_search_mode=mode, pages=pages)
        return None
    if form.get("direct_search") and step == "job_results" and action == "job-filters":
        return step_update(form, "job_search_filters")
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
            "job_review": form.get("job_review_back", "job_experience"),
            "job_done": "job_mine",
            "job_uncertain": "job_mine",
            "job_pending": "job_mine",
        }.get(step)
        if previous is not None:
            return step_update(form, previous, job_notice=None)
    return None


def update_publication(form, next_step, **fields):
    review_back = form.get("job_review_back", "job_experience")
    if form.get("return_to_review"):
        next_step = "job_review"
    elif next_step == "job_review":
        review_back = form["step"]
    return step_update(
        form, next_step, job_publication={**form["job_publication"], **fields},
        job_notice=None, return_to_review=False, job_review_back=review_back,
    )


def invalid_input_text(form):
    step, language = form["step"], form["language"]
    if step in ("job_company_name", "job_owned_company_name"):
        return t("jobs_enter_company", language)
    if step == "job_search_salary":
        return t("marketplace_job_filter_salary_prompt", language)
    if step in ("job_salary", "job_owned_salary_text"):
        return t("jobs_enter_salary", language)
    if step in ("job_experience", "job_owned_experience_years"):
        return t("jobs_enter_experience", language)
    return t("jobs_text_invalid", language).format(limit=TEXT_LIMITS[step])


def accept_text(form, value):
    step = form["step"]
    if not value or len(value) > TEXT_LIMITS[step] or "\x00" in value:
        return None
    if step == "job_search_title":
        return step_update(form, "job_results", job_title_query=value, pages=[None])
    if step == "job_search_salary":
        values = salary_search_values(value) if value.isprintable() else None
        if values is None:
            return None
        salary_filter = {
            "min_salary": format(values["salary_min_amount"], "f"),
            "salary_currency": values["salary_currency"], "salary_period": values["salary_period"],
        }
        pages = form["pages"] if salary_filter == form.get("job_salary_filter") else [None]
        return step_update(form, "job_results", job_salary_filter=salary_filter, pages=pages)
    owned = step.startswith("job_owned_")
    field = step.removeprefix("job_owned_") if owned else PUBLICATION_STEPS[step][0]
    if field == "company_name":
        try:
            value = normalize_vacancy_company(value)
        except ValueError:
            return None
    if field == "salary_text" and not salary_has_terms(value):
        return None
    if field == "experience_years":
        if not value.isascii() or not value.isdecimal() or int(value) > 2**31 - 1:
            return None
        value = int(value)
    fields = {field: value}
    if field == "work_schedule":
        fields["work_schedule_code"] = None
    if owned:
        return patch_owned_draft(form, **fields)
    return update_publication(form, PUBLICATION_STEPS[step][1], **fields)


async def job_api(*, app, bot, event_update, method, **params):
    context = make_platform_bot_api_context(bot=bot, update=event_update)
    async with PlatformBotApiClient(application=app(), context=context) as client:
        return await getattr(client, method)(**params)


def apply_job_phrase_place(form, place):
    return step_update(
        form, "job_results", country=place["country"], city=place["city"],
        job_phrase_places=[], job_phrase_role=None, pages=[None],
    )


async def resolve_job_phrase(form, updated, value, *, app, bot, event_update):
    query = " ".join(value.split())
    if (
        not form.get("direct_search") or form["step"] != "job_search_title"
        or form.get("job_search_mode") == "remote" or " " not in query or not query.isprintable()
    ):
        return updated
    try:
        match = await job_api(
            app=app, bot=bot, event_update=event_update, method="resolve_vacancy_phrase",
            query=query, language=form["language"],
        )
    except (TelegramAuthenticationError, ConstructionApiClientError, ValueError):
        return updated
    if match is None:
        return updated

    places = [place.model_dump(mode="json") for place in match.places]
    country = form.get("country")
    if len(places) == 1 and (country is None or places[0]["country"]["id"] == country["id"]):
        return apply_job_phrase_place({**updated, "job_title_query": match.role_query}, places[0])
    return step_update(
        form, "job_phrase_places", job_phrase_places=places, job_phrase_role=match.role_query,
    )


def location(form):
    if form.get("direct_search") and form["step"] == "job_results":
        mode = form.get("job_search_mode", "all")
        if mode == "remote":
            candidate = form.get("job_candidate_country")
            fields = {"candidate_country_id": UUID(candidate["id"])} if candidate else {}
            return {"work_mode": mode, **fields}
        return {"work_mode": mode, **{
            f"{field}_id": UUID(form[field]["id"]) for field in ("country", "city") if form.get(field)
        }}
    if form.get("job_work_mode") == "remote":
        fields = {"work_mode": "remote"}
        if form.get("job_remote_scope"):
            fields["remote_scope"] = form["job_remote_scope"]
            country = form.get("job_remote_country")
            if country:
                fields["remote_country_id"] = UUID(country["id"])
        return fields
    return {
        "work_mode": form.get("job_work_mode", "office"),
        "country_id": UUID(form["country"]["id"]),
        "city_id": UUID(form["city"]["id"]),
    }


async def publish(form, *, app, bot, event_update):
    if form.get("job_work_mode") == "remote" and not form.get("job_remote_scope"):
        return step_update(form, "job_remote_scope", job_review_location=review_location(form))
    salary = form["job_publication"].get("salary_text")
    if salary is not None and not salary_has_terms(salary):
        return step_update(form, "job_salary", return_to_review=True)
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
    if step in ("job_remote_scope", "job_owned_remote_scope"):
        return t("jobs_remote_scope_prompt", lang), [
            job_button(form, button, "jobs_remote_any_country", "job-remote-any"),
            job_button(form, button, "jobs_remote_one_country", "job-remote-country"),
        ]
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
    if step == "job_phrase_places" and form.get("direct_search"):
        rows = [
            [button(form, f"{item['city']['name']} · {item['country']['name']}", f"job-phrase-city-{index}")]
            for index, item in enumerate(form["job_phrase_places"])
        ]
        rows.append(job_button(form, button, "marketplace_job_keep_phrase_place", "job-phrase-keep"))
        return t("marketplace_job_choose_phrase_city", lang), rows
    mode_prompt = t("jobs_choose_mode", lang) + "\n\n" + t("marketplace_job_hybrid_hint", lang)
    if step == "job_search_mode" and form.get("direct_search"):
        return mode_prompt, [
            job_button(form, button, key, f"job-search-mode-{mode}")
            for mode, key in DIRECT_SEARCH_MODES.items()
        ]
    if step == "job_mode":
        return mode_prompt, [
            job_button(form, button, PHYSICAL_MODE_LABELS["office"], "job-office"),
            job_button(form, button, "jobs_mode_remote", "job-remote"),
            job_button(form, button, PHYSICAL_MODE_LABELS["hybrid"], "job-hybrid"),
        ]
    place = job_location_label(form)
    context = {"app": app, "bot": bot, "event_update": event_update}
    rows = []
    if step == "job_search_title":
        prompt = "marketplace_job_role_prompt" if form.get("direct_search") else "jobs_search_by_title"
        return place + "\n\n" + t(prompt, lang), [
            job_button(form, button, "jobs_show_all", "job-any"),
        ]

    schedule = form.get("job_schedule_query")
    schedule_code = form.get("job_schedule_code")
    if form.get("direct_search") and (schedule_code or schedule):
        label = t(SCHEDULE_LABELS[schedule_code], lang) if schedule_code else schedule
        place += f"\n{t('jobs_label_schedule', lang)}: {label}"

    salary_filter = form.get("job_salary_filter") if form.get("direct_search") else None
    if salary_filter:
        pay_period = t("marketplace_job_filter_pay_" + salary_filter["salary_period"], lang)
        place += "\n" + t("marketplace_job_filter_salary_minimum", lang).format(
            amount=salary_filter["min_salary"], currency=salary_filter["salary_currency"], period=pay_period,
        )

    if step == "job_search_filters":
        return place, [
            job_button(form, button, "marketplace_job_filter_mode", "job-filter-mode"),
            job_button(form, button, "jobs_label_schedule", "job-filter-schedule"),
            job_button(form, button, "marketplace_job_filter_salary", "job-filter-salary"),
        ]
    if step == "job_search_schedule":
        return place + "\n\n" + t("jobs_schedule_choose", lang), schedule_choice_rows(form, button, search=True)

    if step == "job_search_salary":
        if salary_filter:
            rows.append(job_button(form, button, "marketplace_job_filter_clear_salary", "job-clear-salary"))
        return place + "\n\n" + t("marketplace_job_filter_salary_prompt", lang), rows

    if step == "job_results":
        form["job_results"] = []
        title_query = form.get("job_title_query")
        direct = form.get("direct_search")
        query_label = "marketplace_job_query" if direct else "jobs_filter_by_title_btn"
        filters = [job_button(form, button, query_label, "job-filter-title")]
        if direct:
            if form.get("job_search_mode") == "remote":
                filters.append(job_button(form, button, "jobs_candidate_country", "job-candidate-country"))
            else:
                filters.append(job_button(form, button, "marketplace_choose_place", "search-place"))
            filters.append(job_button(form, button, "marketplace_job_filters", "job-filters"))
        if title_query:
            place += f"\n{t(query_label, lang)} {title_query}"
            filters.append(job_button(form, button, "jobs_show_all", "job-any"))
        search_text = {"role_query" if direct else "title_query": title_query}
        if direct and schedule_code:
            search_text["work_schedule_code"] = schedule_code
        elif direct and schedule:
            search_text["schedule_query"] = schedule
        if salary_filter:
            search_text.update(salary_filter)
        form.pop("search_page_failed", None)
        try:
            page = await load_marketplace_result_page(
                form, lambda pages: job_api(
                    **context, method="search_job_vacancies", **location(form), **search_text,
                    cursor=pages[-1], limit=5, language=lang,
                ),
            )
        except (TelegramAuthenticationError, ConstructionApiClientError) as error:
            form["search_page_failed"] = True
            form["next"] = None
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
        summary = (
            t("marketplace_results_page_count", lang).format(count=len(page.data))
            if direct else t("jobs_found_vacancies", lang)
        )
        return place + "\n\n" + summary, rows + filters

    if step == "job_detail":
        item = form["job_item"]
        text = format_public_job_card(item, place=job_card_place(item, form), language=lang)
        notice = form.pop("job_apply_notice", None)
        if notice:
            text += "\n\n" + t(notice, lang)
        actions = [job_button(form, button, "jobs_apply", "job-apply")] if item.get("id") else []
        return text, actions
    if step == "job_review":
        draft = form["job_publication"]
        text = (
            f"{place}\n\n{t('jobs_review_vacancy', lang)}\n\n{job_title_lines(draft)}"
            f"\n\n{format_job_details(draft, lang)}\n\n{draft['description']}"
        )
        if form.get("job_notice"):
            text += "\n\n" + t(form["job_notice"], lang)
        actions = [job_button(form, button, "jobs_publish_confirm", "job-save")]
        if not draft.get("company_name"):
            actions.append(job_button(form, button, "jobs_add_company", "job-review-job_company_name"))
        actions.append(job_button(form, button, "jobs_review_edit_details", "job-review-edit"))
        return text, actions
    if step == "job_done":
        return t("jobs_vacancy_published", lang) + "\n\n" + form["job_publication"]["title"], []

    prompt = {
        "job_title": "jobs_enter_title",
        "job_description": "jobs_enter_description",
        "job_company_name": "jobs_enter_company",
        "job_salary": "jobs_enter_salary",
        "job_schedule": "jobs_schedule_choose_or_enter",
        "job_experience": "jobs_enter_experience",
        "job_pending": "rental_publish_uncertain",
        "job_uncertain": "rental_publish_uncertain",
    }[step]
    if step == "job_company_name" and form["job_publication"].get("company_name"):
        rows.append(job_button(form, button, "jobs_remove_company", "job-company-clear"))
    if step == "job_salary":
        rows.append(job_button(form, button, "jobs_skip_salary", "job-salary-skip"))
        if not form.get("return_to_review"):
            rows.append(job_button(form, button, "jobs_skip_optional_details", "job-details-skip"))
    if step == "job_schedule":
        rows.extend(schedule_choice_rows(form, button))
    if step == "job_experience":
        rows.append(job_button(form, button, "jobs_experience_not_required", "job-experience-none"))
    text = place + "\n\n" + t(prompt, lang)
    if form.get("return_to_review") and step in REVIEW_FIELDS:
        field = PUBLICATION_STEPS[step][0]
        current = form["job_publication"].get(field)
        label = t("jobs_review_current_value", lang)
        value = str(current) if current is not None else t("jobs_field_unspecified", lang)
        if step == "job_schedule":
            value = job_schedule_label(form["job_publication"], lang)
        text += f"\n\n{label}\n{value}"
    return text, rows


OWNED_FIELDS = (
    "country_id", "city_id", "profession_id", "profession_text", "title", "description",
    "salary_text", "work_schedule", "experience_years",
)


def remote_job_label(language, scope=None, country=None):
    label = t("jobs_mode_remote", language)
    if scope == "country" and country:
        detail = t("jobs_remote_only_from", language).format(country=country[:120])
    elif scope == "any_country":
        detail = t("jobs_remote_any_country", language)
    else:
        detail = t("marketplace_remote_geo_unknown", language)
    return f"{label} · {detail}"


def job_location_label(form):
    language = form["language"]
    if form.get("direct_search"):
        mode = form.get("job_search_mode", "all")
        label = t(DIRECT_SEARCH_MODES[mode], language)
        if mode == "remote":
            candidate = form.get("job_candidate_country")
            if candidate is None:
                return f"{label} · {t('jobs_candidate_country_unset', language)}"
            return f"{label} · {t('jobs_candidate_country', language)} · {candidate['name']}"
        place = " · ".join(form[key]["name"] for key in ("country", "city") if form.get(key))
        return (place or t("marketplace_all_places", language)) + " · " + label
    if form.get("job_work_mode") == "remote":
        country = form.get("job_remote_country") or {}
        return remote_job_label(language, form.get("job_remote_scope"), country.get("name"))
    country = form["country"]["name"][:120]
    city = form["city"]["name"][:120]
    label = t(PHYSICAL_MODE_LABELS[form.get("job_work_mode", "office")], language)
    return f"{label} · {country} · {city}"


def job_card_place(item, form):
    if not form.get("direct_search") and not item.get("work_mode"):
        return job_location_label(form)
    return owned_job_place(item, form["language"])


def job_title_lines(item):
    title, company = item["title"], item.get("company_name")
    return f"{title}\n{company}" if company else title


def format_public_job_card(item, *, place, language, preview=False):
    description = item["description"]
    if preview:
        description = " ".join(description.split())
        if len(description) > 150:
            description = description[:150].rstrip() + "…"
    header = f"{job_title_lines(item)}\n{place}"
    if item.get("created_at"):
        published = datetime.fromisoformat(item["created_at"]).strftime("%d.%m.%Y")
        header += f"\n{t('jobs_published_date', language)} · {published}"
    return (
        f"{header}\n\n{format_job_details(item, language)}"
        f"\n\n{t('jobs_review_description', language)}\n{description}"
    )


def job_schedule_label(item, language):
    detail = item.get("work_schedule")
    code = item.get("work_schedule_code")
    if code in SCHEDULE_LABELS:
        label = t(SCHEDULE_LABELS[code], language)
        return f"{label} · {detail}" if detail else label
    return detail or t("jobs_field_unspecified", language)


def format_job_details(item, language):
    unspecified = t("jobs_field_unspecified", language)
    experience = item.get("experience_years")
    if experience == 0:
        experience = t("jobs_experience_none", language)
    salary = item.get("salary_text")
    return "\n".join((
        f"{t('jobs_label_salary', language)}: {salary if salary_has_terms(salary) else unspecified}",
        f"{t('jobs_label_schedule', language)}: {job_schedule_label(item, language)}",
        f"{t('jobs_label_experience', language)}: {experience if experience is not None else unspecified}",
    ))


def owned_job_place(item, language):
    if item.get("work_mode") == "remote":
        return remote_job_label(language, item.get("remote_scope"), item.get("remote_country_name"))
    label = t(PHYSICAL_MODE_LABELS[item.get("work_mode") or "office"], language)
    place = " · ".join(item[key][:120] for key in ("country_name", "city_name") if item.get(key))
    return f"{label} · {place or t('marketplace_place_unknown', language)}"


def format_owned_job(item, language, *, full_description=False):
    place = owned_job_place(item, language)
    description = item["description"] if full_description else item["description"][:1000]
    return f"{job_title_lines(item)}\n{place}\n\n{format_job_details(item, language)}\n\n{description}"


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
        if action == "job-edit-place":
            if form["job_draft"].get("work_mode") == "remote":
                return step_update(form, "job_owned_remote_scope")
            return step_update(
                form, "country", country=None, city=None, query=None, pages=[None], job_edit_location=True,
            )
        edit_steps = {
            "job-edit-title": "job_owned_title",
            "job-edit-company": "job_owned_company_name",
            "job-edit-description": "job_owned_description",
            "job-edit-salary": "job_owned_salary_text",
            "job-edit-schedule": "job_owned_work_schedule",
            "job-edit-experience": "job_owned_experience_years",
        }
        if action in edit_steps:
            return step_update(form, edit_steps[action])
        if action == "job-edit-review" and form["job_draft"] != form["job_item"]:
            return step_update(form, "job_owned_review")
    if step == "job_owned_company_name" and action == "job-company-clear":
        return patch_owned_draft(form, company_name=None)
    if step == "job_owned_salary_text" and action == "job-salary-skip":
        return patch_owned_draft(form, salary_text=None)
    if action == "back":
        previous = {
            "job_owned_edit": "job_owned_card",
            "job_owned_title": "job_owned_edit",
            "job_owned_company_name": "job_owned_edit",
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
            ("jobs_company_name", "job-edit-company"),
            ("rental_edit_description", "job-edit-description"),
            ("jobs_label_salary", "job-edit-salary"),
            ("jobs_label_schedule", "job-edit-schedule"),
            ("jobs_label_experience", "job-edit-experience"),
        ]
        if draft.get("work_mode") == "remote":
            actions[0] = ("jobs_remote_scope_prompt", "job-edit-place")
        if draft != form["job_item"]:
            actions.append(("rental_save_mine", "job-edit-review"))
    elif step == "job_owned_review":
        actions = [("confirm", "job-edit-confirm")]
    elif step == "job_owned_work_schedule":
        return text + "\n\n" + t("jobs_schedule_choose_or_enter", lang), schedule_choice_rows(form, button)
    else:
        prompt = {
            "job_owned_title": "jobs_enter_title",
            "job_owned_company_name": "jobs_enter_company",
            "job_owned_description": "jobs_enter_description",
            "job_owned_salary_text": "jobs_enter_salary",
            "job_owned_experience_years": "jobs_enter_experience",
            "job_owned_pending": "rental_mine_refresh",
        }[step]
        text += "\n\n" + t(prompt, lang)
        actions = [("jobs_skip_salary", "job-salary-skip")] if step == "job_owned_salary_text" else []
    if step == "job_owned_company_name" and draft.get("company_name"):
        actions.append(("jobs_remove_company", "job-company-clear"))
    return text, [job_button(form, button, key, action) for key, action in actions]


async def change_owned_job(form, *, app, bot, event_update, withdraw):
    item = form["job_item"]
    draft = form.get("job_draft")
    fields = None if withdraw else {key: draft.get(key) for key in OWNED_FIELDS}
    if fields is not None:
        if "company_name" in draft:
            fields["company_name"] = draft["company_name"]
        if "work_schedule_code" in draft:
            fields["work_schedule_code"] = draft["work_schedule_code"]
        fields["work_mode"] = draft.get("work_mode", "office")
        if fields["work_mode"] == "remote" and draft.get("remote_scope"):
            fields["remote_scope"] = draft["remote_scope"]
            fields["remote_country_id"] = draft.get("remote_country_id")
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

# MARKETPLACE_DIRECT_SEARCH_ENTRY_V1

# MARKETPLACE_VACANCY_SEARCH_MODES_V1

# MARKETPLACE_VACANCY_ROLE_QUERY_V1

# MARKETPLACE_JOB_CITY_PHRASE_V1

# MARKETPLACE_JOB_HYBRID_TELEGRAM_V1

# MARKETPLACE_JOB_REMOTE_GEOGRAPHY_TELEGRAM_V1

# MARKETPLACE_JOB_SALARY_AND_DATE_V1

# MARKETPLACE_JOB_COMPANY_V1

# MARKETPLACE_JOB_SCHEDULE_TELEGRAM_V1

# MARKETPLACE_JOB_SALARY_FILTER_TELEGRAM_V1

# MARKETPLACE_JOB_SCHEDULE_CHOICE_TELEGRAM_V1

# MARKETPLACE_SEARCH_RESULTS_HEADER_V1
