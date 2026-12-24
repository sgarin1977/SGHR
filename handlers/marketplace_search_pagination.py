"""Restore marketplace result pages with the cursors issued by the API."""
from services.construction.construction_api_client import ConstructionApiClientError


def restore_search_pages(value):
    if (
        isinstance(value, list) and value and value[0] is None
        and all(isinstance(cursor, str) and 0 < len(cursor) <= 128 for cursor in value[1:])
    ):
        return list(value)
    return [None]


async def load_marketplace_result_page(form, fetch_page):
    pages = form["pages"]
    can_reset = bool(form.get("direct_search") and pages[-1] is not None)
    try:
        page = await fetch_page(pages)
    except ConstructionApiClientError as error:
        if not can_reset or error.code != "invalid_cursor":
            raise
    else:
        if page.data or not can_reset:
            return page

    first_page = await fetch_page([None])
    form["pages"] = [None]
    return first_page
