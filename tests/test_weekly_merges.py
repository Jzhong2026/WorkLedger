from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from workledger.config import settings
from workledger.schemas import EventCreate
from workledger.services import events, master_data, sync_bitbucket, work_review

JASON = "{jason-uuid}"


OTHER = "{other-uuid}"


def _anchor(conn, pr_id, state, updated, created="2026-01-01T00:00:00+00:00", jira_key="RW-50",
            author_uuid=JASON):
    return events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=datetime.fromisoformat(created),
        repo="transfinderorg/core", pr_number=pr_id, jira_key=jira_key,
        source_key=f"bitbucket:transfinderorg/core:pr:{pr_id}", source_agent="bitbucket-sync",
        summary=f"feat(RW-50): PR {pr_id}",
        extra_json=json.dumps({"state": state, "bitbucket_updated": updated,
                               "author_uuid": author_uuid, "reviewers": [], "jira_keys": [jira_key]}),
    ))


def test_weekly_includes_pr_anchors_by_activity_window(conn):
    monday = date.today() - timedelta(days=date.today().weekday())
    merged_at = (monday + timedelta(days=2)).isoformat() + "T12:00:00+00:00"
    _anchor(conn, 1, "MERGED", merged_at)                       # 本周合并，创建很久以前
    _anchor(conn, 2, "MERGED", "2026-01-05T00:00:00+00:00")     # 旧合并，不进
    _anchor(conn, 3, "OPEN", merged_at)                          # OPEN uses its latest activity too
    result = work_review.weekly_review(conn, date.today(), scope="all")
    pr_groups = [g for g in result["groups"] if g["title"] == "RW-50"]
    assert pr_groups, "PR should group under its Jira key"
    ids = [e["pr_number"] for g in result["groups"] for e in g["events"] if e.get("pr_number")]
    assert 1 in ids and 2 not in ids and 3 in ids


def test_merged_pr_appears_only_in_activity_week(conn):
    _anchor(conn, 1, "MERGED", "2026-11-24T12:00:00+00:00", created="2026-11-16T12:00:00+00:00")

    created_week = work_review.weekly_review(conn, date(2026, 11, 18), scope="all")
    merged_week = work_review.weekly_review(conn, date(2026, 11, 25), scope="all")

    assert all(e.get("pr_number") != 1 for g in created_week["groups"] for e in g["events"])
    merged_events = [e for g in merged_week["groups"] for e in g["events"] if e.get("pr_number") == 1]
    assert len(merged_events) == 1
    assert merged_events[0]["activity_at"] == "2026-11-24T12:00:00+00:00"
    assert merged_events[0]["source"] == "bitbucket"


def test_weekly_uses_jira_activity_and_falls_back_for_malformed_json(conn):
    for event_id, extra in (
        (1, json.dumps({"jira_updated": "2026-11-24T09:00:00+00:00"})),
        (2, "{bad json"),
    ):
        events.create_event(conn, EventCreate(
            event_type="manual", occurred_at=datetime(2026, 11, 16, 12, tzinfo=UTC),
            source_agent="jira-import", source_key=f"jira:{event_id}", summary=f"Jira {event_id}",
            extra_json=extra,
        ))

    result = work_review.weekly_review(conn, date(2026, 11, 25), scope="all")
    weekly_events = [e for g in result["groups"] for e in g["events"]]

    assert [e["summary"] for e in weekly_events] == ["Jira 1"]
    assert weekly_events[0]["activity_at"] == "2026-11-24T09:00:00+00:00"
    created_week = work_review.weekly_review(conn, date(2026, 11, 18), scope="all")
    assert [e["summary"] for g in created_week["groups"] for e in g["events"]] == ["Jira 2"]


def test_weekly_ignores_malformed_bitbucket_anchor_outside_window(conn):
    outside_week = (date.today() - timedelta(days=365)).isoformat() + "T00:00:00+00:00"
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=datetime.fromisoformat(outside_week),
        repo="transfinderorg/core", pr_number=999, summary="malformed PR anchor",
        source_key="bitbucket:transfinderorg/core:pr:999", source_agent="bitbucket-sync",
        extra_json="{bad json",
    ))
    normal = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime.now().astimezone(), summary="normal event",
    ))

    result = work_review.weekly_review(conn, date.today(), scope="all")

    assert normal["id"] in {e["id"] for g in result["groups"] for e in g["events"]}
    assert all(e["pr_number"] != 999 for g in result["groups"] for e in g["events"])


@pytest.fixture()
def bb(monkeypatch, conn):
    monkeypatch.setattr(settings, "atlassian_user_email", "j@example.com")
    monkeypatch.setattr(settings, "atlassian_api_token", "t")
    monkeypatch.setattr(settings, "sync_bitbucket_workspace", "transfinderorg")
    monkeypatch.setattr(settings, "sync_bitbucket_repos", "core")
    monkeypatch.setattr(settings, "sync_bitbucket_project", "RW")
    monkeypatch.setattr(settings, "sync_record_merge_accomplishments", True)
    master_data.create_project(conn, name="RW", key="RW")


def _pr(state, updated, pr_id=9, author_uuid=JASON):
    return {"id": pr_id, "title": "feat(RW-50): x", "state": state,
            "created_on": "2026-11-01T00:00:00+00:00", "updated_on": updated,
            "author": {"display_name": "JasonZhong", "uuid": author_uuid}, "reviewers": [],
            "links": {"html": {"href": "https://bitbucket.org/transfinderorg/core/pull-requests/9"}},
            "source": {"branch": {"name": "feat"}}, "destination": {"branch": {"name": "main"}}}


def _client(prs):
    def handler(request):
        if request.url.path == "/2.0/user":
            return httpx.Response(200, json={"uuid": JASON})
        return httpx.Response(200, json={"values": prs})
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.bitbucket.org/2.0")


def test_merge_transition_writes_idempotent_accomplishment(conn, bb):
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    sync_bitbucket.sync_bitbucket(conn, client=_client([_pr("OPEN", recent)]))
    assert conn.execute("SELECT COUNT(*) FROM accomplishments").fetchone()[0] == 0
    newer = datetime.now(UTC).isoformat()
    sync_bitbucket.sync_bitbucket(conn, client=_client([_pr("MERGED", newer)]))
    rows = conn.execute("SELECT * FROM accomplishments").fetchall()
    assert len(rows) == 1
    assert rows[0]["source_key"] == "bitbucket:transfinderorg/core:pr:9".replace("bitbucket:", "bitbucket-merge:", 1)
    assert rows[0]["event_id"] is not None
    sync_bitbucket.sync_bitbucket(conn, client=_client([_pr("MERGED", newer)]))
    assert conn.execute("SELECT COUNT(*) FROM accomplishments").fetchone()[0] == 1


def test_merge_accomplishments_can_be_disabled(conn, bb, monkeypatch):
    monkeypatch.setattr(settings, "sync_record_merge_accomplishments", False)
    recent = datetime.now(UTC).isoformat()
    sync_bitbucket.sync_bitbucket(conn, client=_client([_pr("MERGED", recent)]))
    assert conn.execute("SELECT COUNT(*) FROM accomplishments").fetchone()[0] == 0


def test_unchanged_merged_anchor_backfills_accomplishment(conn, bb):
    # An anchor already MERGED before this feature shipped re-syncs as "unchanged";
    # its merge accomplishment must still be backfilled, idempotently.
    recent = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0).isoformat()
    _anchor(conn, 9, "MERGED", recent)
    assert conn.execute("SELECT COUNT(*) FROM accomplishments").fetchone()[0] == 0
    sync_bitbucket.sync_bitbucket(conn, client=_client([_pr("MERGED", recent)]))
    rows = conn.execute("SELECT * FROM accomplishments").fetchall()
    assert len(rows) == 1
    assert rows[0]["source_key"] == "bitbucket-merge:transfinderorg/core:pr:9"
    assert rows[0]["event_id"] is not None
    assert datetime.fromisoformat(rows[0]["occurred_at"]).replace(tzinfo=UTC) == datetime.fromisoformat(recent)
    sync_bitbucket.sync_bitbucket(conn, client=_client([_pr("MERGED", recent)]))
    assert conn.execute("SELECT COUNT(*) FROM accomplishments").fetchone()[0] == 1


@pytest.mark.parametrize("include_unrelated_pr", [False, True])
def test_backfill_skips_merged_anchors_outside_current_fetch(conn, bb, include_unrelated_pr):
    # Historical/stale anchors outside the current identity/window fetch must not
    # produce accomplishments, including when the current fetch is empty.
    old = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    _anchor(conn, 999, "MERGED", old, author_uuid=OTHER)
    _anchor(conn, 1000, "MERGED", recent, author_uuid=OTHER)
    fetched = [_pr("OPEN", recent, pr_id=10)] if include_unrelated_pr else []

    sync_bitbucket.sync_bitbucket(conn, client=_client(fetched))

    assert conn.execute("SELECT COUNT(*) FROM accomplishments").fetchone()[0] == 0