"""Course discovery, term selection and normalization for the CNU LMS."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from campusctl.browser import PROTOCOL_TIMEOUT_SECONDS, bounded, finish_response, profile_span
from campusctl.envelope import CampusError
from campusctl.wait_clock import current_clock

from .course_context import COURSE_MENU_TIMEOUT_MS, SECTION_RESPONSE_TIMEOUT_MS, _css_string
from .roster_diagnostics import current_roster_requests

COURSE_LINK_SELECTOR = '[data-act="moveLecture"]'
_TERM_RESPONSE_PATH = "/api/v1/course/getStdMyCourseList"
_TERM_QUIET_SECONDS = 0.5
_TERM_LINKS_JS = """() => [...document.querySelectorAll('[data-act="moveLecture"]')].map(el =>
    [el.getAttribute('data-courseid'), el.getAttribute('data-termyear'), el.getAttribute('data-termcd')])"""
# The term link stays hidden until its menu is opened, so a pointer click would time out.
_CLICK_TERM_JS = """selector => {
    const link = document.querySelector(selector);
    link?.click();
    return !!link;
}"""
EXTRACT_COURSES_JS = r"""() => {
    const courses = [];
    const seen = new Set();
    document.querySelectorAll('[data-act="moveLecture"]').forEach((el) => {
        const courseId = el.getAttribute('data-courseid');
        if (!courseId || seen.has(courseId)) return;
        seen.add(courseId);
        courses.push({
            course_id: courseId,
            label: el.getAttribute('data-coursenm'),
            class_no: el.getAttribute('data-classno')
        });
    });
    return courses;
}"""


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def term_field(course: dict) -> dict[str, str]:
    """The ``term`` entry a row's course carries when the course was read through the term list."""
    term = course.get("term")
    return {"term": term} if term else {}


def _term_failed(term: str, detail: str) -> CampusError:
    return CampusError(
        "course-discovery-failed",
        f"Could not select term {term}: {detail}.",
        "Check [sync] terms in the configuration and retry.",
        "error",
    )


async def _rendered_term_ids(page: Any, term: str) -> frozenset[str] | None:
    """Course IDs on the roster, or None unless it is non-empty and wholly of ``term``."""
    year, code = term.split("/")
    links = await bounded(page.evaluate(_TERM_LINKS_JS), PROTOCOL_TIMEOUT_SECONDS, "reading the roster term")
    if not links or any(link_year != year or link_code != code for _, link_year, link_code in links):
        return None
    return frozenset(course_id for course_id, _, _ in links)


async def select_term(page: Any, term: str) -> None:
    """Show ``term`` on a ready roster and prove the redrawn courses belong to it.

    The page's own term label changes before the roster does, so only the list response
    and the settled course links count as proof.
    """
    await bounded(
        page.wait_for_selector(COURSE_LINK_SELECTOR, state="attached"),
        PROTOCOL_TIMEOUT_SECONDS,
        "waiting for CNU course links",
    )
    shown = await bounded(_rendered_term_ids(page, term), PROTOCOL_TIMEOUT_SECONDS, "reading the term roster")
    if shown is not None:
        return

    requests: list[Any] = []
    responses: list[Any] = []
    received = asyncio.Event()

    def on_request(request: Any) -> None:
        if urlsplit(request.url).path == _TERM_RESPONSE_PATH:
            requests.append(request)

    def on_response(response: Any) -> None:
        if any(request is response.request for request in requests):
            responses.append(response)
            received.set()

    async def settle() -> None:
        clock = current_clock()
        signature: frozenset[str] | None = None
        unchanged_since = 0.0
        while True:
            course_ids = await _rendered_term_ids(page, term)
            now = clock.now()
            if course_ids != signature:
                signature, unchanged_since = course_ids, now
            elif course_ids is not None and now - unchanged_since >= _TERM_QUIET_SECONDS:
                return
            await clock.sleep(0.05)

    page.on("request", on_request)
    page.on("response", on_response)
    try:
        menu = f'a[data-act="selectYearTerm"][data-val={_css_string(term)}]'
        if not await bounded(page.evaluate(_CLICK_TERM_JS, menu), PROTOCOL_TIMEOUT_SECONDS, "selecting a term"):
            raise _term_failed(term, "it is not in the term menu")
        with profile_span("response-completion", wait_kind="response"):
            await bounded(received.wait(), SECTION_RESPONSE_TIMEOUT_MS / 1000, "waiting for the term roster")
            response = responses[0]
            if (
                response.status != 200
                or await bounded(
                    finish_response(response), SECTION_RESPONSE_TIMEOUT_MS / 1000, "finishing the term roster"
                )
                is not None
            ):
                raise _term_failed(term, "the roster request did not succeed")
        await bounded(settle(), COURSE_MENU_TIMEOUT_MS / 1000, "waiting for the term courses")
        if len(requests) != 1 or len(responses) != 1:
            raise _term_failed(term, "the roster was requested more than once")
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)


async def read_roster(page: Any, terms: list[str], read: Callable[[], Awaitable[list[dict]]]) -> list[dict]:
    """Join the roster of every listed term; with no list, ``read`` the roster as shown.

    Any unreadable term fails the whole roster, because a partial one looks like courses that left.
    """
    if not terms:
        return await read()
    courses: list[dict] = []
    seen: set[str] = set()
    trace = current_roster_requests(page)
    for term in terms:
        if trace is not None:
            trace.step = "term-selection"
        try:
            await select_term(page, term)
            rendered = await read()
            if any(course["course_id"] in seen for course in rendered):
                raise _term_failed(term, "a course is also listed in another term")
        except Exception as error:
            # Only CampusError text is known to be free of URLs and response payloads.
            detail = error.message if isinstance(error, CampusError) else type(error).__name__
            raise CampusError(
                "course-discovery-failed",
                f"The roster of term {term} could not be read: {detail}",
                "Check [sync] terms in the configuration and retry.",
                "error",
            ) from None
        seen.update(course["course_id"] for course in rendered)
        courses.extend({**course, "term": term} for course in rendered)
    return courses


def parse_courses(raw: list[dict]) -> list[dict]:
    """Return normalized course catalog records, preserving DOM order."""
    courses = []
    seen: set[str] = set()
    for row in raw:
        course_id = _text(row.get("course_id"))
        if not course_id or course_id in seen:
            continue
        seen.add(course_id)
        label = _text(row.get("label")) or course_id
        class_no = _text(row.get("class_no")) or None
        courses.append({"course_id": course_id, "label": label, "class_no": class_no})
    return courses


async def discover_courses(page: object, config: dict) -> list[dict]:
    from .login import ensure_logged_in

    trace = current_roster_requests(page)

    with profile_span("auth", domain="lectures"):
        await ensure_logged_in(page, config)
    if trace is not None:
        trace.step = "wait"
    with profile_span("roster", domain="lectures"):
        with profile_span("dom-ready", wait_kind="selector", domain="lectures"):
            await bounded(
                page.wait_for_selector(
                    COURSE_LINK_SELECTOR,
                    state="attached",
                    timeout=int(PROTOCOL_TIMEOUT_SECONDS * 1000),
                ),
                PROTOCOL_TIMEOUT_SECONDS,
                "waiting for CNU course links",
            )

        async def read() -> list[dict]:
            if trace is not None:
                trace.step = "evaluate"
            with profile_span("extract", domain="lectures"):
                raw = await bounded(
                    page.evaluate(EXTRACT_COURSES_JS),
                    PROTOCOL_TIMEOUT_SECONDS,
                    "extracting CNU courses",
                )
            if trace is not None:
                trace.step = "parse"
            return parse_courses(raw)

        return await read_roster(page, config.get("sync", {}).get("terms", []), read)
