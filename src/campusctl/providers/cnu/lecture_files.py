"""Reference files attached to lectures, read through the course room's lecture viewer.

The week list the room loads carries each lecture's file count. Only a lecture whose count the
catalog does not already hold is opened. The viewer's video is never started.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from campusctl.attachment_policy import (
    ALLOWED_EXTENSIONS,
    MAX_ATTACHMENT_BYTES,
    FetchedAttachment,
    RequestPolicy,
    ResponseValidator,
)
from campusctl.browser import PROTOCOL_TIMEOUT_SECONDS, bounded, profile_span
from campusctl.envelope import CampusError
from campusctl.identity import lecture_material_entity_id

from .course_context import _TOPBAR_COURSE_JS, COURSE_MENU_SELECTOR, _css_string
from .courses import term_field
from .materials import _TRAILING_VIEW, _RequestWindow
from .player_preview import PLAYER_CLOSE_SELECTOR, PREVIEW_MODAL_SELECTOR, _expand_row_through_ui
from .player_types import _visible_locator
from .readiness import wait_page_ready
from .selected_file_policy import SelectedFileDenied, bind_lecture_file_url

_WEEK_LIST = "/api/v1/week/getStdWeekList"
_WEEK_LEARNING = "/api/v1/week/getWeekLearning"
_LOADING = "#loadingModal"
_ATTACH_BUTTON = "#btnPreviewAttachFile"
_ATTACH_POPUP = "#attachFilePop"
# The LMS loading overlay has covered the viewer's controls for more than 7 seconds.
_OVERLAY_TIMEOUT_MS = 30_000
_STEP_TIMEOUT_MS = 7_000
_DOWNLOAD_TIMEOUT_S = 600.0
_CHUNK = 64 * 1024

_LECTURE_ROW_JS = """/* lectureFileRow */(weekseqNo) => {
    const row = [...document.querySelectorAll('.learningRow[data-weekseqno]')].find(el =>
        el.getAttribute('data-weekseqno') === weekseqNo && el.getAttribute('data-openyn') === 'Y' &&
        el.getAttribute('data-moduletype') === 'LV');
    return row ? row.id : null;
}"""


@dataclass(frozen=True, slots=True)
class Lecture:
    weekseq_no: str
    title: str
    count: int
    open: bool


class IncompleteLectureFiles(CampusError):
    """One lecture's viewer failed; ``rows`` holds what was read and previous rows for the rest."""

    def __init__(self, error: CampusError, rows: list[dict[str, Any]]) -> None:
        super().__init__(error.code, error.message, error.remediation, error.status)
        self.rows = rows


@contextmanager
def _step(name: str) -> Iterator[None]:
    """Name the failed step without carrying browser URLs or response payloads."""
    try:
        yield
    except CampusError as error:
        raise CampusError(
            error.code, f"lecture files, {name}: {error.message}", error.remediation, error.status
        ) from None
    except Exception as error:
        raise CampusError(
            "course-sync-failed",
            f"lecture files, {name}: {type(error).__name__}",
            "Check the lecture in the LMS and retry.",
            "error",
        ) from None


def _gone() -> CampusError:
    return CampusError("entity-unknown", "Selected lecture file no longer matches the catalog.")


def arm_week_list(page: Any) -> _RequestWindow:
    """Observe the course room's requests from before its document commits."""
    window = _RequestWindow(page, document_path="/std/course", page_kind="lecture")
    window.start()
    return window


def _identifier(value: Any) -> str:
    if type(value) not in (str, int) or not str(value).strip():
        raise ValueError("lecture identity missing")
    return str(value).strip()


async def _json_body(response: Any) -> dict[str, Any]:
    payload = await bounded(response.json(), PROTOCOL_TIMEOUT_SECONDS, "reading a lecture response")
    header = payload.get("header") if isinstance(payload, dict) else None
    if isinstance(header, dict) and header.get("code") not in (None, 200, "200"):
        raise ValueError("lecture response reported a failure")
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        raise ValueError("lecture response has no body")
    return body


def _records(container: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    value = container.get(key)
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"lecture response has no {key}")
    return value


def parse_week_list(body: Mapping[str, Any], course_id: str) -> list[Lecture]:
    """Lectures of one week list, grouped by ``weekseq_no``; only video entries carry files."""
    lectures: dict[str, Lecture] = {}
    for week in _records(body, "week_list"):
        for sequence in _records(week, "seq_list"):
            for entry in _records(sequence, "learning_list"):
                if entry.get("course_id") != course_id:
                    raise ValueError("week list belongs to another course")
                if entry.get("module_type") != "LV":
                    continue
                weekseq_no = _identifier(entry.get("weekseq_no"))
                count = entry.get("attach_file_count")
                if type(count) is not int or count < 0:
                    raise ValueError("lecture file count missing")
                title = entry.get("weekseq_nm")
                title = title.strip() if isinstance(title, str) and title.strip() else "강의영상"
                opened = entry.get("learning_open_yn") == "Y"
                known = lectures.get(weekseq_no)
                if known is not None:
                    title, count, opened = known.title, max(known.count, count), known.open or opened
                lectures[weekseq_no] = Lecture(weekseq_no, title, count, opened)
    return list(lectures.values())


async def read_week_list(window: _RequestWindow, course_id: str) -> list[Lecture]:
    """Read the one week list requested by the committed course room document."""
    page = window.page
    await wait_page_ready(page, "lecture", expected_course_id=course_id, domain="materials")
    if len(window.commits) != 1:
        raise ValueError("course room did not commit once")
    response = await window.wait_response(_WEEK_LIST, "POST", after=window.commits[0])
    return parse_week_list(await _json_body(response), course_id)


@asynccontextmanager
async def _course_room(page: Any, course_id: str) -> AsyncIterator[_RequestWindow]:
    window = arm_week_list(page)
    try:
        with _step("opening the course room"):
            if await page.evaluate(_TOPBAR_COURSE_JS) != course_id:
                raise ValueError("course menu belongs to another course")
            await bounded(page.click(COURSE_MENU_SELECTOR), PROTOCOL_TIMEOUT_SECONDS, "opening the course room")
            await wait_page_ready(page, "lecture", expected_course_id=course_id, domain="materials")
        yield window
    finally:
        window.close()


async def _overlay_cleared(page: Any) -> None:
    await page.wait_for_selector(_LOADING, state="hidden", timeout=_OVERLAY_TIMEOUT_MS)


def _attached_files(body: Mapping[str, Any], course_id: str, weekseq_no: str) -> list[dict[str, Any]]:
    """Files of the opened lecture's entries in the response its viewer requested.

    A session with several videos answers with one entry per video, so other lectures' entries are
    skipped. An entry of another course, a response without this lecture or a foreign file in one of
    its entries rejects the response whole.
    """
    files: dict[str, dict[str, Any]] = {}
    listed = False
    for entry in _records(body, "learning_list"):
        if entry.get("course_id", course_id) != course_id:
            raise ValueError("lecture response belongs to another course")
        if str(entry.get("weekseq_no", weekseq_no)) != weekseq_no:
            continue
        listed = True
        for item in _records(entry, "attach_file_list") if entry.get("attach_file_list") is not None else []:
            if str(item.get("weekseq_no")) != weekseq_no or item.get("course_id", course_id) != course_id:
                raise ValueError("lecture file belongs to another lecture")
            file_id, name = item.get("attach_file_no"), item.get("file_name")
            if not isinstance(file_id, str) or not file_id.strip() or not isinstance(name, str):
                raise CampusError("item-identity-missing", "lecture file has no identity", status="error")
            if files.setdefault(file_id.strip(), item) != item:
                raise CampusError("item-identity-missing", "lecture file identity is ambiguous", status="error")
    if not listed:
        raise ValueError("lecture response belongs to another lecture")
    return [{**item, "attach_file_no": file_id} for file_id, item in files.items()]


async def _open_viewer(
    page: Any, window: _RequestWindow, course_id: str, weekseq_no: str, row_id: str
) -> list[dict[str, Any]]:
    """Open one lecture's viewer and return the files of the response that opening requested."""
    with _step("opening the lecture viewer"):
        await _overlay_cleared(page)
        await _expand_row_through_ui(page, row_id)
        baseline = len(window.requests)
        await bounded(
            page.click(f"[id={_css_string(row_id)}] [data-act='titleDetailContents']", timeout=_OVERLAY_TIMEOUT_MS),
            _OVERLAY_TIMEOUT_MS / 1000 + PROTOCOL_TIMEOUT_SECONDS,
            "opening the lecture viewer",
        )
        await page.wait_for_selector(PREVIEW_MODAL_SELECTOR, timeout=15_000)
    with _step("reading the lecture file list"):
        response = await window.wait_response(_WEEK_LEARNING, "POST", after=baseline)
        return _attached_files(await _json_body(response), course_id, weekseq_no)


async def _close_viewer(page: Any) -> None:
    with _step("closing the lecture viewer"):
        await _overlay_cleared(page)
        button = await _visible_locator(page, PLAYER_CLOSE_SELECTOR, "finding the viewer close button")
        if button is None:
            raise ValueError("viewer has no close button")
        await bounded(
            button.click(timeout=_OVERLAY_TIMEOUT_MS),
            _OVERLAY_TIMEOUT_MS / 1000 + PROTOCOL_TIMEOUT_SECONDS,
            "closing the lecture viewer",
        )
        await page.wait_for_selector("#previewModal", state="hidden", timeout=_STEP_TIMEOUT_MS)


async def _row_id(page: Any, weekseq_no: str) -> str | None:
    value = await page.evaluate(_LECTURE_ROW_JS, weekseq_no)
    return value if isinstance(value, str) and value else None


def _filename(item: Mapping[str, Any]) -> str:
    return _TRAILING_VIEW.sub("", item["file_name"])


def _size(item: Mapping[str, Any]) -> int | None:
    size = item.get("file_size")
    return size if type(size) is int and size >= 0 else None


def _row(item: Mapping[str, Any], course: Mapping[str, Any], lecture: Lecture) -> dict[str, Any]:
    file_id = item["attach_file_no"]
    filename = _filename(item)
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if not filename.strip():
        reason = "official-name-unavailable"
    elif item.get("upload_type") != "lms":
        reason = "unsupported-upload-type"
    elif extension not in ALLOWED_EXTENSIONS:
        reason = "unsupported-media-type"
    else:
        reason = None
    return {
        "entity_id": lecture_material_entity_id(str(course["course_id"]), file_id),
        "course": {"id": course["course_id"], "label": course["label"], **term_field(course)},
        "archive_entry": {"board_item_id": lecture.weekseq_no, "title": lecture.title},
        "file_id": file_id,
        "display_name": item["file_name"],
        "filename": filename,
        "media_type": None,
        "size_bytes": _size(item),
        "downloadable": reason is None,
        "unavailable_reason": reason,
        "source": "lecture",
    }


def _held(
    lectures: Sequence[Lecture], previous: Sequence[Mapping[str, Any]], course: Mapping[str, Any]
) -> tuple[dict[str, list[dict[str, Any]]], list[Lecture]]:
    """Split counted lectures into rows the catalog already holds and viewers to open."""
    by_lecture: dict[str, list[Mapping[str, Any]]] = {}
    for row in previous:
        by_lecture.setdefault(row["archive_entry"]["board_item_id"], []).append(row)
    kept: dict[str, list[dict[str, Any]]] = {}
    pending: list[Lecture] = []
    current = {"id": course["course_id"], "label": course["label"], **term_field(course)}
    for lecture in lectures:
        rows = by_lecture.get(lecture.weekseq_no, [])
        if not lecture.count:
            continue
        if len(rows) == lecture.count:
            entry = {"board_item_id": lecture.weekseq_no, "title": lecture.title}
            kept[lecture.weekseq_no] = [{**row, "course": current, "archive_entry": entry} for row in rows]
        elif lecture.open:
            pending.append(lecture)
    return kept, pending


async def collect_lecture_rows(
    page: Any,
    course: Mapping[str, Any],
    previous: Sequence[Mapping[str, Any]],
    lectures: list[Lecture] | None = None,
) -> list[dict[str, Any]]:
    """One row per attached file; ``lectures`` is a week list this session already read."""
    course_id = course["course_id"]
    with profile_span("extract", domain="materials"):
        if lectures is not None:
            kept, pending = _held(lectures, previous, course)
            if not pending:
                return [row for rows in kept.values() for row in rows]
        async with _course_room(page, course_id) as window:
            with _step("reading the week list"):
                lectures = await read_week_list(window, course_id)
                kept, pending = _held(lectures, previous, course)
            failure = None
            for lecture in pending:
                try:
                    with _step("opening the lecture viewer"):
                        # The room renders its rows after the week list has arrived.
                        await page.wait_for_selector(
                            f".learningRow[data-weekseqno={_css_string(lecture.weekseq_no)}]"
                            "[data-openyn='Y'][data-moduletype='LV']",
                            state="attached",
                            timeout=_STEP_TIMEOUT_MS,
                        )
                        row_id = await _row_id(page, lecture.weekseq_no)
                        if row_id is None:
                            raise ValueError("open lecture has no row")
                    files = await _open_viewer(page, window, course_id, lecture.weekseq_no, row_id)
                    with _step("reading the lecture file list"):
                        if not files:
                            raise ValueError("lecture with a file count listed no files")
                        kept[lecture.weekseq_no] = [_row(item, course, lecture) for item in files]
                    await _close_viewer(page)
                except CampusError as error:
                    failure = error
                    break
    if failure is not None:
        for lecture in pending:
            kept.setdefault(
                lecture.weekseq_no,
                [row for row in previous if row["archive_entry"]["board_item_id"] == lecture.weekseq_no],
            )
    rows = [row for lecture in lectures for row in kept.get(lecture.weekseq_no, [])]
    if len({row["file_id"] for row in rows}) != len(rows):
        raise CampusError("item-identity-missing", "lecture files, duplicate file identity", status="error")
    if failure is not None:
        raise IncompleteLectureFiles(failure, rows)
    return rows


async def _file_link(page: Any, item: Mapping[str, Any]) -> Any:
    links = page.locator(f"{_ATTACH_POPUP} a[path][name][upload_type]").filter(
        has_text=re.compile(rf"^\s*{re.escape(item['file_name'])}\s*$")
    )
    count = await links.count()
    if count == 1:
        return links
    # Two files may share a display name; the stored name tells them apart.
    stored = item.get("save_name")
    matches = []
    if isinstance(stored, str) and stored:
        for index in range(count):
            link = links.nth(index)
            values = [await link.get_attribute(name) or "" for name in ("path", "name")]
            if any(stored in value for value in values):
                matches.append(link)
    if len(matches) != 1:
        raise _gone()
    return matches[0]


def _validated_download(path: Path, filename: str) -> FetchedAttachment:
    validator = ResponseValidator(RequestPolicy(filename))
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(_CHUNK):
            validator.feed(chunk)
            digest.update(chunk)
    validator.finish(path)
    return FetchedAttachment(path, digest.hexdigest(), None, validator.size)


async def _save_download(page: Any, link: Any, row: Mapping[str, Any], output_dir: Path) -> FetchedAttachment:
    async with page.expect_download(timeout=_OVERLAY_TIMEOUT_MS) as pending:
        await link.click(timeout=_OVERLAY_TIMEOUT_MS)
    download = await pending.value
    try:
        bind_lecture_file_url(download.url, row["course"]["id"], row["archive_entry"]["board_item_id"])
    except SelectedFileDenied:
        await download.cancel()
        raise
    descriptor, name = tempfile.mkstemp(prefix=".attachment-", dir=output_dir)
    os.close(descriptor)
    path = Path(name)
    try:
        await bounded(download.save_as(path), _DOWNLOAD_TIMEOUT_S, "saving the lecture file")
        return _validated_download(path, row["filename"])
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    finally:
        await download.delete()


async def fetch_lecture_file(page: Any, row: Mapping[str, Any], output_dir: Path) -> FetchedAttachment:
    """From the selected course's entry page, save one file still listed by its lecture."""
    course_id, weekseq_no = row["course"]["id"], row["archive_entry"]["board_item_id"]
    async with _course_room(page, course_id) as window:
        with _step("opening the lecture viewer"):
            await page.wait_for_selector(".learningRow", state="attached", timeout=_STEP_TIMEOUT_MS)
            row_id = await _row_id(page, weekseq_no)
        if row_id is None:
            raise _gone()
        files = await _open_viewer(page, window, course_id, weekseq_no, row_id)
        matching = [item for item in files if item["attach_file_no"] == row["file_id"]]
        if len(matching) != 1 or matching[0].get("upload_type") != "lms" or _filename(matching[0]) != row["filename"]:
            raise _gone()
        if (_size(matching[0]) or 0) > MAX_ATTACHMENT_BYTES:
            raise CampusError("file-too-large", "Selected attachment exceeds the approved byte limit.")
        with _step("opening the file list"):
            await _overlay_cleared(page)
            await page.click(_ATTACH_BUTTON, timeout=_OVERLAY_TIMEOUT_MS)
            await page.wait_for_selector(_ATTACH_POPUP, state="visible", timeout=_STEP_TIMEOUT_MS)
            await _overlay_cleared(page)
        link = await _file_link(page, matching[0])
        try:
            return await _save_download(page, link, row, output_dir)
        except CampusError:
            raise
        except Exception as error:
            raise CampusError(
                "fetch-failed", f"lecture files, downloading the file: {type(error).__name__}", status="error"
            ) from None
