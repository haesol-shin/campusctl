"""A synthetic course room with a lecture viewer, served to a real browser by request routing."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from playwright.async_api import async_playwright

ORIGIN = "https://dcs-learning.cnu.ac.kr"
COURSE = "course-a"
PDF = b"%PDF-1.7\nsynthetic lecture handout\n"


def attach(file_id: str, weekseq_no: str, name: str, **extra: Any) -> dict[str, Any]:
    return {
        "attach_file_no": file_id,
        "weekseq_no": weekseq_no,
        "file_name": name,
        "file_size": len(PDF),
        "save_name": f"stored-{file_id}.pdf",
        "upload_type": "lms",
        **extra,
    }


def lecture(
    weekseq_no: str,
    *files: dict[str, Any],
    count: int | None = None,
    opened: bool = True,
    session: str | None = None,
) -> dict[str, Any]:
    """One video; lectures naming the same ``session`` answer each other's viewer request."""
    return {
        "session": session or weekseq_no,
        "weekseq_no": weekseq_no,
        "files": list(files),
        "count": len(files) if count is None else count,
        "y": opened,
    }


_SHELL = f"""<span id="topbarCurrentLecture">Fixture</span>
<div id="topbarLectureDropdown"><a data-act="changeLecture" data-courseid="{COURSE}">Fixture</a></div>
<nav><a href="/std/course">Lectures</a></nav>"""

_ROOM_JS = """
const $ = id => document.getElementById(id);
const post = (path, body) => fetch(path, {method: 'POST', body: JSON.stringify(body)}).then(r => r.json());
// Like the LMS, the room shows its lecture rows some time after the week list has arrived.
post('/api/v1/week/getStdWeekList', {room: true}).then(() => setTimeout(() => {
    $('rows').replaceWith($('rows').content);
}, 300));
document.addEventListener('click', async event => {
    const title = event.target.closest('[data-act="titleDetailContents"]');
    if (!title) return;
    const weekseq_no = title.parentElement.dataset.weekseqno;
    $('previewModal').style.display = 'block';
    $('loadingModal').style.display = 'block';
    const data = await post('/api/v1/week/getWeekLearning', {weekseq_no});
    const files = data.body.learning_list
        .filter(entry => (entry.weekseq_no ?? weekseq_no) === weekseq_no)
        .flatMap(entry => entry.attach_file_list);
    $('btnPreviewAttachFile').style.display = files.length ? 'inline' : 'none';
    $('attachFilePop').replaceChildren(...files.map(file => {
        const link = document.createElement('a');
        link.setAttribute('path', '/contents/' + file.save_name);
        link.setAttribute('name', file.save_name);
        link.setAttribute('upload_type', file.upload_type);
        link.textContent = file.file_name;
        link.style.display = 'block';
        link.onclick = () => { location.href = FILE_URL.replace('{stored}', file.save_name); };
        return link;
    }));
    setTimeout(() => { $('loadingModal').style.display = 'none'; }, OVERLAY_MS);
});
$('btnPreviewAttachFile').onclick = () => { $('attachFilePop').style.display = 'block'; };
$('btnPreviewClose').onclick = () => {
    $('previewModal').style.display = 'none';
    $('attachFilePop').style.display = 'none';
};
"""


class LectureSite:
    def __init__(self, *lectures: dict[str, Any]) -> None:
        self.lectures = list(lectures)
        self.opened: list[str] = []
        self.room_visits = 0
        self.overlay_ms = 0
        self.file_bytes = PDF
        self.file_url = f"{ORIGIN}/file/owner-1/{COURSE}/contents/{{weekseq_no}}/{{stored}}"
        # Entry returned instead of the opened session's own entries.
        self.foreign: dict[str, Any] | None = None

    def _week_list(self, room: bool) -> list[dict[str, Any]]:
        # The page before the room loads a shorter list with other counts.
        lectures = self.lectures if room else [lecture("stale", count=3)]
        entries = [
            {
                "course_id": COURSE,
                "weekseq_no": item["weekseq_no"],
                "weekseq_nm": f"Lesson {item['weekseq_no']}",
                "module_type": "LV",
                "learning_open_yn": "Y" if item["y"] else "N",
                "attach_file_count": item["count"],
            }
            for item in lectures
        ]
        return [{"seq_list": [{"learning_list": entries}]}]

    def _room(self, weekseq_no: str) -> str:
        rows = "".join(
            f'<div class="learningRow" id="LV{n}" data-moduletype="LV" data-weekno="1" '
            f'data-weekseqno="{item["weekseq_no"]}" data-openyn="{"Y" if item["y"] else "N"}">'
            f'<span data-act="titleDetailContents">Lesson</span></div>'
            for n, item in enumerate(self.lectures)
        )
        script = _ROOM_JS.replace("OVERLAY_MS", str(self.overlay_ms)).replace(
            "FILE_URL", f"{json.dumps(self.file_url)}.replace('{{weekseq_no}}', weekseq_no)"
        )
        return f"""{_SHELL}<a data-act="shortCutWeek" data-weekidx="1" href="#">1</a>
<div id="weekIdx1"><template id="rows">{rows}</template></div>
<div id="previewModal" style="display:none"><button id="btnPreviewClose">close</button>
<button id="btnPreviewAttachFile" style="display:none">files</button></div>
<div id="attachFilePop" style="display:none"></div>
<div id="loadingModal" style="display:none;position:fixed;inset:0;z-index:9"></div>
<script>{script}</script>"""

    async def handle(self, route: Any) -> None:
        url = route.request.url
        path = url.removeprefix(ORIGIN)
        if path.startswith("/api/"):
            sent = route.request.post_data_json
            if path.endswith("getStdWeekList"):
                body = {"week_list": self._week_list(sent.get("room", False))}
            else:
                weekseq_no = sent["weekseq_no"]
                self.opened.append(weekseq_no)
                session = next(item["session"] for item in self.lectures if item["weekseq_no"] == weekseq_no)
                entries = [
                    {
                        "course_id": COURSE,
                        "weekseq_no": item["weekseq_no"],
                        "module_type": "LV",
                        "attach_file_list": item["files"],
                    }
                    for item in self.lectures
                    if item["session"] == session
                ]
                body = {"learning_list": [self.foreign] if self.foreign else entries}
            await route.fulfill(json={"header": {"code": 200}, "body": body})
        elif "/contents/" in path:
            stored = path.rsplit("/", 1)[-1]
            names = {f["save_name"]: f["file_name"] for item in self.lectures for f in item["files"]}
            await route.fulfill(
                body=self.file_bytes,
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": f"attachment; filename*=UTF-8''{quote(names[stored])}",
                },
            )
        elif path == "/std/course":
            self.room_visits += 1
            await route.fulfill(content_type="text/html", body=self._room(path))
        elif path == "/std/myLecture":
            await route.fulfill(content_type="text/html", body="<p>roster</p>")
        else:
            script = (
                "<script>fetch('/api/v1/week/getStdWeekList',{method:'POST',body:'{}'})</script>"
                if path == "/std/archive"
                else ""
            )
            await route.fulfill(content_type="text/html", body=_SHELL + script)

    @asynccontextmanager
    async def page(self) -> AsyncIterator[Any]:
        async with async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("local Playwright Chromium is not installed")
            browser = await playwright.chromium.launch()
            try:
                context = await browser.new_context()
                # Downloads are navigations of the page, so routing serves them too.
                await context.route(f"{ORIGIN}/**", self.handle)
                yield await context.new_page()
            finally:
                await browser.close()
