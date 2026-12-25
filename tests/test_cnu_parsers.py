from __future__ import annotations

import asyncio

import pytest

from campusctl.envelope import CampusError
from campusctl.providers.cnu import courses as courses_module
from campusctl.providers.cnu.assignments import parse_assignment_rows
from campusctl.providers.cnu.courses import parse_courses
from campusctl.providers.cnu.lectures import parse_learning_rows, parse_progress_seconds, progress_is_full
from campusctl.providers.cnu.materials import _target_row
from campusctl.providers.cnu.notices import parse_board_rows, parse_notice_rows


def test_parse_courses_deduplicates_and_drops_missing_ids() -> None:
    assert parse_courses(
        [
            {"course_id": " course-a ", "label": " Course A ", "class_no": " 001 "},
            {"course_id": "course-a", "label": "Duplicate", "class_no": "002"},
            {"course_id": "  ", "label": "No ID", "class_no": None},
            {"course_id": "course-b", "label": None, "class_no": ""},
        ]
    ) == [
        {"course_id": "course-a", "label": "Course A", "class_no": "001"},
        {"course_id": "course-b", "label": "course-b", "class_no": None},
    ]


def test_parse_learning_rows_maps_sanitized_cnu_fixtures_to_catalog_records() -> None:
    records = parse_learning_rows(
        [
            {
                "id": "learning4_3_1",
                "moduletype": "LV",
                "state": "N",
                "openyn": "Y",
                "weekno": "4",
                "seqno": "3",
                "title": "Example video",
                "badge_text": "동영상",
                "progress_text": "11분 59초/28분",
                "period_text": "26-09-22 00:00 ~ 26-10-05 23:59",
                "late_until_text": "지각 기간 : 26-10-07 23:59",
                "start_date": "2026-09-22",
                "row_text": "Example video 11분 59초/28분 미완료",
            },
            {
                "id": "learning4_4_1",
                "moduletype": "LV",
                "state": "N",
                "openyn": "Y",
                "weekno": "4",
                "seqno": "4",
                "title": "Example YouTube",
                "badge_text": "유튜브",
                "progress_text": "0분/15분",
                "period_text": None,
                "late_until_text": None,
                "start_date": "2026-09-23",
                "row_text": "Example YouTube 0분/15분 출석 미반영",
            },
            {
                "id": "learning4_5_1",
                "moduletype": "LV",
                "state": "N",
                "openyn": "Y",
                "weekno": "4",
                "seqno": "5",
                "title": "Example Offline",
                "badge_text": "오프라인",
                "progress_text": "0분/60분",
                "period_text": None,
                "late_until_text": None,
                "start_date": None,
                "row_text": "Example Offline 0분/60분 출석 미반영",
            },
            {
                "id": "learning3_1_1",
                "moduletype": "LV",
                "state": "F",
                "openyn": "N",
                "weekno": "3",
                "seqno": "1",
                "title": "   ",
                "badge_text": "자료",
                "progress_text": None,
                "period_text": "26-09-15 00:00 ~ 26-09-28 23:59",
                "late_until_text": "지각 기간 : 26-09-30 23:59",
                "start_date": "2026-09-15",
                "row_text": "Example completed lecture",
            },
            {"id": "assignment-1", "moduletype": "HW", "state": "F", "title": "Not a lecture"},
            {"id": "  ", "moduletype": "LV", "state": "N", "title": "Missing row ID"},
        ],
        {"course_id": "course-a", "label": "Course A"},
    )

    assert records == [
        {
            "entity_id": "cnu_lecture:course-a:learning4_3_1",
            "course": {"id": "course-a", "label": "Course A"},
            "kind": "lecture",
            "title": "Example video",
            "week": "4",
            "sequence": "3",
            "progress_text": "11분 59초/28분",
            "duration_minutes": 28,
            "available_from": "2026-09-22T00:00",
            "due_date": "2026-10-05T23:59",
            "late_until": "2026-10-07T23:59",
            "media": "video",
            "attendance_counted": None,
            "open": True,
            "completion": "incomplete",
            "provider_state": "N",
        },
        {
            "entity_id": "cnu_lecture:course-a:learning4_4_1",
            "course": {"id": "course-a", "label": "Course A"},
            "kind": "lecture",
            "title": "Example YouTube",
            "week": "4",
            "sequence": "4",
            "progress_text": "0분/15분",
            "duration_minutes": 15,
            "available_from": "2026-09-23",
            "due_date": None,
            "late_until": None,
            "media": "youtube",
            "attendance_counted": False,
            "open": True,
            "completion": "incomplete",
            "provider_state": "N",
        },
        {
            "entity_id": "cnu_lecture:course-a:learning4_5_1",
            "course": {"id": "course-a", "label": "Course A"},
            "kind": "lecture",
            "title": "Example Offline",
            "week": "4",
            "sequence": "5",
            "progress_text": "0분/60분",
            "duration_minutes": 60,
            "available_from": None,
            "due_date": None,
            "late_until": None,
            "media": "offline",
            "attendance_counted": False,
            "open": True,
            "completion": "incomplete",
            "provider_state": "N",
        },
        {
            "entity_id": "cnu_lecture:course-a:learning3_1_1",
            "course": {"id": "course-a", "label": "Course A"},
            "kind": "lecture",
            "title": "강의영상",
            "week": "3",
            "sequence": "1",
            "progress_text": None,
            "duration_minutes": None,
            "available_from": "2026-09-15T00:00",
            "due_date": "2026-09-28T23:59",
            "late_until": "2026-09-30T23:59",
            "media": "other",
            "attendance_counted": None,
            "open": False,
            "completion": "complete",
            "provider_state": "F",
        },
    ]


def test_progress_text_parses_full_counters_and_rejects_malformed_values() -> None:
    assert parse_progress_seconds("11분 59초 / 12분") == (719, 720)
    assert parse_progress_seconds("15분 2초/15분") == (902, 900)
    assert progress_is_full("15분 2초/15분")
    assert not progress_is_full("14분 59초/15분")
    for value in (
        None,
        "",
        "20分/",
        "20 minutes/20 minutes",
        "-1분/20분",
        "0분/0분",
        "0분 60초/15분",
        "0분/15분 60초",
        "0분 900초/15분",
    ):
        assert parse_progress_seconds(value) is None


def test_parse_learning_rows_marks_only_fully_watched_not_counted_rows_recorded() -> None:
    records = parse_learning_rows(
        [
            {
                "id": "youtube-recorded",
                "moduletype": "LV",
                "state": "N",
                "badge_text": "유튜브",
                "progress_text": "15분/15분",
                "row_text": "출석 미반영",
            },
            {
                "id": "youtube-counted",
                "moduletype": "LV",
                "state": "N",
                "badge_text": "유튜브",
                "progress_text": "15분/15분",
                "row_text": "출석 반영",
            },
            {
                "id": "youtube-complete",
                "moduletype": "LV",
                "state": "F",
                "badge_text": "유튜브",
                "progress_text": "15분/15분",
                "row_text": "출석 미반영",
            },
        ],
        {"course_id": "course-a"},
    )

    assert [(record["completion"], record["attendance_counted"]) for record in records] == [
        ("recorded", False),
        ("incomplete", None),
        ("complete", False),
    ]


def test_parse_learning_rows_requires_course_id() -> None:
    assert parse_learning_rows([{"id": "row-1", "moduletype": "LV"}], {"label": "Course A"}) == []


def test_rows_carry_the_term_of_a_course_read_through_the_list() -> None:
    course = {"course_id": "course-a", "label": "Course A", "term": "2026/20"}
    tagged = {"id": "course-a", "label": "Course A", "term": "2026/20"}
    lecture = parse_learning_rows([{"id": "row-1", "moduletype": "LV"}], course)
    assignment = parse_assignment_rows([{"task_id": "TB_L_REPORT101", "title": "Task"}], course)
    board = {"native_id": "TB_L_BOARDITEM101", "number": "1", "title": "Notice", "date": "2026-09-02 09:00"}
    notice = parse_board_rows([board], course, [])
    todo, _, _ = parse_notice_rows([{**board, "course_label": "Course A", "read_yn": "읽음"}], [course])
    material = _target_row({"data_id": "file-1"}, course, {"board_item_id": "post-1", "title": "Post"}, {})
    for row in (lecture[0], assignment[0], notice[0], todo["course-a"][0], material):
        assert row["course"] == tagged


def test_a_notice_label_shared_by_two_terms_fails_both_courses() -> None:
    courses = [
        {"course_id": "course-a", "label": "Same", "term": "2026/21"},
        {"course_id": "course-b", "label": "Same", "term": "2026/20"},
    ]
    raw = {"number": "1", "course_label": "Same", "title": "Notice", "date": "2026-09-02", "read_yn": "읽음"}
    rows, failures, _ = parse_notice_rows([raw], courses)
    assert failures == {"course-a", "course-b"}
    assert rows == {"course-a": [], "course-b": []}


def test_a_course_listed_in_two_terms_is_a_discovery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def select(_page: object, _term: str) -> None:
        pass

    async def read() -> list[dict]:
        return [{"course_id": "course-a", "label": "Course A"}]

    monkeypatch.setattr(courses_module, "select_term", select)
    with pytest.raises(CampusError) as error:
        asyncio.run(courses_module.read_roster(object(), ["2026/21", "2026/20"], read))
    assert error.value.code == "course-discovery-failed"
    assert "2026/20" in error.value.message
