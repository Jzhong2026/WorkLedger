import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from workledger import agent
from workledger import app as web
from workledger.routers import api, work_review
from workledger.services import reporting


@pytest.fixture
def client(db_path, monkeypatch):
    monkeypatch.setattr(web.settings, "workledger_data_dir", str(db_path.parent / "startup"))
    with closing(sqlite3.connect(db_path, check_same_thread=False)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        monkeypatch.setattr(api, "_conn", lambda: conn)
        monkeypatch.setattr(work_review, "_conn", lambda: conn)
        with TestClient(web.create_app()) as client:
            yield client


def test_event_can_be_linked_from_accomplishment_and_case(client):
    occurred = datetime.now().isoformat()
    source = client.post("/api/events", json={
        "event_type": "fix", "occurred_at": occurred, "summary": "Fixed a validation gap",
    }).json()
    payload = {"title": "Validation", "occurred_at": occurred, "event_id": source["id"]}
    for path in ("accomplishments", "cases"):
        response = client.post(f"/api/{path}", json=payload)
        assert response.status_code == 201
        assert response.json()["event_id"] == source["id"]
        missing_event = client.post(f"/api/{path}", json={**payload, "event_id": 9876})
        assert missing_event.status_code == 404


def test_management_writes_validate_invalid_input(client):
    assert client.post("/api/projects", json={"name": "No key"}).status_code == 422
    project = client.post("/api/projects", json={"name": "Demo", "key": "D"}).json()
    assert client.post("/api/projects", json={"name": "Duplicate", "key": "D"}).status_code == 409
    result = client.post("/api/sprints", json={
        "project_id": project["id"], "name": "Reversed", "start_date": "2026-11-30",
        "end_date": "2026-11-01",
    })
    assert result.status_code == 422



@pytest.mark.parametrize(("today", "start", "end"), [
    (date(2026, 11, 30), "2026-11-23", "2026-11-29"),
    (date(2026, 12, 2), "2026-11-30", "2026-12-06"),
])
def test_default_review_week_and_explicit_monday(client, monkeypatch, today, start, end):
    class Clock(date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr(reporting, "date", Clock)
    url = "/api/work-review/weekly"
    report = client.get(url).json()
    assert (report["start"], report["end"]) == (start, end)
    for alias in ("day", "as_of"):
        report = client.get(url, params={alias: "2026-11-30"}).json()
        assert (report["start"], report["end"]) == ("2026-11-30", "2026-12-06")


def test_week_activity_matches_insights_search_weekly_and_export(client):
    reference = "2026-11-30"
    start = datetime.fromisoformat(reference).astimezone()
    source_zone = timezone(timedelta(hours=-12))
    for label, instant in (("before", start - timedelta(seconds=1)), ("first", start),
                           ("last", start + timedelta(days=7, seconds=-1)), ("after", start + timedelta(days=7))):
        response = client.post("/api/events", json={
            "event_type": "manual", "source_agent": "jira-import", "summary": label,
            "occurred_at": "2026-01-01T00:00:00", "extra_json": json.dumps({
                "jira_updated": instant.astimezone(source_zone).isoformat(),
            }),
        })
        assert response.status_code == 201
    params = {"scope": "all", "period": "week", "as_of": reference}
    search = client.get("/api/events", params=params).json()
    assert [(e["summary"], e["activity_date"]) for e in search["items"]] == [
        ("last", "2026-12-06"), ("first", reference),
    ]
    metrics = client.get("/api/insights", params=params).json()
    assert metrics["totals"]["events"] == 2
    assert [row["value"] for row in metrics["by_month"]] == [1, 1]
    for row in metrics["by_month"]:
        assert client.get("/api/events", params=row["filters"]).json()["total"] == 1
    ids = {e["id"] for e in search["items"]}
    weekly = client.get("/api/work-review/weekly", params={"as_of": reference, "scope": "all"}).json()
    assert {e["id"] for g in weekly["groups"] for e in g["events"]} == ids
    retro = client.get("/api/retrospective", params=params).json()
    assert {e["id"] for e in retro["events"]} == ids
    markdown = client.get("/api/export", params=params).text
    assert "`2026-11-30` **jira**" in markdown and "`2026-12-06` **jira**" in markdown


def test_retrospective_and_export_accept_as_of(client):
    page = client.get("/api/retrospective", params={"period": "week", "as_of": "2026-06-08"})
    assert page.status_code == 200
    assert (page.json()["date_from"], page.json()["date_to"]) == ("2026-06-08", "2026-06-14")
    export = client.get("/api/export", params={"period": "week", "as_of": "2026-06-01"})
    assert export.status_code == 200
    assert "_2026-06-01 → 2026-06-07_" in export.text
    assert client.get("/api/retrospective", params={"as_of": "not-a-date"}).status_code == 422


def test_narrative_endpoint_accepts_as_of(client):
    result = client.post("/api/export/narrative", json={"period": "week", "as_of": "2026-06-01"})
    # Empty database: the window resolves, then the bounded narrative input reports no records.
    assert result.status_code == 422
    assert "no records" in result.json()["detail"].lower()


@pytest.mark.parametrize("reference", ["as_of", "day", "both"])
@pytest.mark.parametrize(("period", "anchor", "start", "end", "following"), [
    ("month", "2020-02-02", "2020-02-01", "2020-02-29", "2020-03-01"),
    ("quarter", "2020-04-02", "2020-04-01", "2020-06-30", "2020-07-01"),
    ("year", "2020-11-02", "2020-01-01", "2020-12-31", "2021-01-01"),
])
def test_closed_period_includes_last_day_across_page_and_exports(
    client, monkeypatch, reference, period, anchor, start, end, following,
):
    for day, title in ((end, "Last day of period"), (following, "Following period")):
        assert client.post("/api/events", json={
            "event_type": "fix", "occurred_at": f"{day}T12:00:00", "summary": title,
        }).status_code == 201
    dates = {"as_of": anchor, "day": following} if reference == "both" else {reference: anchor}
    selection = {"period": period, **dates}
    page = client.get("/api/retrospective", params=selection).json()
    assert (page["date_from"], page["date_to"]) == (start, end)
    assert [event["summary"] for event in page["events"]] == ["Last day of period"]
    markdown = client.get("/api/export", params=selection).text
    monkeypatch.setattr(agent, "synthesize_narrative", lambda md, *args, **kwargs: {"ok": True, "narrative": md})
    result = client.post("/api/export/narrative", json=selection)
    assert result.status_code == 200
    narrative = result.json()
    assert (narrative["date_from"], narrative["date_to"]) == (start, end)
    for text in (markdown, narrative["narrative"]):
        assert f"_{start} → {end}_" in text
        assert "Last day of period" in text
        assert "Following period" not in text


def test_spa_serves_index_and_only_explicit_static_assets(client, db_path, monkeypatch):
    dist = db_path.parent / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<h1>WorkLedger</h1>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("// bundled asset", encoding="utf-8")
    (dist / "local-build-notes.txt").write_text("Build scratch", encoding="utf-8")
    monkeypatch.setattr(web, "FRONTEND_DIST", dist)
    with TestClient(web.create_app()) as frontend:
        assert frontend.get("/search").text == "<h1>WorkLedger</h1>"
        assert frontend.get("/assets/app.js").text == "// bundled asset"
        assert frontend.get("/local-build-notes.txt").text == "<h1>WorkLedger</h1>"
        assert frontend.get("/api/missing-route").status_code == 404


def test_disabled_agent_never_starts_model(monkeypatch):
    monkeypatch.setattr(agent.settings, "agent_enabled", False)
    monkeypatch.setattr(agent.settings, "codebuddy_api_key", "test-key")
    monkeypatch.setattr(agent, "_cli_base", lambda: pytest.fail("Disabled agent checked CLI"))
    result = agent.structure_note("A local note")
    assert result["ok"] is False
    assert "disabled" in result["error"].lower()


def test_capture_and_manual_record_when_ai_is_disabled(client, monkeypatch):
    monkeypatch.setattr(agent.settings, "agent_enabled", False)
    note = client.post("/api/inbox", json={"raw_text": "A captured work note"}).json()
    assert client.post(f"/api/inbox/{note['id']}/structure").status_code == 503
    assert client.get("/api/inbox").json()[0]["status"] == "raw"
    manual_url = f"/api/inbox/{note['id']}/commit"
    first = client.post(manual_url, json={"summary": "Edited manual event"})
    second = client.post(manual_url, json={"summary": "Edited manual event"})
    assert first.status_code == second.status_code == 200
    assert first.json()["event"]["summary"] == "Edited manual event"
    assert first.json()["event"]["id"] == second.json()["event"]["id"]
    assert client.get("/api/inbox").json()[0]["status"] == "committed"


def test_review_and_confirm_updates_are_visible_through_web(client, monkeypatch):
    def structure_locally(text, *, model=None):
        return {"ok": True, "events": [{
            "event_type": "fix", "summary": "Draft", "detail": text,
        }]}

    monkeypatch.setattr(agent, "structure_note", structure_locally)
    note_id = client.post("/api/inbox", json={"raw_text": "Original note"}).json()["id"]
    draft = client.post(f"/api/inbox/{note_id}/structure").json()["drafts"][0]
    assert draft["draft"]["detail"] == "Original note"
    draft_url = f"/api/drafts/{draft['id']}"
    updated = client.patch(draft_url, json={"summary": "Saved title"})
    assert updated.json()["draft"]["summary"] == "Saved title"
    final = client.post(f"{draft_url}/confirm", json={"summary": "Reviewed and confirmed"}).json()
    assert final["event"]["summary"] == "Reviewed and confirmed"
    assert client.get("/api/drafts").json() == []
    assert client.patch(draft_url, json={"summary": "Late edit"}).status_code == 409
