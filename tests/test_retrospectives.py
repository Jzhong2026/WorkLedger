"""Tests for retrospective record scope filtering."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workledger import db, mcp_server
from workledger.routers import api as api_router
from workledger.schemas import AccomplishmentCreate, CaseCreate, EventCreate
from workledger.services import events, export, retrospectives, sync_state


def test_retrospective_records_filter_linked_sync_events_but_keep_unlinked_manual_records(conn):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    occurred = datetime.now(UTC)
    mine = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=occurred, summary="Mine Jira", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-jason"}),
    ))
    other = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=occurred, summary="Other Jira", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-other"}),
    ))
    for event, suffix in ((mine, "mine"), (other, "other")):
        retrospectives.create_accomplishment(conn, AccomplishmentCreate(
            title=f"Linked accomplishment {suffix}", occurred_at=occurred, event_id=event["id"],
        ))
        retrospectives.create_case(conn, CaseCreate(
            title=f"Linked case {suffix}", occurred_at=occurred, event_id=event["id"],
        ))
    retrospectives.create_accomplishment(conn, AccomplishmentCreate(
        title="Manual accomplishment", occurred_at=occurred,
    ))
    retrospectives.create_case(conn, CaseCreate(title="Manual case", occurred_at=occurred))

    accomplishments, accomplishment_total = retrospectives.list_accomplishments(conn, scope="mine")
    cases, case_total = retrospectives.list_cases(conn, scope="mine")

    assert {item["title"] for item in accomplishments} == {"Linked accomplishment mine", "Manual accomplishment"}
    assert {item["title"] for item in cases} == {"Linked case mine", "Manual case"}
    assert accomplishment_total == case_total == 2

    all_accomplishments, all_accomplishment_total = retrospectives.list_accomplishments(conn, scope="all")
    all_cases, all_case_total = retrospectives.list_cases(conn, scope="all")
    assert {item["title"] for item in all_accomplishments} == {
        "Linked accomplishment mine", "Linked accomplishment other", "Manual accomplishment",
    }
    assert {item["title"] for item in all_cases} == {
        "Linked case mine", "Linked case other", "Manual case",
    }
    assert all_accomplishment_total == all_case_total == 3


@pytest.mark.parametrize("list_records", [retrospectives.list_accomplishments, retrospectives.list_cases])
def test_retrospective_record_scope_validation(conn, list_records):
    with pytest.raises(ValueError, match="Scope must be 'all' or 'mine'"):
        list_records(conn, scope="bogus")


def test_retrospective_page_scope_validation(conn):
    with pytest.raises(ValueError, match="Scope must be 'all' or 'mine'"):
        export.retrospective_page(conn, "all", scope="bogus")


def test_mcp_retrospective_defaults_to_mine_and_accepts_explicit_all(conn, monkeypatch):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    occurred = datetime.now(UTC)
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=occurred, summary="Mine Jira", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-jason"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=occurred, summary="Other Jira", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-other"}),
    ))
    monkeypatch.setattr(mcp_server, "_conn", lambda: conn)

    mine = json.loads(mcp_server.retrospective("all"))
    all_result = json.loads(mcp_server.retrospective("all", scope="all"))
    invalid = json.loads(mcp_server.retrospective("all", scope="bogus"))

    assert mine["scope"] == "mine"
    assert {event["summary"] for event in mine["events"]} == {"Mine Jira"}
    assert all_result["scope"] == "all"
    assert {event["summary"] for event in all_result["events"]} == {"Mine Jira", "Other Jira"}
    assert invalid["error"] == "Scope must be 'all' or 'mine'."


def test_retrospective_route_defaults_to_mine_and_validates_scope(conn, db_path, monkeypatch):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    occurred = datetime.now(UTC)
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=occurred, summary="Mine Jira", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-jason"}),
    ))
    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=occurred, summary="Other Jira", source_agent="jira-import",
        extra_json=json.dumps({"assignee_account_id": "acc-other"}),
    ))
    app = FastAPI()
    app.include_router(api_router.router, prefix="/api")
    monkeypatch.setattr(api_router, "_conn", lambda: db.get_connection(db_path))

    with TestClient(app) as client:
        mine = client.get("/api/retrospective?period=all")
        all_result = client.get("/api/retrospective?period=all&scope=all")
        invalid = client.get("/api/retrospective?period=all&scope=bogus")

    assert mine.status_code == 200
    assert mine.json()["scope"] == "mine"
    assert {event["summary"] for event in mine.json()["events"]} == {"Mine Jira"}
    assert all_result.status_code == 200
    assert all_result.json()["scope"] == "all"
    assert {event["summary"] for event in all_result.json()["events"]} == {"Mine Jira", "Other Jira"}
    assert invalid.status_code == 422
