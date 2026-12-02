from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta, timezone

import pytest

from workledger.config import settings
from workledger.schemas import EventCreate, TodoCreate
from workledger.services import events, jira_import, master_data, summary, sync_state, todos
from workledger.work_item_models import WorkItemCreate
from workledger.services import work_items


@pytest.fixture()
def seeded(conn, monkeypatch):
    monkeypatch.setattr(settings, "sync_bitbucket_workspace", "transfinderorg")
    monkeypatch.setattr(settings, "sync_bitbucket_repos", "core")
    monkeypatch.setattr(settings, "sync_bitbucket_project", "RW")
    rw = master_data.create_project(conn, name="RW (Atlas)", key="RW")
    wl = master_data.create_project(conn, name="WorkLedger", key="WL")
    today = date.today()
    recent = (today - timedelta(days=2)).isoformat()
    old = (today - timedelta(days=40)).isoformat()
    jira_import.import_issues(conn, [
        {"key": "RW-1", "summary": "Open one", "created": f"{old}T09:00:00+0800",
         "updated": f"{recent}T09:00:00+0800",
         "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
        {"key": "RW-2", "summary": "Freshly done", "created": f"{old}T09:00:00+0800",
         "updated": f"{recent}T08:00:00+0800",
         "statuscategorychangedate": f"{recent}T08:00:00+0800",
         "resolutiondate": f"{recent}T08:00:00+0800",
         "status": {"name": "已完成", "statusCategory": {"key": "done"}}},
        {"key": "RW-3", "summary": "Old backlog", "created": f"{old}T09:00:00+0800",
         "updated": f"{old}T09:00:00+0800",
         "status": {"name": "In Backlog", "statusCategory": {"key": "new"}}},
        {"key": "RW-4", "summary": "Done long ago, touched recently", "created": f"{old}T09:00:00+0800",
         "updated": f"{recent}T10:00:00+0800",
         "statuscategorychangedate": f"{old}T10:00:00+0800",
         "status": {"name": "Done", "statusCategory": {"key": "done"}}},
    ], project_key="RW", project_name="RW")
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=datetime.now(UTC), repo="transfinderorg/core",
        pr_number=10, source_key="bitbucket:transfinderorg/core:pr:10", source_agent="bitbucket-sync",
        summary="feat(RW-1): open PR", jira_key="RW-1",
        extra_json=json.dumps({"state": "OPEN", "bitbucket_updated": datetime.now(UTC).isoformat(),
                               "author": "JasonZhong", "author_uuid": "{jason-uuid}",
                               "reviewers": [{"name": "JasonZhong", "uuid": "{jason-uuid}", "approved": False}],
                               "jira_keys": ["RW-1"], "url": "https://bitbucket.org/pr/10"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=datetime.now(UTC) - timedelta(days=50),
        repo="transfinderorg/core", pr_number=11,
        source_key="bitbucket:transfinderorg/core:pr:11", source_agent="bitbucket-sync",
        summary="old merged", extra_json=json.dumps({"state": "MERGED", "bitbucket_updated": old + "T00:00:00+00:00",
                                                    "author": "Other", "author_uuid": "{other}",
                                                    "reviewers": [], "jira_keys": []}),
    ))
    overdue = todos.create_todo(conn, TodoCreate(title="Overdue WL", due_date=(today - timedelta(days=1)).isoformat()))
    conn.execute("UPDATE todos SET project_id=? WHERE id=?", (wl["id"], overdue["id"]))
    rw_event = events.create_event(conn, EventCreate(event_type="manual", occurred_at=datetime.now(UTC), summary="RW context"))
    conn.execute("UPDATE work_events SET project_id=? WHERE id=?", (rw["id"], rw_event["id"]))
    todos.create_todo(conn, TodoCreate(title="RW open", event_id=rw_event["id"]))
    work_items.create_work_item(conn, WorkItemCreate(title="Track RW-1", jira_key="RW-1", project_id=rw["id"]))
    sync_state.record_success(conn, "bitbucket:transfinderorg/core", {"my_uuid": "{jason-uuid}"})
    return rw


def test_counts_open_done_and_chinese_fallback(seeded, conn):
    result = summary.project_summary(conn, "RW", "7d", scope="all")
    assert result["tickets"]["inventory"]["open"] == 2
    assert result["tickets"]["inventory"]["done"] == 2
    assert result["tickets"]["inventory"]["by_status"]["已完成"] == 1
    keys = {t["key"] for t in result["tickets"]["open"]}
    assert keys == {"RW-1", "RW-3"}


def test_completed_in_window_is_separate_from_inventory(seeded, conn):
    result = summary.project_summary(conn, "RW", "7d", scope="all")
    changed = {t["key"] for t in result["tickets"]["changed_in_window"]}
    assert changed == {"RW-1", "RW-2", "RW-4"}
    completed = result["tickets"]["completed_in_window"]
    # RW-4 is inventory Done but was completed long ago; recent updates must not count it.
    assert {t["key"] for t in completed} == {"RW-2"}
    expected_day = date.today() - timedelta(days=2)
    assert completed[0]["completed_at"] == f"{expected_day}T08:00:00+08:00"
    assert completed[0]["done"] is True


def test_completion_and_update_use_local_week_boundaries(conn):
    monday = date.today() - timedelta(days=date.today().weekday())
    start = datetime.combine(monday, time.min)
    end = start + timedelta(weeks=1)
    issues = []
    for key, local_time, offset in (
        ("RW-1", start - timedelta(seconds=1), 14),
        ("RW-2", start, -12),
        ("RW-3", end - timedelta(seconds=1), 14),
        ("RW-4", end, -12),
    ):
        stamp = local_time.astimezone(timezone(timedelta(hours=offset))).isoformat()
        issues.append({"key": key, "status": {"name": "Done"}, "updated": stamp,
                       "statuscategorychangedate": stamp})
    jira_import.import_issues(conn, issues, project_key="RW", project_name="RW")
    tickets = summary.project_summary(conn, "RW", "week", scope="all", as_of=monday)["tickets"]
    assert [t["key"] for t in tickets["completed_in_window"]] == ["RW-3", "RW-2"]
    assert {t["key"] for t in tickets["changed_in_window"]} == {"RW-2", "RW-3"}


def test_reopening_preserves_observed_completion_and_recompletion_counts_once(conn):
    project = {"project_key": "RW", "project_name": "RW"}
    first = datetime.combine(date.today() - timedelta(days=3), time(12)).astimezone()
    done = {"key": "RW-1", "status": {"name": "Done", "statusCategory": {"key": "done"}},
            "resolutiondate": first.isoformat()}
    jira_import.import_issues(conn, [done], **project)
    jira_import.import_issues(conn, [{**done, "resolutiondate": None}], **project)
    reopened = {"key": "RW-1", "status": {"name": "Open"}, "resolutiondate": None,
                "statuscategorychangedate": (first + timedelta(hours=1)).isoformat()}
    jira_import.import_issues(conn, [reopened], **project)
    tickets = summary.project_summary(conn, "RW", "7d", scope="all")["tickets"]
    assert tickets["inventory"]["open"] == 1
    assert tickets["open"][0]["completed_at"] is None
    assert [(t["key"], t["done"], t["completed_at"]) for t in tickets["completed_in_window"]] == [
        ("RW-1", False, first.isoformat()),
    ]
    second = (first + timedelta(days=2)).isoformat()
    latest = {**done, "resolutiondate": second}
    jira_import.import_issues(conn, [latest], **project)
    assert jira_import.import_issues(conn, [latest], **project)["unchanged"] == 1
    tickets = summary.project_summary(conn, "RW", "7d", scope="all")["tickets"]
    assert tickets["inventory"]["done"] == 1
    assert [t["completed_at"] for t in tickets["completed_in_window"]] == [second]
    # A later cycle outside the window must not obscure either earlier cycle.
    future = (first + timedelta(days=10)).isoformat()
    jira_import.import_issues(conn, [reopened, {**done, "resolutiondate": future}], **project)
    tickets = summary.project_summary(conn, "RW", "7d", scope="all")["tickets"]
    assert [t["completed_at"] for t in tickets["completed_in_window"]] == [second]


def test_week_window_is_monday_to_sunday(seeded, conn):
    result = summary.project_summary(conn, "RW", "week", scope="all")
    today = date.today()
    monday = today - timedelta(days=today.weekday() or 7)
    assert result["window"] == {
        "kind": "calendar_week", "days": 7,
        "from": monday.isoformat(), "to": (monday + timedelta(days=6)).isoformat(),
    }
    result_7d = summary.project_summary(conn, "RW", "7d", scope="all")
    assert result_7d["window"]["kind"] == "rolling"
    assert result_7d["window"]["days"] == 7


def test_pr_counts_and_open_item_links(seeded, conn):
    result = summary.project_summary(conn, "RW", "7d", scope="all")
    assert result["prs"]["counts"] == {"open": 1, "merged": 0, "needs_review": 1}
    assert result["prs"]["items"][0]["mine"]["needs_my_review"] is True
    assert result["tickets"]["open"][0]["work_item_id"] is not None


def test_todos_overdue_global_and_work_items(seeded, conn):
    result = summary.project_summary(conn, "RW", "7d")
    assert result["todos"]["overdue_global"][0]["project_key"] == "WL"
    assert result["todos"]["project_open"][0]["title"] == "RW open"
    assert result["work_items"]["open"] == 1


def test_unknown_key_and_bad_window(seeded, conn):
    with pytest.raises(KeyError):
        summary.project_summary(conn, "NOPE")
    with pytest.raises(ValueError):
        summary.project_summary(conn, "RW", "91d")
    with pytest.raises(ValueError):
        summary.project_summary(conn, "RW", "abc")


def test_sync_section_present(seeded, conn):
    result = summary.project_summary(conn, "RW")
    assert "sync" in result
    assert result["window"]["days"] == 7


def test_sync_section_matches_status_structure(seeded, conn):
    sync_state.record_success(
        conn, "bitbucket:transfinderorg/core", {"my_uuid": "{jason-uuid}", "truncated": True}
    )
    result = summary.project_summary(conn, "RW")
    entry = result["sync"]["bitbucket:transfinderorg/core"]
    # 与 /api/sync/status 全量对齐：detail / last_attempt_at 必须可见
    assert entry["detail"]["truncated"] is True
    assert entry["last_attempt_at"] is not None
    assert entry["last_success_at"] is not None
    assert entry["last_error"] is None
    assert entry["stale"] is False
