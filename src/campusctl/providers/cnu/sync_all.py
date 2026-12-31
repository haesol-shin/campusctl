"""One CNU session for serial, course-bound domain collection."""

from __future__ import annotations

import json
import re
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from campusctl import browser
from campusctl.catalog import _validate_catalog as validate_lecture_catalog
from campusctl.catalog import catalog_path, merge_catalog, read_catalog, write_catalog
from campusctl.domain_catalog import _validate_catalog as validate_domain_catalog
from campusctl.domain_catalog import (
    domain_catalog_path,
    mark_enrollment_unknown,
    merge_domain_catalog,
    read_domain_catalog,
    write_domain_catalog,
)
from campusctl.envelope import CampusError
from campusctl.providers.cnu import assignments, lecture_files, materials, notices
from campusctl.providers.cnu.course_context import (
    _TOPBAR_COURSE_JS,
    COURSE_MENU_TIMEOUT_MS,
    _css_string,
    _wait_for_topbar_course_id,
)
from campusctl.providers.cnu.courses import (
    COURSE_LINK_SELECTOR,
    EXTRACT_COURSES_JS,
    parse_courses,
    read_roster,
    select_term,
)
from campusctl.providers.cnu.login import MY_LECTURE_URL, ensure_logged_in
from campusctl.providers.cnu.readiness import provider_origin, wait_page_ready
from campusctl.providers.cnu.roster_diagnostics import (
    capture_roster_failure,
    start_roster_requests,
    stop_roster_requests,
)
from campusctl.providers.cnu.sync import COURSE_ROOM_URL_ANCHOR, _merge_health, collect_lectures_rows
from campusctl.sync import DomainOutcome

_SECTION_PATH = {
    "lectures": "/std/course",
    "assignments": "/std/task",
    "notices": "/std/notice",
    "materials": "/std/archive",
}
_PAGE_KIND = {
    "lectures": "lecture",
    "assignments": "assignments",
    "notices": "notices",
    "materials": "archive",
}

_SELECTION_PATH = "/api/v1/course/addSessionCourseInfo"


def _error_detail(error: Exception) -> str:
    """Expose a stable error kind without leaking browser URLs or response payloads."""
    if isinstance(error, CampusError):
        if error.code == "browser-timeout":
            match = re.fullmatch(r"Timed out while ([A-Za-z ]+)\.", error.message)
            if match is not None:
                return f"{match[1]} timed out"
        return error.code
    return type(error).__name__


@dataclass(slots=True)
class _Stage:
    rows: list[dict[str, Any]] = field(default_factory=list)
    successful: set[str] = field(default_factory=set)
    failures: list[dict[str, str]] = field(default_factory=list)
    errors: list[CampusError] = field(default_factory=list)
    outside_rows: list[dict[str, Any]] = field(default_factory=list)
    # Courses whose rows are published although one part of them is stale.
    incomplete: list[dict[str, str]] = field(default_factory=list)

    def partial(self, domain: str, course: dict[str, Any], error: Exception) -> None:
        reason = "course-sync-failed"
        if isinstance(error, CampusError) and error.code == "item-identity-missing":
            reason = error.code
        self.incomplete.append({"course_id": course["course_id"], "label": course["label"], "reason": reason})
        detail = error.message if isinstance(error, CampusError) else f"lecture files: {type(error).__name__}"
        self.errors.append(
            CampusError(
                reason,
                f"{domain} sync failed for {course['label']} ({course['course_id']}) at {detail}",
                "Check the course in the LMS and retry sync.",
                "error",
            )
        )

    def fail(
        self, domain: str, course: dict[str, Any], step: str, error: Exception | None = None, detail: str | None = None
    ) -> None:
        if course["course_id"] in self.successful or any(
            failed["course_id"] == course["course_id"] for failed in self.failures
        ):
            return
        reason = "course-sync-failed"
        if isinstance(error, CampusError) and error.code in {
            "item-identity-missing",
            "notice-identity-ambiguous",
            "notice-board-paginated",
        }:
            reason = error.code
        self.failures.append({"course_id": course["course_id"], "label": course["label"], "reason": reason})
        detail = _error_detail(error) if error is not None else detail or "prerequisite unavailable"
        self.errors.append(
            CampusError(
                reason,
                f"{domain} sync failed for {course['label']} ({course['course_id']}) at {step}: {detail}",
                "Check the course in the LMS and retry sync.",
                "error",
            )
        )


async def _roster(page: Any, root: Path, headless: bool, domain: str, terms: list[str]) -> list[dict[str, Any]]:
    trace = start_roster_requests(page, headless=headless)

    async def read() -> list[dict[str, Any]]:
        trace.step = "evaluate"
        with browser.profile_span("extract", domain=domain):
            raw = await browser.bounded(
                page.evaluate(EXTRACT_COURSES_JS), browser.PROTOCOL_TIMEOUT_SECONDS, "extracting course roster"
            )
        trace.step = "parse"
        if not isinstance(raw, list) or not raw or any(not isinstance(item, dict) for item in raw):
            raise ValueError("Roster was not completely rendered")
        roster = parse_courses(raw)
        if len(roster) != len(raw):
            raise ValueError("Roster contains duplicate or unaddressable courses")
        return roster

    try:
        try:
            with browser.profile_span("roster", domain=domain):
                with browser.profile_span("document-commit", wait_kind="navigation", domain=domain):
                    await browser.bounded(
                        page.goto(MY_LECTURE_URL, wait_until="commit"),
                        browser.PROTOCOL_TIMEOUT_SECONDS,
                        "opening course roster",
                    )
                trace.step = "wait"
                await wait_page_ready(page, "roster", domain=domain)
                return await read_roster(page, terms, read)
        except Exception as error:
            await capture_roster_failure(
                page, operation=f"{domain}.sync", step=trace.step, elapsed_s=trace.elapsed_s, root=root
            )
            # A term failure already names the term; its code alone would not.
            term_failure = isinstance(error, CampusError) and error.code == "course-discovery-failed"
            raise CampusError(
                "course-discovery-failed",
                f"{domain} roster {trace.step}: {error.message if term_failure else _error_detail(error)}",
                error.remediation if term_failure else "Retry the sync.",
                "error",
            ) from None
    finally:
        stop_roster_requests(page)


async def _select_course(page: Any, course: dict[str, Any], ordinal: int, domain: str) -> None:
    """Prove the selected course from its committed entry page, not the navigating POST body."""
    frame = page.main_frame
    sequence = 0
    requests: list[tuple[int, Any]] = []
    documents: list[tuple[int, Any]] = []
    commits = 0

    def on_request(request: Any) -> None:
        nonlocal sequence
        sequence += 1
        path = urlsplit(request.url).path
        if path == _SELECTION_PATH and request.method == "POST":
            requests.append((sequence, request))
        elif path == "/std/lecture" and request.resource_type == "document" and request.frame is frame:
            documents.append((sequence, request))

    def on_navigate(committed_frame: Any) -> None:
        nonlocal commits
        if committed_frame is frame and urlsplit(frame.url).path == "/std/lecture":
            commits += 1

    if term := course.get("term"):
        await select_term(page, term)
    page.on("request", on_request)
    page.on("framenavigated", on_navigate)
    try:
        with (
            browser.profile_span("course-selection", domain=domain, course=ordinal),
            browser.profile_span("wait", wait_kind="action", domain=domain, course=ordinal),
        ):
            await browser.bounded(
                page.click(f'[data-act="moveLecture"][data-courseid={_css_string(course["course_id"])}]'),
                browser.PROTOCOL_TIMEOUT_SECONDS,
                "selecting a roster course",
            )
        browser.profile_count("course_selections")
        proof_started = browser.profile_check_start()
        await wait_page_ready(
            page, "course-entry", expected_course_id=course["course_id"], domain=domain, ordinal=ordinal
        )
        topbar_id = await page.evaluate(_TOPBAR_COURSE_JS)
        if (
            commits != 1
            or len(requests) != 1
            or len(documents) != 1
            or requests[0][0] >= documents[0][0]
            or urlsplit(frame.url).path != "/std/lecture"
            or topbar_id != course["course_id"]
        ):
            browser.profile_diagnostic(
                "course-identity",
                started=proof_started,
                bound_ns=COURSE_MENU_TIMEOUT_MS * 1_000_000,
                domain=domain,
                course=ordinal,
                page_kind="course-entry",
                counts={
                    "selection_requests": len(requests),
                    "entry_documents": len(documents),
                    "entry_commits": commits,
                },
                states={
                    "ids_match": topbar_id == course["course_id"],
                    "route_match": urlsplit(frame.url).path == "/std/lecture",
                },
            )
            raise ValueError("Course entry does not match its roster selection")
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("framenavigated", on_navigate)


async def _return_to_roster(page: Any) -> None:
    with browser.profile_labels(page_kind="roster", domain=None):
        with browser.profile_span("document-commit", wait_kind="navigation"):
            previous = page.main_frame.url
            await browser.bounded(
                page.goto(MY_LECTURE_URL, wait_until="commit", referer=previous),
                browser.PROTOCOL_TIMEOUT_SECONDS,
                "returning to the roster",
            )
        await wait_page_ready(page, "roster")


async def _section(
    page: Any,
    ordinal: int,
    domain: str,
    course: dict[str, Any],
    courses: list[dict[str, Any]],
    todo: dict[str, list[dict[str, Any]]],
    weeks: dict[str, list[lecture_files.Lecture]] | None,
) -> list[dict[str, Any]]:
    """Collect one domain. A lecture section fills ``weeks`` so materials can skip a second visit."""
    with browser.profile_labels(domain=domain, course=ordinal, page_kind=_PAGE_KIND[domain]):
        menu = {
            "lectures": COURSE_ROOM_URL_ANCHOR,
            "assignments": 'a[href="/std/task"]',
            "notices": 'a[href="/std/notice"]',
            "materials": 'a[href="/std/archive"]',
        }[domain]
        check_started = browser.profile_check_start()
        current_url = page.main_frame.url
        current = urlsplit(current_url)
        if (current.scheme, current.netloc) != provider_origin() or current.path not in {
            "/std/lecture",
            "/std/course",
            "/std/task",
            "/std/notice",
            "/std/archive",
        }:
            browser.profile_diagnostic(
                "page-readiness",
                started=check_started,
                bound_ns=COURSE_MENU_TIMEOUT_MS * 1_000_000,
                states={"route_match": False},
            )
            raise ValueError("Section menu is not on a verified course page")
        with browser.profile_span("dom-ready", wait_kind="selector"):
            try:
                await browser.bounded(
                    page.wait_for_selector(menu, state="attached"),
                    browser.PROTOCOL_TIMEOUT_SECONDS,
                    "waiting for the section menu",
                )
            except Exception:
                browser.profile_diagnostic(
                    "page-readiness",
                    started=check_started,
                    bound_ns=int(browser.PROTOCOL_TIMEOUT_SECONDS * 1_000_000_000),
                    states={"route_match": True},
                )
                raise
        check_started = browser.profile_check_start()
        topbar_id = await _wait_for_topbar_course_id(page)
        if topbar_id != course["course_id"]:
            browser.profile_diagnostic(
                "course-identity",
                started=check_started,
                bound_ns=COURSE_MENU_TIMEOUT_MS * 1_000_000,
                states={"ids_match": False, "route_match": page.main_frame.url == current_url},
            )
            raise ValueError("Section menu belongs to another course")
        if page.main_frame.url != current_url:
            browser.profile_diagnostic(
                "page-readiness",
                started=check_started,
                bound_ns=COURSE_MENU_TIMEOUT_MS * 1_000_000,
                states={"route_match": False, "ids_match": True},
            )
            raise ValueError("Section menu left the verified course page")
        if domain == "lectures":
            window = None if weeks is None else lecture_files.arm_week_list(page)
            try:
                with (
                    browser.profile_span("document-commit", wait_kind="navigation"),
                    browser.profile_span("wait", wait_kind="action"),
                ):
                    await browser.bounded(
                        page.click(COURSE_ROOM_URL_ANCHOR), browser.PROTOCOL_TIMEOUT_SECONDS, "opening lecture section"
                    )
                rows = await collect_lectures_rows(page, course, ordinal=ordinal)
                if window is not None:
                    # Only a shortcut: materials revisits the room and reports any failure there.
                    with suppress(Exception):
                        weeks[course["course_id"]] = await lecture_files.read_week_list(window, course["course_id"])
                return rows
            finally:
                if window is not None:
                    window.close()
        if domain == "assignments":
            capture = assignments.arm_assignment_capture(page)
            with (
                browser.profile_span("document-commit", wait_kind="navigation"),
                browser.profile_span("wait", wait_kind="action"),
            ):
                await assignments.open_assignment_section(
                    page, lambda: page.click('a[href="/std/task"]'), capture=capture
                )
            return await assignments.collect_assignment_rows(page, course, capture=capture)
        if domain == "notices":
            capture = notices.arm_notice_capture(page)
            with (
                browser.profile_span("document-commit", wait_kind="navigation"),
                browser.profile_span("wait", wait_kind="action"),
            ):
                await notices.open_notice_section(page, lambda: page.click('a[href="/std/notice"]'), capture=capture)
            return await notices.collect_notice_rows(
                page, course, capture=capture, courses=courses, todo_rows=todo[course["course_id"]]
            )
        capture = await materials.arm_materials_capture(page)
        with (
            browser.profile_span("document-commit", wait_kind="navigation"),
            browser.profile_span("wait", wait_kind="action"),
        ):
            await materials.open_materials_section(page, lambda: page.click('a[href="/std/archive"]'), capture=capture)
        return await materials.collect_materials_rows(page, course, capture=capture)


async def _todo(
    page: Any,
    courses: list[dict[str, Any]],
    selected_course_id: str | None,
    outside_courses: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], set[str], int]:
    capture = await notices.open_notice_todo(page)
    return await notices.collect_notice_todo(
        page, courses, capture=capture, selected_course_id=selected_course_id, outside_courses=outside_courses
    )


def _previous_outside_courses(root: Path, roster: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Courses of the previous notices catalog that are no longer enrolled, e.g. after a term change."""
    try:
        previous = read_domain_catalog("notices", domain_catalog_path("notices", root))
    except CampusError:
        return []
    enrolled = {course["course_id"] for course in roster}
    return [
        course
        for course in previous["courses"]
        if isinstance(course, dict)
        and isinstance(course.get("course_id"), str)
        and isinstance(course.get("label"), str)
        and course["course_id"] not in enrolled
    ]


def _previous_lecture_files(root: Path) -> dict[str, list[dict[str, Any]]]:
    """Lecture file rows of the previous materials catalog, per course."""
    try:
        previous = read_domain_catalog("materials", domain_catalog_path("materials", root))
    except CampusError:
        return {}
    rows: dict[str, list[dict[str, Any]]] = {}
    for row in previous["materials"]:
        if isinstance(row, dict) and row.get("source") == "lecture":
            rows.setdefault(row["course"]["id"], []).append(row)
    return rows


def _stage_catalog(
    domain: str, stage: _Stage, roster: list[dict[str, Any]], selected_course_id: str | None, root: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    if domain == "lectures":
        target = catalog_path(root)
        previous = read_catalog(target) if target.exists() else None
        if selected_course_id is None and not stage.failures and previous is not None:
            enrolled = {course["course_id"] for course in roster}
            previous = {
                **previous,
                "courses": [course for course in previous["courses"] if course["course_id"] in enrolled],
                "lectures": [row for row in previous["lectures"] if row["course"]["id"] in enrolled],
            }
        successful = [course for course in roster if course["course_id"] in stage.successful]
        with browser.profile_span("merge", domain=domain):
            merged = merge_catalog(
                previous, successful, stage.rows, failed_course_ids={entry["course_id"] for entry in stage.failures}
            )
            _merge_health(merged, previous, roster, stage.failures, selected_course_id)
    else:
        target = domain_catalog_path(domain, root)
        try:
            previous = read_domain_catalog(domain, target)
        except CampusError as error:
            if error.code != "catalog-missing":
                raise
            previous = None
        with browser.profile_span("merge", domain=domain):
            merged = merge_domain_catalog(
                domain,
                previous,
                roster,
                stage.rows,
                successful_course_ids=stage.successful,
                failed_courses=stage.failures,
                selected_course_id=selected_course_id,
                outside_rows=stage.outside_rows if domain == "notices" else None,
            )
        if stage.incomplete:
            merged["failed_courses"] = [*merged["failed_courses"], *stage.incomplete]
    if domain == "lectures":
        validate_lecture_catalog(merged, catalog_path(root))
    else:
        validate_domain_catalog(domain, merged, domain_catalog_path(domain, root))
    json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
    if domain == "notices":
        result_failures = merged["failed_courses"]
    elif domain == "lectures":
        result_failures = [{"course_id": item["course_id"], "label": item["label"]} for item in stage.failures]
    else:
        result_failures = [*stage.failures, *stage.incomplete]
    return merged, {
        "courses": len(stage.successful) - len(stage.incomplete),
        domain: len(stage.rows),
        **(
            {"incomplete": sum(row["completion"] == "incomplete" for row in stage.rows)} if domain == "lectures" else {}
        ),
        "failed_courses": result_failures,
        "catalog": {"generated_at": merged["generated_at"], "enrollment_state": merged["enrollment_state"]},
    }


async def sync_all(  # noqa: C901
    config: dict[str, Any],
    root: Path,
    domains: tuple[str, ...],
    course_id: str | None,
    *,
    headless: bool = False,
    course_snapshot: dict[str, Any] | None = None,
) -> dict[str, DomainOutcome]:
    """Collect once and publish only after the browser has closed under its lock."""
    from campusctl.catalog_view import DOMAINS, assert_course_snapshot_current

    if (
        not domains
        or len(set(domains)) != len(domains)
        or tuple(domain for domain in DOMAINS if domain in domains) != domains
    ):
        raise CampusError(
            "unsupported-domain", "Unknown or duplicate sync domain.", "Use a supported --only subset.", "user-action"
        )
    staged = {domain: _Stage() for domain in domains}
    operation = f"{domains[0]}.sync"
    roster: list[dict[str, Any]] | None = None
    session_step = "browser open"
    discovery_failed = False
    with browser.session_lock(config, data_dir=root):
        if course_snapshot is not None:
            try:
                assert_course_snapshot_current(root, course_snapshot)
            except CampusError as error:
                raise CampusError(
                    error.code,
                    f"{domains[0]} catalog snapshot: {_error_detail(error)}",
                    error.remediation,
                    error.status,
                ) from None
        try:
            async with browser.open_session(
                config, data_dir=root, headless=headless, operation=operation, require_owned_page=True
            ) as session:
                page = session.page
                session_step = "authentication"
                with browser.profile_span("auth", domain=domains[0]):
                    await ensure_logged_in(
                        page, config, target_url=MY_LECTURE_URL, expected_selector=COURSE_LINK_SELECTOR
                    )
                session_step = "SSO settling"
                await browser.settle_sso_popups(session, domain=domains[0])
                session_step = "roster discovery"
                try:
                    with browser.profile_labels(page_kind="roster", domain=domains[0], course=None):
                        roster = await _roster(
                            page, root, headless, domains[0], config.get("sync", {}).get("terms", [])
                        )
                except CampusError as error:
                    if error.code == "course-discovery-failed":
                        discovery_failed = True
                    raise
                selected_courses = [
                    course for course in roster if course_id is None or course["course_id"] == course_id
                ]
                if not selected_courses and course_id is not None:
                    raise CampusError(
                        "course-not-found",
                        f"{domains[0]} roster lookup: the requested course ID was not found among enrolled courses.",
                        "Check the course ID and retry.",
                        "user-action",
                    )
                todo_rows: dict[str, list[dict[str, Any]]] = {}
                todo_failures: set[str] = set()
                todo_error: Exception | None = None
                todo_detail: str | None = None
                outside_courses: list[dict[str, Any]] = []
                if "notices" in domains:
                    session_step = "todo snapshot"
                    try:
                        with browser.profile_labels(page_kind="todo", domain="notices", course=None):
                            outside_courses = _previous_outside_courses(root, roster)
                            todo_rows, todo_failures, unknown_rows = await _todo(
                                page, roster, course_id, outside_courses
                            )
                        if unknown_rows:
                            todo_detail = (
                                f"{unknown_rows} to-do rows had a label matching no enrolled or previous course"
                            )
                        enrolled_ids = {course["course_id"] for course in roster}
                        for outside in outside_courses:
                            if outside["course_id"] in todo_failures:
                                staged["notices"].fail(
                                    "notices",
                                    outside,
                                    "todo extraction",
                                    detail="to-do rows of a finished course were malformed or duplicated",
                                )
                        staged["notices"].outside_rows = [
                            row
                            for cid, rows in todo_rows.items()
                            if cid not in enrolled_ids and cid not in todo_failures
                            for row in rows
                        ]
                    except Exception as error:
                        # A failed global read cannot attest to any selected notice board.
                        todo_error = error
                        todo_failures = {item["course_id"] for item in selected_courses}
                    try:
                        await _return_to_roster(page)
                    except Exception as error:
                        raise CampusError(
                            "course-sync-failed",
                            f"{domains[0]} roster return: {_error_detail(error)}",
                            "Retry sync after the course page settles.",
                            "error",
                        ) from None
                selected_before = False
                previous_files = _previous_lecture_files(root) if "materials" in domains else {}
                weeks: dict[str, list[lecture_files.Lecture]] | None = {} if "materials" in domains else None
                session_step = "course traversal"
                for ordinal, course in enumerate(selected_courses, 1):
                    if selected_before:
                        try:
                            await _return_to_roster(page)
                        except Exception as error:
                            raise CampusError(
                                "course-sync-failed",
                                f"{domains[0]} roster return: {_error_detail(error)}",
                                "Retry sync after the course page settles.",
                                "error",
                            ) from None
                    try:
                        with browser.profile_labels(page_kind="course-entry", domain=domains[0], course=ordinal):
                            await _select_course(page, course, ordinal, domains[0])
                    except Exception as error:
                        for domain in domains:
                            staged[domain].fail(domain, course, "course selection", error)
                        # No course data is trusted until its committed entry proves identity.
                        # Returning to the roster before the next selection is the recovery gate.
                        selected_before = True
                        continue
                    selected_before = True
                    for domain_index, domain in enumerate(domains):
                        if domain == "notices" and course["course_id"] in todo_failures:
                            staged[domain].fail(domain, course, "todo extraction", todo_error, todo_detail)
                            continue
                        try:
                            rows = await _section(page, ordinal, domain, course, roster, todo_rows, weeks)
                        except Exception as error:
                            try:
                                path = urlsplit(page.main_frame.url).path
                            except Exception:
                                path = ""
                            if path != _SECTION_PATH[domain] and (domain != "lectures" or path != "/std/lecture"):
                                for pending in domains[domain_index:]:
                                    staged[pending].fail(pending, course, "section navigation", error)
                                # The current document cannot establish course identity. Restore
                                # the roster before attempting another enrolled course.
                                break
                            staged[domain].fail(domain, course, "section extraction", error)
                        else:
                            if domain == "materials":
                                held = previous_files.get(course["course_id"], [])
                                try:
                                    with browser.profile_labels(domain=domain, course=ordinal, page_kind="lecture"):
                                        rows += await lecture_files.collect_lecture_rows(
                                            page, course, held, weeks.get(course["course_id"])
                                        )
                                except lecture_files.IncompleteLectureFiles as error:
                                    rows += error.rows
                                    staged[domain].partial(domain, course, error)
                                except Exception as error:
                                    rows += held
                                    staged[domain].partial(domain, course, error)
                            staged[domain].successful.add(course["course_id"])
                            staged[domain].rows.extend(rows)
        except CampusError as error:
            if error.code in {"course-not-found", "course-discovery-failed", "course-sync-failed"}:
                raise
            raise CampusError(
                error.code, f"{domains[0]} {session_step}: {_error_detail(error)}", error.remediation, error.status
            ) from None
        except Exception as error:
            raise CampusError(
                "course-sync-failed",
                f"{domains[0]} {session_step}: {_error_detail(error)}",
                "Check the LMS session and retry sync.",
                "error",
            ) from None
        finally:
            if discovery_failed and course_id is None:
                for domain in domains:
                    if domain == "lectures":
                        from campusctl.providers.cnu.sync import _mark_enrollment_unknown

                        _mark_enrollment_unknown(root)
                    else:
                        mark_enrollment_unknown(domain, root)
        if roster is None:
            raise CampusError("course-discovery-failed", f"{domains[0]} roster unavailable.", None, "error")
        prepared: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for domain in domains:
            try:
                prepared[domain] = _stage_catalog(domain, staged[domain], roster, course_id, root)
            except Exception as error:
                code = error.code if isinstance(error, CampusError) else "course-sync-failed"
                status = error.status if isinstance(error, CampusError) else "error"
                remediation = (
                    error.remediation if isinstance(error, CampusError) else "Check catalog data and retry sync."
                )
                outcomes = {pending: DomainOutcome(status="not-started") for pending in domains}
                outcomes[domain] = DomainOutcome(
                    errors=[
                        CampusError(code, f"{domain} catalog preparation: {_error_detail(error)}", remediation, status)
                    ],
                    status=status,
                )
                return outcomes
        outcomes: dict[str, DomainOutcome] = {}
        for index, domain in enumerate(domains):
            merged, result = prepared[domain]
            try:
                with browser.profile_span("serialize-write", domain=domain):
                    if domain == "lectures":
                        write_catalog(merged, catalog_path(root))
                    else:
                        write_domain_catalog(domain, merged, domain_catalog_path(domain, root))
            except (CampusError, OSError):
                failure = CampusError(
                    "catalog-write-failed",
                    f"{domain} catalog publication failed at serialize-write.",
                    "Check catalog storage and retry sync.",
                    "error",
                )
                outcomes[domain] = DomainOutcome(errors=[failure], status="error")
                outcomes.update({pending: DomainOutcome(status="not-started") for pending in domains[index + 1 :]})
                return outcomes
            outcomes[domain] = DomainOutcome(result, staged[domain].errors)
        return outcomes


async def sync_one(
    config: dict[str, Any],
    root: Path,
    domain: str,
    course_id: str | None,
    *,
    headless: bool = False,
) -> tuple[dict[str, Any], list[CampusError]]:
    """Preserve standalone provider signatures while sharing course traversal."""
    outcome = (await sync_all(config, root, (domain,), course_id, headless=headless))[domain]
    if outcome.status == "error" and outcome.errors and not outcome.result:
        raise outcome.errors[0]
    return outcome.result, outcome.errors
