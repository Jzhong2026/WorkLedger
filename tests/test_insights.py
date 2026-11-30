"""Tests for insights aggregation."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workledger import db
from workledger.routers import api
from workledger.schemas import AccomplishmentCreate, CaseCreate, EventCreate, TodoCreate
from workledger.services import events, insights, master_data, retrospectives, sync_state, todos


def _seed(conn):
    events.create_event(conn, EventCreate(event_type="fix", occurred_at=datetime(2026, 6, 1, tzinfo=UTC), repo="org/a", summary="f1", root_cause="missing guard", source_key="k1"))
    events.create_event(conn, EventCreate(event_type="fix", occurred_at=datetime(2026, 6, 15, tzinfo=UTC), repo="org/a", summary="f2", root_cause="missing guard", source_key="k2"))
    events.create_event(conn, EventCreate(event_type="review_finding", occurred_at=datetime(2026, 7, 1, tzinfo=UTC), repo="org/b", summary="r1", source_key="k3"))
    retrospectives.create_accomplishment(conn, AccomplishmentCreate(title="A", occurred_at=datetime(2026, 6, 1, tzinfo=UTC), is_highlight=True))
    todos.create_todo(conn, TodoCreate(title="t1", status="pending"))
    todos.create_todo(conn, TodoCreate(title="t2", status="done"))


@pytest.fixture
def api_client(monkeypatch, db_path):
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    monkeypatch.setattr(api, "_conn", lambda: db.get_connection(db_path))
    with TestClient(app) as client:
        yield client


def test_insights_defaults_to_mine_and_source_drilldown(conn):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime(2026, 6, 1, tzinfo=UTC),
        summary="Mine ticket", source_key="mine", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-jason"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime(2026, 6, 1, tzinfo=UTC),
        summary="Other ticket", source_key="other", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-other"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime(2026, 6, 1, tzinfo=UTC),
        summary="Human note", source_key="human",
    ))

    result = insights.get_insights(conn)

    assert result["scope"] == "mine"
    assert result["totals"]["events"] == 2
    by_source = {r["label"]: r for r in result["by_source"]}
    assert by_source["jira"]["filters"]["source"] == "jira"
    assert by_source["jira"]["filters"]["scope"] == "mine"
    assert by_source["human"]["filters"]["source"] == "human"
    for row in by_source.values():
        assert events.search_events(conn, **row["filters"])[1] == row["value"]
    assert insights.get_insights(conn, scope="all")["totals"]["events"] == 3


def _mine_events(conn):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    mine = events.create_event(conn, EventCreate(
        event_type="fix", occurred_at=datetime(2026, 6, 1, tzinfo=UTC),
        summary="Mine ticket", repo="org/mine", root_cause="missing guard",
        source_key="mine", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-jason"}),
    ))
    other = events.create_event(conn, EventCreate(
        event_type="fix", occurred_at=datetime(2026, 7, 1, tzinfo=UTC),
        summary="Other ticket", repo="org/other", root_cause="other cause",
        source_key="other", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-other"}),
    ))
    human = events.create_event(conn, EventCreate(
        event_type="verification", occurred_at=datetime(2026, 6, 15, tzinfo=UTC),
        summary="Human verification", repo="org/mine", source_key="human",
    ))
    return mine, other, human


def test_mine_scope_applies_to_all_event_metrics_and_drilldowns(conn):
    mine, _other, human = _mine_events(conn)
    project = master_data.create_project(conn, name="Alpha", key="ALPHA")
    conn.execute("UPDATE work_events SET project_id = ? WHERE id IN (?, ?)", (project["id"], mine["id"], human["id"]))
    conn.execute(
        "UPDATE work_events SET evidence_snapshot = 'evidence', snapshot_at = '2026-06-02', "
        "root_cause_confirmed = 1 WHERE id = ?", (mine["id"],),
    )

    result = insights.get_insights(conn)

    assert result["totals"]["events"] == 2
    assert result["totals"]["snapshots"] == 1
    assert result["root_cause_confirmation"] == {"confirmed": 1, "with_cause": 1}
    assert {row["label"]: row["value"] for row in result["by_month"]} == {"2026-06": 2}
    assert {row["label"]: row["value"] for row in result["by_repo"]} == {"org/mine": 2}
    assert {row["label"]: row["value"] for row in result["by_project"]} == {"Alpha": 2}
    assert {row["label"]: row["value"] for row in result["root_causes"]} == {"missing guard": 1}
    assert {row["label"]: row["value"] for row in result["by_type"]} == {"verification": 1}
    for group in ("by_type", "by_source", "by_repo", "by_project", "by_month", "root_causes"):
        for row in result[group]:
            assert row["filters"]["scope"] == "mine"
            assert events.search_events(conn, **row["filters"])[1] == row["value"]
    type_row, = result["by_type"]
    assert type_row["filters"]["source"] == "human"
    all_result = insights.get_insights(conn, scope="all")
    assert all_result["scope"] == "all"
    assert all_result["totals"]["events"] == 3
    assert all_result["totals"]["snapshots"] == 1
    for group in ("by_type", "by_source", "by_repo", "by_project", "by_month", "root_causes"):
        for row in all_result[group]:
            assert row["filters"]["scope"] == "all"
            assert events.search_events(conn, **row["filters"])[1] == row["value"]


def test_linked_accomplishments_and_cases_respect_mine_but_unlinked_remain(conn):
    mine, other, _ = _mine_events(conn)
    occurred = datetime(2026, 6, 1, tzinfo=UTC)
    retrospectives.create_accomplishment(conn, AccomplishmentCreate(
        title="Mine linked", occurred_at=occurred, event_id=mine["id"], is_highlight=True,
    ))
    retrospectives.create_accomplishment(conn, AccomplishmentCreate(
        title="Other linked", occurred_at=occurred, event_id=other["id"], is_highlight=True,
    ))
    retrospectives.create_accomplishment(conn, AccomplishmentCreate(
        title="Manual unlinked", occurred_at=occurred, is_highlight=True,
    ))
    retrospectives.create_case(conn, CaseCreate(
        title="Mine linked", occurred_at=occurred, event_id=mine["id"],
    ))
    retrospectives.create_case(conn, CaseCreate(
        title="Other linked", occurred_at=occurred, event_id=other["id"],
    ))
    retrospectives.create_case(conn, CaseCreate(
        title="Manual unlinked", occurred_at=occurred,
    ))

    result = insights.get_insights(conn)

    assert result["totals"]["accomplishments"] == 2
    assert result["totals"]["highlights"] == 2
    assert result["totals"]["cases"] == 2
    all_result = insights.get_insights(conn, scope="all")
    assert all_result["totals"]["accomplishments"] == 3
    assert all_result["totals"]["highlights"] == 3
    assert all_result["totals"]["cases"] == 3


def test_insights_rejects_invalid_scope(conn):
    with pytest.raises(ValueError):
        insights.get_insights(conn, scope="bogus")


def test_insights_api_defaults_to_mine_and_validates_scope(api_client, conn):
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime(2026, 6, 1), summary="Human", source_key="human",
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime(2026, 6, 1), summary="Jira",
        source_key="jira", source_agent="jira-import",
    ))

    default = api_client.get("/api/insights")
    assert default.status_code == 200
    assert default.json()["scope"] == "mine"
    assert default.json()["totals"]["events"] == 1
    all_result = api_client.get("/api/insights?scope=all")
    assert all_result.status_code == 200
    assert all_result.json()["scope"] == "all"
    assert all_result.json()["totals"]["events"] == 2
    assert api_client.get("/api/insights?scope=bogus").status_code == 422


def test_mcp_insights_and_narrative_default_to_mine(conn, monkeypatch):
    from workledger import mcp_server
    monkeypatch.setattr(mcp_server, "_conn", lambda: conn)
    _mine_events(conn)
    monkeypatch.setattr(
        "workledger.agent.synthesize_narrative",
        lambda markdown, period, model=None: {"ok": True, "narrative": markdown},
    )

    default = json.loads(mcp_server.get_insights())
    assert default["scope"] == "mine"
    assert default["totals"]["events"] == 2
    everything = json.loads(mcp_server.get_insights(scope="all"))
    assert everything["scope"] == "all"
    assert everything["totals"]["events"] == 3

    mine_narrative = json.loads(mcp_server.export_narrative("all"))
    assert "Mine ticket" in mine_narrative["narrative"]
    assert "Other ticket" not in mine_narrative["narrative"]
    assert mine_narrative["coverage"]["totals"]["events"] == 2
    all_narrative = json.loads(mcp_server.export_narrative("all", scope="all"))
    assert "Other ticket" in all_narrative["narrative"]
    assert all_narrative["coverage"]["totals"]["events"] == 3


def test_mcp_insights_and_narrative_reject_invalid_scope(conn, monkeypatch):
    from workledger import mcp_server
    monkeypatch.setattr(mcp_server, "_conn", lambda: conn)

    for tool in (mcp_server.get_insights, mcp_server.export_narrative):
        assert json.loads(tool(scope="bogus"))["error"] == "Scope must be 'all' or 'mine'."


class TestInsights:
    def test_filtered_rows_link_to_the_same_records(self, conn):
        _seed(conn)
        project = master_data.create_project(conn, name='Alpha', key='ALPHA')
        conn.execute('UPDATE work_events SET project_id = ? WHERE source_key = ?', (project['id'], 'k2'))
        scope = {'project_id': project['id'], 'date_from': '2026-06-10', 'date_to': '2026-06-20'}

        result = insights.get_insights(conn, **scope)

        assert result['totals']['events'] == 1
        assert result['totals']['accomplishments'] == 0
        for group in ('by_type', 'by_source', 'by_repo', 'by_project', 'by_month', 'root_causes'):
            row, = result[group]
            assert row['filters']['date_from'] == '2026-06-10'
            assert row['filters']['date_to'] == '2026-06-20'
            items, total = events.search_events(conn, **row['filters'])
            assert total == row['value'] == 1
            assert items[0]['source_key'] == 'k2'

    def test_totals(self, conn):
        _seed(conn)
        d = insights.get_insights(conn)
        assert d["totals"]["events"] == 3
        assert d["totals"]["accomplishments"] == 1
        assert d["totals"]["highlights"] == 1
        assert d["totals"]["todos"] == 2

    def test_by_type(self, conn):
        _seed(conn)
        d = insights.get_insights(conn)
        types = {r["label"]: r["value"] for r in d["by_type"]}
        assert types["fix"] == 2
        assert types["review_finding"] == 1

    def test_by_month(self, conn):
        _seed(conn)
        d = insights.get_insights(conn)
        months = {r["label"]: r["value"] for r in d["by_month"]}
        assert months["2026-06"] == 2
        assert months["2026-07"] == 1

    def test_root_causes_ranked(self, conn):
        _seed(conn)
        d = insights.get_insights(conn)
        assert d["root_causes"][0]["label"] == "missing guard"
        assert d["root_causes"][0]["value"] == 2

    def test_todo_status(self, conn):
        _seed(conn)
        d = insights.get_insights(conn)
        st = {r["label"]: r["value"] for r in d["todo_status"]}
        assert st["pending"] == 1
        assert st["done"] == 1

    def test_empty(self, conn):
        d = insights.get_insights(conn)
        assert d["totals"]["events"] == 0
        assert d["by_type"] == []
