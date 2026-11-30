"""Tests for FTS5 full-text search."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workledger import db, mcp_server
from workledger.routers import api
from workledger.schemas import EventCreate
from workledger.services import events, sync_state


def _ev(conn, summary, detail=None, **kw):
    return events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime(2026, 6, 1, tzinfo=UTC),
        summary=summary, detail=detail, **kw,
    ))


class TestFTS:
    def test_expanded_query_matches_both_short_and_long_terms(self, conn):
        _ev(conn, '修复了旧流程')
        _ev(conn, 'Feature alpha')
        _ev(conn, 'Unrelated')

        items, total = events.search_fts(conn, '', keywords=['修复', 'alpha'], page_size=1, page=2)

        assert total == 2
        assert items[0]['summary'] == '修复了旧流程'

    def test_short_query_treats_like_chars_as_literals(self, conn):
        _ev(conn, '100% complete')
        _ev(conn, 'Done')

        items, total = events.search_events(conn, q=' % ')

        assert total == 1
        assert items[0]['summary'] == '100% complete'

    def test_english_substring(self, conn):
        _ev(conn, "Updated import to MCPServer")
        _ev(conn, "Unrelated note")
        items, total = events.search_fts(conn, "MCPServer")
        assert total == 1
        assert items[0]["summary"] == "Updated import to MCPServer"

    def test_chinese_substring(self, conn):
        _ev(conn, "修复了空指针检查缺陷")
        _ev(conn, "其他记录")
        items, total = events.search_fts(conn, "空指针")
        assert total == 1
        assert "空指针" in items[0]["summary"]

    def test_short_query_like_fallback(self, conn):
        _ev(conn, "Fix ab bug")
        _, total = events.search_fts(conn, "ab")
        assert total == 1

    def test_detail_searchable(self, conn):
        _ev(conn, "Some title", detail="the root cause was a missing guard clause")
        _, total = events.search_fts(conn, "guard clause")
        assert total == 1

    def test_raw_match_or(self, conn):
        _ev(conn, "alpha feature")
        _ev(conn, "beta feature")
        _ev(conn, "gamma feature")
        _, total = events.search_fts(conn, "", raw_match='"alpha" OR "beta"')
        assert total == 2

    def test_fts_updates_on_edit(self, conn):
        ev = _ev(conn, "original text")
        events.update_event(conn, ev["id"], events.EventUpdate(summary="changed wording"))
        _, old_total = events.search_fts(conn, "original")
        _, new_total = events.search_fts(conn, "changed")
        assert old_total == 0
        assert new_total == 1

    def test_repo_filter(self, conn):
        _ev(conn, "shared keyword", repo="org/a")
        _ev(conn, "shared keyword", repo="org/b")
        items, total = events.search_fts(conn, "shared", repo="org/a")
        assert total == 1
        assert items[0]["repo"] == "org/a"


def test_search_source_filter(conn):
    _ev(conn, "Jira snapshot", source_agent="jira-import", source_key="source:jira")
    _ev(conn, "Bitbucket sync", source_agent="bitbucket-sync", source_key="source:bitbucket")
    _ev(conn, "Human note", source_key="source:human")

    items, total = events.search_events(conn, source="jira")
    assert total == 1
    assert items[0]["summary"] == "Jira snapshot"
    assert events.search_events(conn, source="human")[1] == 1
    assert events.search_events(conn, source="bitbucket")[1] == 1
    assert events.search_events(conn)[1] == 3
    with pytest.raises(ValueError):
        events.search_events(conn, source="bogus")


def test_search_source_filter_api_and_mcp(conn, monkeypatch, db_path):
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    _ev(conn, "Mine ticket", source_agent="jira-import", source_key="jira:mine",
        extra_json=json.dumps({"assignee_account_id": "acc-jason"}))
    _ev(conn, "Other ticket", source_agent="jira-import", source_key="jira:other",
        extra_json=json.dumps({"assignee_account_id": "acc-other"}))
    _ev(conn, "Another ticket", source_agent="jira-import", source_key="jira:another")
    _ev(conn, "Bitbucket sync", source_agent="bitbucket-sync", source_key="bitbucket")
    _ev(conn, "Human note", source_key="human")
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    monkeypatch.setattr(api, "_conn", lambda: db.get_connection(db_path))
    monkeypatch.setattr(mcp_server, "_conn", lambda: conn)

    with TestClient(app) as client:
        result = client.get("/api/events", params={"source": "jira", "page_size": 2})
        assert result.status_code == 200
        assert result.json()["total"] == 3
        assert result.json()["pages"] == 2
        assert len(result.json()["items"]) == 2
        second = client.get("/api/events", params={"source": "jira", "page_size": 2, "page": 2})
        assert second.status_code == 200
        assert second.json()["total"] == 3
        assert len(second.json()["items"]) == 1
        mine = client.get("/api/events", params={"source": "jira", "scope": "mine"})
        assert mine.status_code == 200
        assert mine.json()["total"] == 1
        assert mine.json()["items"][0]["summary"] == "Mine ticket"
        assert client.get("/api/events?source=bogus").status_code == 422
        assert client.get("/api/events?scope=bogus").status_code == 422

    mcp_result = json.loads(mcp_server.search_events(source="jira", page=2, page_size=2))
    assert mcp_result["total"] == 3
    assert mcp_result["pages"] == 2
    assert len(mcp_result["items"]) == 1
    assert "error" in json.loads(mcp_server.search_events(source="bogus"))


def test_ticket_key_and_digits_are_searchable(conn):
    from datetime import UTC, datetime

    from workledger.schemas import EventCreate
    from workledger.services import events

    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime.now(UTC),
        summary="Atlas forms", jira_key="RW-82353", source_agent="jira-import",
    ))
    assert events.search_fts(conn, "RW-82353")[1] == 1
    assert events.search_fts(conn, "82353")[1] == 1


def test_ticket_key_index_updates_on_edit(conn):
    from datetime import UTC, datetime

    from workledger.schemas import EventCreate, EventUpdate
    from workledger.services import events

    row = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime.now(UTC),
        summary="Atlas forms", jira_key="RW-82353",
    ))
    events.update_event(conn, row["id"], EventUpdate(jira_key="RW-99999"))
    assert events.search_fts(conn, "82353")[1] == 0
    assert events.search_fts(conn, "99999")[1] == 1
