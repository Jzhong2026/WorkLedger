"""Assistant-facing project summary with explicit freshness."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta

from ..config import settings
from .reporting import report_week
from . import jira_import, sources, sync_state


def parse_window(window: str) -> int | None:
    """Return rolling days, or None for a Monday-based calendar week."""
    if window.strip().lower() == "week":
        return None
    match = re.fullmatch(r"(\d+)d", window.strip())
    if not match or not 1 <= int(match.group(1)) <= 90:
        raise ValueError("Window must be 'week' or look like '7d' (1-90 days).")
    return int(match.group(1))


def _report_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone()


def _ticket(row: sqlite3.Row, item_ids: dict, extra: dict) -> dict:
    done = jira_import.is_done(extra.get("status_category"), extra.get("status"))
    return {
        "key": row["jira_key"], "summary": row["summary"],
        "status": extra.get("status"), "assignee": extra.get("assignee_name"),
        "updated": extra.get("jira_updated"), "url": extra.get("jira_url"),
        "work_item_id": item_ids.get(row["jira_key"]),
        "done": done,
        "completed_at": jira_import.completion_time(extra),
    }


def project_summary(conn: sqlite3.Connection, key: str, window: str = "7d", scope: str = "mine",
                    as_of: date | None = None) -> dict:
    """Return project data, defaulting to my tickets and PRs."""
    if scope not in ("all", "mine"):
        raise ValueError("Scope must be 'all' or 'mine'.")
    days = parse_window(window)
    project = conn.execute("SELECT * FROM projects WHERE key=?", (key.strip().upper(),)).fetchone()
    if project is None:
        raise KeyError(f"Project {key.strip().upper()} not found")
    today = date.today()
    if days is None:
        first, last = report_week(as_of, today=today)
        start, end = first.isoformat(), last.isoformat()
        window_meta = {"kind": "calendar_week", "days": 7, "from": start, "to": end}
    else:
        anchor = as_of or today
        start = (anchor - timedelta(days=days)).isoformat()
        end = anchor.isoformat()
        window_meta = {"kind": "rolling", "days": days, "from": start, "to": end}

    item_ids = {
        row["jira_key"]: row["id"]
        for row in conn.execute(
            "SELECT id, jira_key FROM work_items WHERE jira_key IS NOT NULL AND project_id=?",
            (project["id"],),
        )
    }
    states = sync_state.get_states(conn)
    _, my_uuid = sources.my_identities(conn)
    ticket_sql = (
        "SELECT e.jira_key, e.summary, e.extra_json FROM work_events e "
        "WHERE e.source_agent='jira-import' AND e.jira_key IS NOT NULL AND e.project_id=?"
    )
    ticket_params = [project["id"]]
    if scope == "mine":
        mine_sql, mine_params = sources.mine_predicate(conn, alias="e")
        ticket_sql += f" AND {mine_sql}"
        ticket_params.extend(mine_params)
    ticket_rows = conn.execute(ticket_sql + " ORDER BY e.jira_key", ticket_params).fetchall()
    tickets = []
    changed = []
    completions = []
    first_day, last_day = date.fromisoformat(start), date.fromisoformat(end)
    for row in ticket_rows:
        extra = json.loads(row["extra_json"] or "{}")
        ticket = _ticket(row, item_ids, extra)
        tickets.append(ticket)
        updated = _report_time(ticket["updated"])
        if updated and first_day <= updated.date() <= last_day:
            changed.append(ticket)
        matches = []
        for value in [*extra.get("jira_past_completions", []), ticket["completed_at"]]:
            stamp = _report_time(value)
            if stamp and first_day <= stamp.date() <= last_day:
                matches.append((stamp, value))
        if matches:
            latest, value = max(matches)
            completions.append((latest, {**ticket, "completed_at": value}))
    completions.sort(key=lambda pair: pair[0], reverse=True)
    by_status: dict[str, int] = {}
    for ticket in tickets:
        name = ticket["status"] or "?"
        by_status[name] = by_status.get(name, 0) + 1
    open_tickets = [t for t in tickets if not t["done"]]
    done_tickets = [t for t in tickets if t["done"]]
    inventory = {"open": len(open_tickets), "done": len(done_tickets), "by_status": by_status}

    prs = []
    if key.strip().upper() == settings.sync_bitbucket_project.upper():
        repos = [f"{settings.sync_bitbucket_workspace}/{r.strip()}" for r in settings.sync_bitbucket_repos.split(",") if r.strip()]
        placeholders = ", ".join("?" for _ in repos)
        for row in conn.execute(
            f"SELECT repo, pr_number, summary, extra_json FROM work_events "
            f"WHERE source_agent='bitbucket-sync' AND event_type='pr_created' AND repo IN ({placeholders})",
            repos,
        ):
            extra = json.loads(row["extra_json"] or "{}")
            state = extra.get("state")
            updated = _report_time(extra.get("bitbucket_updated"))
            if state != "OPEN" and not (updated and first_day <= updated.date() <= last_day):
                continue
            reviewers = extra.get("reviewers") or []
            mine_review = next(
                (r for r in reviewers if my_uuid is not None and r.get("uuid") == my_uuid), None
            )
            prs.append({
                "repo": row["repo"], "pr_number": row["pr_number"], "title": row["summary"],
                "state": state, "author": extra.get("author"), "reviewers": reviewers,
                "updated_on": extra.get("bitbucket_updated"), "url": extra.get("url"),
                "jira_keys": extra.get("jira_keys") or [],
                "mine": {
                    "authored": my_uuid is not None and extra.get("author_uuid") == my_uuid,
                    "reviewing": mine_review is not None,
                    "needs_my_review": state == "OPEN" and mine_review is not None and not mine_review.get("approved"),
                },
            })
    if scope == "mine":
        prs = [p for p in prs if p["mine"]["authored"] or p["mine"]["reviewing"]]
    pr_counts = {
        "open": sum(1 for p in prs if p["state"] == "OPEN"),
        "merged": sum(1 for p in prs if p["state"] == "MERGED"),
        "needs_review": sum(1 for p in prs if p["mine"]["needs_my_review"]),
    }

    overdue = [dict(r) for r in conn.execute(
        "SELECT t.id, t.title, t.due_date, t.status, p.key AS project_key FROM todos t "
        "LEFT JOIN work_events e ON t.event_id = e.id "
        "LEFT JOIN projects p ON p.id = COALESCE(t.project_id, e.project_id) "
        "WHERE t.status != 'done' AND t.due_date IS NOT NULL AND t.due_date < ? ORDER BY t.due_date",
        (today.isoformat(),),
    )]
    project_open = [dict(r) for r in conn.execute(
        "SELECT t.id, t.title, t.status, t.due_date, t.next_followup FROM todos t "
        "LEFT JOIN work_events e ON t.event_id = e.id "
        "WHERE COALESCE(t.project_id, e.project_id) = ? AND t.status != 'done' ORDER BY t.due_date",
        (project["id"],),
    )]
    due_today = [dict(r) for r in conn.execute(
        "SELECT t.id, t.title, t.status, t.due_date FROM todos t "
        "LEFT JOIN work_events e ON t.event_id = e.id "
        "WHERE COALESCE(t.project_id, e.project_id) = ? AND t.status != 'done' AND t.due_date=?",
        (project["id"], today.isoformat()),
    )]
    items = [dict(r) for r in conn.execute(
        "SELECT id, title, stage, jira_key, next_step, followup_date, needs_decision FROM work_items "
        "WHERE project_id=? AND stage != 'done' ORDER BY needs_decision DESC, updated_at DESC",
        (project["id"],),
    )]
    return {
        "project": {"id": project["id"], "key": project["key"], "name": project["name"]},
        "window": window_meta,
        "scope": scope,
        "generated_at": sync_state.utc_now_iso(),
        "tickets": {
            "inventory": inventory, "counts": inventory,
            "open": open_tickets, "changed_in_window": changed,
            "completed_in_window": [ticket for _, ticket in completions],
        },
        "prs": {"counts": pr_counts, "items": prs},
        "todos": {"overdue_global": overdue, "project_open": project_open, "due_today": due_today},
        "work_items": {
            "open": len(items), "needs_decision": sum(1 for i in items if i["needs_decision"]), "items": items,
        },
        "sync": {
            source: {**state, "stale": sync_state.is_stale(state, settings.sync_interval_minutes)}
            for source, state in states.items()
        },
    }
