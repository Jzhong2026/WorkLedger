from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workledger import mcp_server
from workledger.db import get_connection
from workledger.routers import api as api_router
from workledger.routers import summary as summary_router
from workledger.routers import work_review as work_review_router
from workledger.routers.inputs import NarrativeRequest
from workledger.routers.work_review import WeeklyRequest
from workledger.schemas import AccomplishmentCreate, EventCreate
from workledger.services import (
    events,
    master_data,
    retrospectives,
    sources,
    summary,
    sync_state,
    work_review,
)
from workledger.services import export as export_service


@pytest.fixture()
def seeded(conn):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    sync_state.record_success(conn, "bitbucket:transfinderorg/core", {"my_uuid": "{jason}"})
    rw = master_data.create_project(conn, name="RW (Atlas)", key="RW")
    now = datetime.now().astimezone()
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="My ticket", source_agent="jira-import",
        jira_key="RW-1", project_id=None,
        extra_json=json.dumps({"assignee_account_id": "acc-jason", "status": "In Progress", "status_category": "indeterminate"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Other ticket", source_agent="jira-import",
        jira_key="RW-2",
        extra_json=json.dumps({"assignee_account_id": "acc-other", "status": "In Progress", "status_category": "indeterminate"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=now, summary="My PR", source_agent="bitbucket-sync",
        repo="transfinderorg/core", pr_number=1,
        extra_json=json.dumps({"state": "OPEN", "author_uuid": "{jason}", "reviewers": [], "bitbucket_updated": now.isoformat()}),
    ))
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=now, summary="Other PR", source_agent="bitbucket-sync",
        repo="transfinderorg/core", pr_number=2,
        extra_json=json.dumps({"state": "OPEN", "author_uuid": "{o}", "reviewers": [], "bitbucket_updated": now.isoformat()}),
    ))
    conn.execute("UPDATE work_events SET project_id=? WHERE jira_key IS NOT NULL OR repo IS NOT NULL", (rw["id"],))
    retrospectives.create_accomplishment(conn, AccomplishmentCreate(title="Manual win", occurred_at=now))
    return rw


def test_daily_services_default_to_mine(seeded, conn):
    project = summary.project_summary(conn, "RW")
    assert project["scope"] == "mine"
    assert {t["key"] for t in project["tickets"]["open"]} == {"RW-1"}
    assert {p["pr_number"] for p in project["prs"]["items"]} == {1}

    weekly = work_review.weekly_review(conn, day=date.today())
    summaries = {e["summary"] for group in weekly["groups"] for e in group["events"]}
    assert {"My ticket", "My PR"} <= summaries
    assert "Other ticket" not in summaries and "Other PR" not in summaries

    markdown = export_service.export_markdown(conn, "all")
    assert "My ticket" in markdown and "My PR" in markdown
    assert "Other ticket" not in markdown and "Other PR" not in markdown

    bounded, coverage = export_service.narrative_input(conn, "all")
    assert "My ticket" in bounded and "My PR" in bounded
    assert "Other ticket" not in bounded and "Other PR" not in bounded
    assert coverage["totals"]["events"] == 2

    all_project = summary.project_summary(conn, "RW", scope="all")
    assert all_project["scope"] == "all"
    assert all_project["tickets"]["inventory"]["open"] == 2
    assert len(work_review.weekly_review(conn, day=date.today(), scope="all")["groups"]) == 4
    assert "Other ticket" in export_service.export_markdown(conn, "all", scope="all")
    assert "Other ticket" in export_service.narrative_input(conn, "all", scope="all")[0]


def test_daily_routes_and_request_models_default_to_mine(seeded, conn, db_path, monkeypatch):
    assert NarrativeRequest(period="all").scope == "mine"
    assert WeeklyRequest().scope == "mine"
    narratives = []

    def synthesize(markdown, period, model=None):
        narratives.append(markdown)
        return {"ok": True, "narrative": "Model text"}

    monkeypatch.setattr("workledger.agent.synthesize_narrative", synthesize)
    app = FastAPI()
    app.include_router(api_router.router, prefix="/api")
    app.include_router(summary_router.router, prefix="/api")
    app.include_router(work_review_router.router, prefix="/api")
    for router in (api_router, summary_router, work_review_router):
        monkeypatch.setattr(router, "_conn", lambda: get_connection(db_path))

    with TestClient(app) as client:
        project = client.get("/api/summary/project?key=RW").json()
        assert project["scope"] == "mine"
        assert [t["key"] for t in project["tickets"]["open"]] == ["RW-1"]
        all_project = client.get("/api/summary/project?key=RW&scope=all").json()
        assert all_project["tickets"]["inventory"]["open"] == 2
        assert all_project["tickets"]["counts"] == all_project["tickets"]["inventory"]

        weekly = client.get("/api/work-review/weekly", params={"day": date.today()}).json()
        weekly_summaries = {e["summary"] for g in weekly["groups"] for e in g["events"]}
        assert "Other ticket" not in weekly_summaries and "Other PR" not in weekly_summaries
        all_weekly = client.get("/api/work-review/weekly", params={"scope": "all", "day": date.today()}).json()
        assert "Other ticket" in {e["summary"] for g in all_weekly["groups"] for e in g["events"]}

        mine_markdown = client.get("/api/export?period=all").text
        assert "My ticket" in mine_markdown and "Other ticket" not in mine_markdown
        assert "Other ticket" in client.get("/api/export?period=all&scope=all").text

        response = client.post("/api/export/narrative", json={"period": "all"})
        assert response.status_code == 200
        assert response.json()["coverage"]["totals"]["events"] == 2
        assert "Other ticket" not in narratives[-1]
        response = client.post("/api/export/narrative", json={"period": "all", "scope": "all"})
        assert response.status_code == 200
        assert "Other ticket" in narratives[-1]

        for path in ("/api/summary/project?key=RW", "/api/export?period=all", "/api/work-review/weekly"):
            separator = "&" if "?" in path else "?"
            assert client.get(f"{path}{separator}scope=bogus").status_code == 422
        assert client.post("/api/export/narrative", json={"period": "all", "scope": "bogus"}).status_code == 422
        assert client.post("/api/work-review/weekly/candidates", json={"scope": "bogus"}).status_code == 422


def test_daily_mcp_tools_default_to_mine(seeded, conn, monkeypatch):
    monkeypatch.setattr(mcp_server, "_conn", lambda: conn)

    project = json.loads(mcp_server.get_project_summary("RW"))
    assert project["scope"] == "mine"
    assert [t["key"] for t in project["tickets"]["open"]] == ["RW-1"]
    all_project = json.loads(mcp_server.get_project_summary("RW", scope="all"))
    assert all_project["tickets"]["inventory"]["open"] == 2
    assert all_project["tickets"]["counts"] == all_project["tickets"]["inventory"]

    markdown = mcp_server.export_retrospective("all")
    assert "My ticket" in markdown and "Other ticket" not in markdown
    assert "Other ticket" in mcp_server.export_retrospective("all", scope="all")

    weekly = json.loads(mcp_server.get_weekly_review(day=date.today()))
    summaries = {e["summary"] for group in weekly["groups"] for e in group["events"]}
    assert "Other ticket" not in summaries and "Other PR" not in summaries
    all_weekly = json.loads(mcp_server.get_weekly_review(day=date.today(), scope="all"))
    assert "Other ticket" in {e["summary"] for g in all_weekly["groups"] for e in g["events"]}

    for tool, args in (
        (mcp_server.get_project_summary, ("RW",)),
        (mcp_server.export_retrospective, ("all",)),
        (mcp_server.get_weekly_review, ()),
    ):
        assert json.loads(tool(*args, scope="bogus"))["error"] == "Scope must be 'all' or 'mine'."


def test_summary_mine_filters_tickets_and_prs(seeded, conn):
    result = summary.project_summary(conn, "RW", "7d", scope="mine")
    assert result["scope"] == "mine"
    assert {t["key"] for t in result["tickets"]["open"]} == {"RW-1"}
    assert result["tickets"]["inventory"]["open"] == 1
    assert {p["pr_number"] for p in result["prs"]["items"]} == {1}
    all_result = summary.project_summary(conn, "RW", "7d", scope="all")
    assert all_result["scope"] == "all"
    assert all_result["tickets"]["inventory"]["open"] == 2
    with pytest.raises(ValueError):
        summary.project_summary(conn, "RW", "7d", scope="bogus")


def test_export_mine_filters_events_keeps_accomplishments(seeded, conn):
    md = export_service.export_markdown(conn, "all", scope="mine")
    assert "My ticket" in md and "My PR" in md
    assert "Other ticket" not in md and "Other PR" not in md
    assert "Manual win" in md


def test_weekly_mine_filters_groups(seeded, conn):
    result = work_review.weekly_review(conn, day=date.today(), scope="mine")
    summaries = [e["summary"] for g in result["groups"] for e in g["events"]]
    assert "My ticket" in summaries and "My PR" in summaries
    assert "Other ticket" not in summaries and "Other PR" not in summaries
    assert len(result["accomplishments"]) == 1


def test_summary_mine_without_identities_matches_nothing(conn):
    # Fresh conn: no sync_state identities recorded, so account_id/my_uuid are None.
    # None == None must not count as a mine match (spec: 身份缺失时 mine 分支不匹配).
    rw = master_data.create_project(conn, name="RW (Atlas)", key="RW")
    now = datetime.now(UTC)
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Unassigned ticket", source_agent="jira-import",
        jira_key="RW-1", project_id=None,
        extra_json=json.dumps({"assignee_account_id": None, "status": "In Progress", "status_category": "indeterminate"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=now, summary="Anon PR", source_agent="bitbucket-sync",
        repo="transfinderorg/core", pr_number=1,
        extra_json=json.dumps({"state": "OPEN", "author_uuid": None, "reviewers": [], "bitbucket_updated": now.isoformat()}),
    ))
    # Reviewer lacking uuid must not match a None my_uuid either.
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=now, summary="Uuid-less reviewer PR", source_agent="bitbucket-sync",
        repo="transfinderorg/core", pr_number=2,
        extra_json=json.dumps({"state": "OPEN", "author_uuid": "{o}", "reviewers": [{"display_name": "No UUID"}], "bitbucket_updated": now.isoformat()}),
    ))
    conn.execute("UPDATE work_events SET project_id=? WHERE jira_key IS NOT NULL OR repo IS NOT NULL", (rw["id"],))
    conn.commit()

    mine = summary.project_summary(conn, "RW", "7d", scope="mine")
    assert mine["tickets"]["open"] == []
    assert mine["prs"]["items"] == []

    all_result = summary.project_summary(conn, "RW", "7d", scope="all")
    by_number = {p["pr_number"]: p for p in all_result["prs"]["items"]}
    assert by_number[1]["mine"]["authored"] is False
    assert by_number[1]["mine"]["needs_my_review"] is False
    assert by_number[2]["mine"]["reviewing"] is False
    assert by_number[2]["mine"]["needs_my_review"] is False


def test_summary_router_scope_validation(seeded, conn, db_path, monkeypatch):
    app = FastAPI()
    app.include_router(summary_router.router, prefix="/api")
    # TestClient runs sync endpoints in a worker thread; use the thread-local
    # connection factory like test_sync_api/test_workflow_api instead of the
    # main-thread fixture connection.
    monkeypatch.setattr(summary_router, "_conn", lambda: get_connection(db_path))
    with TestClient(app) as client:
        assert client.get("/api/summary/project?key=RW&scope=mine").json()["scope"] == "mine"
        assert client.get("/api/summary/project?key=RW&scope=bogus").status_code == 422


def test_weekly_candidates_mine_excludes_other_records(seeded, conn, monkeypatch):
    captured = []

    def fake_suggestions(records, task):
        captured.append(records)
        return {"suggestions": [], "coverage": {"included": len(records), "total": len(records)}}

    monkeypatch.setattr(work_review, "_grounded_suggestions", fake_suggestions)
    other_ids = {row["id"] for row in conn.execute(
        "SELECT id FROM work_events WHERE summary IN ('Other ticket', 'Other PR')")}
    assert other_ids
    work_review.weekly_candidates(conn, day=date.today(), scope="mine")
    mine_records = captured[-1]
    assert {"My ticket", "My PR"} <= {r["summary"] for r in mine_records}
    assert not other_ids & {r["id"] for r in mine_records}
    work_review.weekly_candidates(conn, day=date.today())  # default all still feeds every record
    assert other_ids <= {r["id"] for r in captured[-1]}


def test_candidates_router_accepts_scope(seeded, conn, db_path, monkeypatch):
    app = FastAPI()
    app.include_router(work_review_router.router, prefix="/api")
    monkeypatch.setattr(work_review_router, "_conn", lambda: get_connection(db_path))
    monkeypatch.setattr(work_review, "_grounded_suggestions", lambda records, task: {
        "suggestions": [], "coverage": {"included": len(records), "total": len(records)}})
    with TestClient(app) as client:
        assert client.post("/api/work-review/weekly/candidates", json={"scope": "mine"}).status_code == 200
        assert client.post("/api/work-review/weekly/candidates", json={"scope": "bogus"}).status_code == 422


def test_mine_includes_done_ticket_with_my_merged_pr(conn):
    from workledger.services import master_data, summary, sync_state

    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    sync_state.record_success(conn, "bitbucket:transfinderorg/core", {"my_uuid": "{jason}"})
    rw = master_data.create_project(conn, name="RW", key="RW")
    now = datetime.now(UTC)
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Done work", source_agent="jira-import",
        jira_key="RW-81209",
        extra_json=json.dumps({"assignee_account_id": None, "status": "Done",
                               "status_category": "done", "jira_updated": now.isoformat()}),
    ))
    events.create_event(conn, EventCreate(
        event_type="pr_created", occurred_at=now, summary="feat(RW-81209): x",
        source_agent="bitbucket-sync", jira_key="RW-81209", repo="transfinderorg/core", pr_number=1,
        extra_json=json.dumps({"state": "MERGED", "author_uuid": "{jason}",
                               "reviewers": [], "jira_keys": ["RW-81209"],
                               "bitbucket_updated": now.isoformat()}),
    ))
    conn.execute("UPDATE work_events SET project_id=? WHERE jira_key='RW-81209'", (rw["id"],))
    result = summary.project_summary(conn, "RW", "7d", scope="mine")
    assert result["tickets"]["inventory"]["done"] == 1
    assert result["tickets"]["inventory"]["open"] == 0


def test_mine_includes_historical_participant_and_work_item(conn):
    from workledger.services import master_data, summary, sync_state, work_items
    from workledger.work_item_models import WorkItemCreate

    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    rw = master_data.create_project(conn, name="RW", key="RW")
    now = datetime.now(UTC)
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Historical", source_agent="jira-import",
        jira_key="RW-100",
        extra_json=json.dumps({"assignee_account_id": None,
                               "participant_account_ids": ["acc-jason"],
                               "status": "Done", "status_category": "done"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Tracked", source_agent="jira-import",
        jira_key="RW-101",
        extra_json=json.dumps({"assignee_account_id": None,
                               "status": "In Progress", "status_category": "indeterminate"}),
    ))
    conn.execute("UPDATE work_events SET project_id=? WHERE jira_key IN ('RW-100','RW-101')", (rw["id"],))
    work_items.create_work_item(conn, WorkItemCreate(title="Tracked", jira_key="RW-101", project_id=rw["id"]))
    result = summary.project_summary(conn, "RW", "7d", scope="mine")
    assert {t["key"] for t in result["tickets"]["open"]} == {"RW-101"}
    assert result["tickets"]["inventory"]["done"] == 1


@pytest.mark.parametrize("evidence", ["work_item", "authored_pr"])
@pytest.mark.parametrize("parameter_style", ["qmark", "named"])
@pytest.mark.parametrize("alias_kwargs", [{}, {"alias": ""}], ids=["default-alias", "empty-alias"])
def test_default_mine_predicate_correlates_evidence_to_outer_event(
    conn, evidence, parameter_style, alias_kwargs,
):
    from workledger.services import work_items
    from workledger.work_item_models import WorkItemCreate

    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    sync_state.record_success(conn, "bitbucket:transfinderorg/core", {"my_uuid": "{jason}"})
    rw = master_data.create_project(conn, name="RW", key="RW")
    now = datetime.now(UTC)
    extra_json = json.dumps({"assignee_account_id": None, "status": "In Progress",
                             "status_category": "indeterminate"})
    unrelated = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Unrelated", source_agent="jira-import",
        jira_key="RW-OTHER", extra_json=extra_json,
    ))
    matching = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=now, summary="Matching", source_agent="jira-import",
        jira_key="RW-MINE", extra_json=extra_json,
    ))
    if evidence == "work_item":
        work_items.create_work_item(conn, WorkItemCreate(
            title="Tracked", jira_key="RW-MINE", project_id=rw["id"],
        ))
    else:
        events.create_event(conn, EventCreate(
            event_type="pr_created", occurred_at=now, summary="My PR for RW-MINE",
            source_agent="bitbucket-sync", jira_key="RW-MINE", repo="transfinderorg/core",
            pr_number=1, extra_json=json.dumps({
                "state": "OPEN", "author_uuid": "{jason}", "reviewers": [],
                "jira_keys": ["RW-MINE"], "bitbucket_updated": now.isoformat(),
            }),
        ))

    if parameter_style == "qmark":
        mine_sql, mine_params = sources.mine_predicate(conn, **alias_kwargs)
        rows = {
            event["id"]: conn.execute(
                f"SELECT id FROM work_events WHERE id = ? AND {mine_sql}",
                (event["id"], *mine_params),
            ).fetchone()
            for event in (unrelated, matching)
        }
    else:
        mine_sql, mine_params = sources.mine_predicate_named(conn, **alias_kwargs)
        rows = {
            event["id"]: conn.execute(
                f"SELECT id FROM work_events WHERE id = :event_id AND {mine_sql}",
                {"event_id": event["id"], **mine_params},
            ).fetchone()
            for event in (unrelated, matching)
        }

    assert rows[unrelated["id"]] is None
    assert rows[matching["id"]] is not None


def test_jira_reimport_preserves_historical_participant_identity(conn):
    from workledger.services import jira_import

    issue = {
        "key": "RW-PARTICIPANT", "summary": "Previously assigned to me",
        "created": "2026-11-01T09:00:00+00:00", "updated": "2026-11-01T09:00:00+00:00",
        "assignee": {"accountId": "acc-jason", "displayName": "Jason"},
    }
    assert jira_import.import_issues(
        conn, [issue], project_key="RW", project_name="RW",
    ) == {"created": 1, "updated": 0, "unchanged": 0}

    reassigned = {
        **issue, "updated": "2026-11-02T09:00:00+00:00", "assignee": None,
    }
    assert jira_import.import_issues(
        conn, [reassigned], project_key="RW", project_name="RW",
    ) == {"created": 0, "updated": 1, "unchanged": 0}

    row = conn.execute(
        "SELECT extra_json FROM work_events WHERE jira_key = 'RW-PARTICIPANT'",
    ).fetchone()
    extra = json.loads(row["extra_json"])
    assert extra["assignee_account_id"] is None
    assert "acc-jason" in extra["participant_account_ids"]
