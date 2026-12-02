"""MCP server exposing WorkLedger tools for external agents."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Literal

from mcp.server.mcpserver import MCPServer

from .config import settings
from .db import DatabaseError, get_connection, init_db
from .learning_models import LessonCreate, LessonUseCreate
from .schemas import EventCreate, EventUpdate, TodoCreate, TodoUpdate
from .services import events, retrospectives, todos
from .services.reporting import event_window
from .work_item_models import HandoffCreate, WorkItemCreate

mcp = MCPServer("WorkLedger", instructions=(
    "Start by calling get_work_context with the item ID or project/Jira key. "
    "Record a meaningful checkpoint with record_work_handoff, its observed version, "
    "your agent name and a stable source_key. Read context again after a version conflict. "
    "Only record verified results when evidence supports them. Propose lessons for human review."
))


def _conn():
    init_db(settings.db_path)
    return get_connection(settings.db_path)


_TOOL_ERRORS = (DatabaseError, sqlite3.Error, ValueError, OSError)


def _err(e: Exception) -> str:
    if isinstance(e, DatabaseError):
        return json.dumps({"error": str(e), "retryable": e.retryable, "status": e.status_code})
    return json.dumps({"error": str(e)})


@mcp.tool()
def record_event(
    event_type: str,
    occurred_at: str,
    summary: str,
    repo: str | None = None,
    pr_number: int | None = None,
    comment_id: str | None = None,
    jira_key: str | None = None,
    source_key: str | None = None,
    source_agent: str | None = None,
    detail: str | None = None,
    evidence_url: str | None = None,
    root_cause: str | None = None,
    root_cause_confirmed: bool = False,
    verification_result: str | None = None,
    verification_done: bool = False,
    reply_status: str | None = None,
) -> str:
    """Record a work event. Deduplicates by source_key (auto-generated from type+repo+PR+comment if omitted).
    event_type: pr_created|review_finding|comment_analysis|fix|verification|reply_drafted|reply_published|manual
    occurred_at: ISO datetime string. reply_status: draft|published (for reply events)."""
    try:
        data = EventCreate(
            event_type=event_type,
            occurred_at=datetime.fromisoformat(occurred_at),
            summary=summary, repo=repo, pr_number=pr_number, comment_id=comment_id,
            jira_key=jira_key, source_key=source_key, source_agent=source_agent,
            detail=detail, evidence_url=evidence_url, root_cause=root_cause,
            root_cause_confirmed=root_cause_confirmed,
            verification_result=verification_result, verification_done=verification_done,
            reply_status=reply_status,
        )
        result = events.create_event(_conn(), data)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def update_event(
    event_id: int,
    summary: str | None = None,
    detail: str | None = None,
    evidence_url: str | None = None,
    root_cause: str | None = None,
    root_cause_confirmed: bool | None = None,
    verification_result: str | None = None,
    verification_done: bool | None = None,
    reply_status: str | None = None,
) -> str:
    """Update an existing work event by ID. Only provided fields are changed. Sets user_edited flag."""
    try:
        changes = {
            "summary": summary,
            "detail": detail,
            "evidence_url": evidence_url,
            "root_cause": root_cause,
            "root_cause_confirmed": root_cause_confirmed,
            "verification_result": verification_result,
            "verification_done": verification_done,
            "reply_status": reply_status,
        }
        data = EventUpdate.model_validate({key: value for key, value in changes.items() if value is not None})
        result = events.update_event(_conn(), event_id, data, changed_by="mcp_agent")
        if not result:
            return json.dumps({"error": f"Event {event_id} not found"})
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def search_events(
    q: str | None = None,
    repo: str | None = None,
    pr_number: int | None = None,
    jira_key: str | None = None,
    event_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = 1,
    page_size: int = 20,
    source: str | None = None,
    period: Literal["week"] | None = None,
    as_of: date | None = None,
    scope: Literal["all", "mine"] = "all",
) -> str:
    """Search work events by keyword (Chinese/English), repo, PR, Jira, type, source, date range. Returns paginated results.
    source: human|jira|bitbucket; omit for all sources.
    """
    try:
        date_from, date_to = event_window(period, as_of, date_from, date_to)
        items, total = events.search_events(
            _conn(), q=q, repo=repo, pr_number=pr_number, jira_key=jira_key,
            event_type=event_type, date_from=date_from, date_to=date_to,
            page=page, page_size=page_size, source=source, date_basis="activity", scope=scope,
        )
        pages = (total + page_size - 1) // page_size if total else 0
        return json.dumps({"items": items, "total": total, "page": page, "pages": pages}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def get_event_detail(event_id: int) -> str:
    """Get full detail of a work event including evidence links, root cause, and verification."""
    try:
        result = events.get_event(_conn(), event_id)
        if not result:
            return json.dumps({"error": f"Event {event_id} not found"})
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def get_pr_timeline(repo: str, pr_number: int) -> str:
    """Get all events for a specific PR in chronological order."""
    try:
        result = events.get_pr_timeline(_conn(), repo, pr_number)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def create_todo(
    title: str,
    description: str | None = None,
    status: str = "pending",
    event_id: int | None = None,
    wait_target: str | None = None,
    due_date: str | None = None,
    next_followup: str | None = None,
    source_key: str | None = None,
) -> str:
    """Create a to-do/follow-up. status: pending|waiting|done. Optionally link to an event. Deduplicates by source_key."""
    try:
        data = TodoCreate(
            title=title, description=description, status=status,
            event_id=event_id, wait_target=wait_target,
            due_date=due_date, next_followup=next_followup, source_key=source_key,
        )
        result = todos.create_todo(_conn(), data)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def update_todo(
    todo_id: int,
    title: str | None = None,
    status: str | None = None,
    wait_target: str | None = None,
    due_date: str | None = None,
    next_followup: str | None = None,
) -> str:
    """Update a to-do. status: pending|waiting|done. Setting done records completed_at; reopening clears it."""
    try:
        fields = {
            "title": title, "status": status, "wait_target": wait_target,
            "due_date": due_date, "next_followup": next_followup,
        }
        data = TodoUpdate(**{key: value for key, value in fields.items() if value is not None})
        result = todos.update_todo(_conn(), todo_id, data)
        if not result:
            return json.dumps({"error": f"Todo {todo_id} not found"})
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def list_todos(status: str | None = None, page: int = 1) -> str:
    """List to-dos, optionally filtered by status (pending|waiting|done)."""
    try:
        items, total = todos.list_todos(_conn(), status=status, page=page)
        return json.dumps({"items": items, "total": total, "page": page}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def today_followups() -> str:
    """Get to-dos needing attention today: due, follow-up date reached, or no date set."""
    try:
        today = date.today().isoformat()
        items = todos.today_todos(_conn(), today)
        return json.dumps({"today": today, "items": items}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def record_accomplishment(
    title: str,
    occurred_at: str,
    description: str | None = None,
    impact: str | None = None,
    impact_evidence_url: str | None = None,
    is_highlight: bool = False,
    tags: str | None = None,
    source_key: str | None = None,
    event_id: int | None = None,
) -> str:
    """Record an accomplishment for retrospectives. occurred_at: ISO date/datetime."""
    try:
        from .schemas import AccomplishmentCreate
        data = AccomplishmentCreate(
            title=title, occurred_at=datetime.fromisoformat(occurred_at),
            description=description, impact=impact,
            impact_evidence_url=impact_evidence_url,
            is_highlight=is_highlight, tags=tags, source_key=source_key, event_id=event_id,
        )
        result = retrospectives.create_accomplishment(_conn(), data)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def record_case(
    title: str,
    occurred_at: str,
    phenomenon: str = "",
    root_cause: str | None = None,
    root_cause_confirmed: bool = False,
    solution: str | None = None,
    verification: str | None = None,
    verification_done: bool = False,
    tags: str | None = None,
    source_key: str | None = None,
    event_id: int | None = None,
    evidence_url: str | None = None,
) -> str:
    """Record a case/lesson learned. Tracks phenomenon, root cause, solution, and verification."""
    try:
        from .schemas import CaseCreate
        data = CaseCreate(
            title=title, occurred_at=datetime.fromisoformat(occurred_at),
            phenomenon=phenomenon, root_cause=root_cause,
            root_cause_confirmed=root_cause_confirmed,
            solution=solution, verification=verification,
            verification_done=verification_done, tags=tags, source_key=source_key,
            event_id=event_id, evidence_url=evidence_url,
        )
        result = retrospectives.create_case(_conn(), data)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


def _retrospective_date(as_of: str | None, day: str | None) -> date | None:
    reference = as_of or day
    return date.fromisoformat(reference) if reference else None


@mcp.tool()
def retrospective(
    period: str = "year", page: int = 1, page_size: int = 100,
    scope: Literal["all", "mine"] = "mine", as_of: str | None = None, day: str | None = None,
) -> str:
    """Get a page of accomplishments, cases, and events for week|month|quarter|year|all.
    as_of or day: YYYY-MM-DD reference date; returns the period containing it (defaults to today).
    scope: all|mine; defaults to mine, which keeps my events and linked retrospective records.
    """
    try:
        from .services.export import retrospective_page

        result = retrospective_page(
            _conn(), period, page=page, page_size=page_size, scope=scope,
            as_of=_retrospective_date(as_of, day),
        )
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


# --- Master Data: Projects & Sprints ---

@mcp.tool()
def create_project(name: str, key: str, repo: str | None = None, description: str | None = None, color: str = "#2563eb") -> str:
    """Create a project for organizing work events and todos. key: short uppercase code (unique)."""
    try:
        from .services import master_data
        result = master_data.create_project(_conn(), name=name, key=key, repo=repo, description=description, color=color)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def list_projects(include_archived: bool = False) -> str:
    """List all projects. Optionally include archived ones."""
    try:
        from .services import master_data
        result = master_data.list_projects(_conn(), include_archived=include_archived)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def update_project(project_id: int, name: str | None = None, key: str | None = None, repo: str | None = None, description: str | None = None, color: str | None = None, is_archived: bool | None = None) -> str:
    """Update a project's fields. Set is_archived=true to archive."""
    try:
        from .services import master_data
        changes = {
            "name": name, "key": key, "repo": repo, "description": description,
            "color": color, "is_archived": is_archived,
        }
        result = master_data.update_project(
            _conn(), project_id, **{field: val for field, val in changes.items() if val is not None}
        )
        if not result:
            return json.dumps({"error": f"Project {project_id} not found"})
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def delete_project(project_id: int) -> str:
    """Delete a project. Events/todos linked to it will have project_id set to null."""
    try:
        from .services import master_data
        ok = master_data.delete_project(_conn(), project_id)
        return json.dumps({"deleted": ok, "project_id": project_id})
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def create_sprint(project_id: int, name: str, start_date: str, end_date: str, goal: str | None = None, status: str = "planned") -> str:
    """Create a sprint under a project. dates: YYYY-MM-DD. status: planned|active|completed. Only one active sprint per project."""
    try:
        from .services import master_data
        result = master_data.create_sprint(_conn(), project_id=project_id, name=name, start_date=start_date, end_date=end_date, goal=goal, status=status)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def list_sprints(project_id: int | None = None, status: str | None = None) -> str:
    """List sprints, optionally filtered by project and/or status (planned|active|completed)."""
    try:
        from .services import master_data
        result = master_data.list_sprints(_conn(), project_id=project_id, status=status)
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def update_sprint(sprint_id: int, name: str | None = None, goal: str | None = None, start_date: str | None = None, end_date: str | None = None, status: str | None = None) -> str:
    """Update a sprint. Setting status=active auto-deactivates other active sprints in the same project."""
    try:
        from .services import master_data
        changes = {
            "name": name, "goal": goal, "start_date": start_date, "end_date": end_date, "status": status,
        }
        result = master_data.update_sprint(
            _conn(), sprint_id, **{field: val for field, val in changes.items() if val is not None}
        )
        if not result:
            return json.dumps({"error": f"Sprint {sprint_id} not found"})
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def delete_sprint(sprint_id: int) -> str:
    """Delete a sprint. Events/todos linked to it will have sprint_id set to null."""
    try:
        from .services import master_data
        ok = master_data.delete_sprint(_conn(), sprint_id)
        return json.dumps({"deleted": ok, "sprint_id": sprint_id})
    except _TOOL_ERRORS as e:
        return _err(e)


# --- Quick Inbox ---

@mcp.tool()
def capture_note(raw_text: str) -> str:
    """Capture a quick natural-language work note into the inbox. Works offline; structure it later."""
    try:
        from .services import inbox
        return json.dumps(inbox.create_note(_conn(), raw_text), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def list_inbox(status: str | None = None) -> str:
    """List inbox notes. status: raw|structured|committed|discarded (omit for all)."""
    try:
        from .services import inbox
        return json.dumps(inbox.list_notes(_conn(), status=status), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def structure_note(note_id: int) -> str:
    """Use the built-in agent (LLM) to parse an inbox note into draft events. Requires agent key. Drafts need human confirm."""
    try:
        from .agent import structure_note as agent_structure
        from .services import inbox
        note = inbox.get_note(_conn(), note_id)
        if not note:
            return json.dumps({"error": f"Note {note_id} not found"})
        if note["status"] != "raw":
            return json.dumps({"error": "Only unprocessed notes can be structured."})
        result = agent_structure(note["raw_text"])
        if not result.get("ok"):
            return json.dumps(result)
        drafts = inbox.save_drafts(_conn(), note_id, result["events"])
        return json.dumps({"note_id": note_id, "drafts": drafts}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def list_drafts(note_id: int | None = None) -> str:
    """List pending event drafts awaiting confirmation."""
    try:
        from .services import inbox
        return json.dumps(inbox.list_drafts(_conn(), note_id=note_id), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def confirm_draft(draft_id: int) -> str:
    """Confirm a draft event, committing it to work_events. Returns the created event."""
    try:
        from .services import inbox
        return json.dumps(inbox.confirm_draft(_conn(), draft_id), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


# --- Full-text & semantic search ---

@mcp.tool()
def search_fulltext(q: str, repo: str | None = None, event_type: str | None = None, page: int = 1) -> str:
    """Full-text search (FTS5, Chinese + English) over work events. Faster and more accurate than keyword LIKE."""
    try:
        items, total = events.search_fts(_conn(), q, repo=repo, event_type=event_type, page=page)
        return json.dumps({"items": items, "total": total, "page": page}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def search_semantic(question: str) -> str:
    """Answer a vague question about past work. Agent expands it into search keywords, then retrieves matching events. Requires agent key."""
    try:
        from .agent import expand_query
        expansion = expand_query(question)
        if not expansion.get("ok"):
            return json.dumps(expansion)
        keywords = events.split_expansion_keywords(expansion["keywords"])
        if not keywords:
            return _err(ValueError("The model returned no search terms. Try keyword search."))
        items, total = events.search_fts(
            _conn(), "", repo=expansion.get("repo") or None,
            event_type=expansion.get("event_type"), keywords=keywords,
        )
        return json.dumps({"expansion": expansion, "items": items, "total": total}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


# --- Export ---

@mcp.tool()
def export_retrospective(
    period: str = "year", scope: str = "mine", as_of: str | None = None, day: str | None = None,
) -> str:
    """Export Markdown with evidence. period: week|month|quarter|year|all.
    as_of or day: YYYY-MM-DD reference date; exports the period containing it (defaults to today).
    scope: all|mine; defaults to mine, which keeps only my work events.
    """
    try:
        from .services import export
        return export.export_markdown(
            _conn(), period, as_of=_retrospective_date(as_of, day), scope=scope,
        )
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def export_narrative(
    period: str = "year", scope: str = "mine", as_of: str | None = None, day: str | None = None,
) -> str:
    """Agent-synthesized prose retrospective grounded in recorded work. Requires agent key. States coverage gaps, no fabrication.
    period: week|month|quarter|year|all. as_of or day: YYYY-MM-DD reference date (defaults to today).
    scope: all|mine; defaults to mine, which keeps only my work events.
    """
    try:
        from .agent import synthesize_narrative
        from .services import export
        md, coverage = export.narrative_input(
            _conn(), period, as_of=_retrospective_date(as_of, day), scope=scope,
        )
        result = synthesize_narrative(md, period)
        return json.dumps({**result, "coverage": coverage}, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


# --- Insights & evidence ---

@mcp.tool()
def get_insights(scope: str = "mine", period: Literal["week"] | None = None, as_of: date | None = None,
                 date_from: str | None = None, date_to: str | None = None) -> str:
    """Aggregated insights: totals, events by type/repo/project/month/source, top root causes, todo status, snapshot count.
    scope: all|mine; defaults to mine, which keeps only my events and linked retrospective records.
    """
    try:
        from .services import insights
        date_from, date_to = event_window(period, as_of, date_from, date_to)
        return json.dumps(insights.get_insights(_conn(), scope=scope, date_from=date_from, date_to=date_to), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def snapshot_evidence(event_id: int) -> str:
    """Fetch and store the evidence URL content for an event so it survives link rot. Best-effort; reports captured/failed/inaccessible."""
    try:
        from .services import evidence
        return json.dumps(evidence.capture_snapshot(_conn(), event_id), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def create_work_item(data: WorkItemCreate) -> str:
    """Start tracking work, optionally using a historical source event. Supply actor and stable source_key."""
    from .services import work_items
    try:
        return json.dumps(work_items.create_work_item(_conn(), data), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def get_work_context(
    item_id: int | None = None, project_id: int | None = None, jira_key: str | None = None,
    page: int = 1, open_only: bool = False,
) -> str:
    """Resume by item ID or discover items by project/Jira. An ID returns evidence, handoffs, todos and lessons."""
    from .services import work_items
    try:
        conn = _conn()
        if item_id is not None:
            context = work_items.get_work_item_context(conn, item_id)
            if context is None:
                raise DatabaseError(f"Work item {item_id} not found.", status_code=404)
            return json.dumps(context, ensure_ascii=False)
        if page < 1:
            raise ValueError("Page must be positive.")
        items, total = work_items.list_work_items(
            conn, project_id=project_id, jira_key=jira_key, page=page, page_size=20, open_only=open_only,
        )
        if jira_key and total == 1 and items:
            return json.dumps(work_items.get_work_item_context(conn, items[0]["id"]), ensure_ascii=False)
        result = {"items": items, "total": total, "page": page}
        if jira_key and not total:
            history, _ = events.search_events(conn, project_id=project_id, jira_key=jira_key.upper(), page=page)
            result["historical_events"] = history
        return json.dumps(result, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def record_work_handoff(item_id: int, data: HandoffCreate) -> str:
    """Atomically checkpoint progress, evidence and a follow-up. Retry the exact request with its source_key."""
    from .services import work_items
    try:
        return json.dumps(work_items.record_handoff(_conn(), item_id, data), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def get_weekly_review(day: date | None = None, project_id: int | None = None, scope: str = "mine",
                      as_of: date | None = None) -> str:
    """Read a Monday–Sunday report with grouped evidence and retrospective records.
    scope: all|mine; defaults to mine, which keeps only events backed by my identity.
    """
    from .services import work_review
    try:
        return json.dumps(work_review.weekly_review(_conn(), as_of or day, project_id, scope), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def propose_lesson(data: LessonCreate) -> str:
    """Propose a sourced skill or process lesson for review in the Lessons page."""
    from .services import learning
    try:
        return json.dumps(learning.create_lesson(_conn(), data), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def recall_lessons(query: str, project_id: int | None = None) -> str:
    """Retrieve relevant confirmed lessons including applicability, limits, source and matching reasons."""
    from .services import learning
    try:
        return json.dumps(learning.recall_lessons(_conn(), query, project_id=project_id), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def record_lesson_use(lesson_id: int, data: LessonUseCreate) -> str:
    """Record how a confirmed lesson applied on another work item, including observed outcome."""
    from .services import learning
    try:
        return json.dumps(learning.record_lesson_use(_conn(), lesson_id, **data.model_dump()), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def sync_jira() -> str:
    """Refresh Jira RW/AIP snapshots and auto work items. Returns counts and freshness."""
    from .services import sync_jira as service
    try:
        return json.dumps(service.sync_jira(_conn()), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def sync_bitbucket() -> str:
    """Refresh my Bitbucket PRs (author or reviewer, last 30 days) across configured repos."""
    from .services import sync_bitbucket as service
    try:
        return json.dumps(service.sync_bitbucket(_conn()), ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def get_project_summary(key: str, window: str = "7d", scope: str = "mine", as_of: date | None = None) -> str:
    """Read project tickets, PRs, todos, work items, counts and sync freshness.
    window: 'week' = Monday-Sunday calendar week (same as weekly/export) or 'Nd' rolling days (1-90).
    tickets.inventory and tickets.counts give current stock. tickets.completed_in_window lists each
    ticket with an observed completion in the local reporting window, including reopened tickets.
    scope: all|mine; defaults to mine, which keeps only my tickets and PRs.
    """
    from .services import summary
    try:
        return json.dumps(summary.project_summary(_conn(), key, window, scope, as_of), ensure_ascii=False)
    except KeyError as e:
        return json.dumps({"error": str(e)})
    except _TOOL_ERRORS as e:
        return _err(e)


@mcp.tool()
def get_sync_status() -> str:
    """Last sync time, errors and staleness per source (jira, bitbucket repos)."""
    from .services import sync_state
    try:
        states = sync_state.get_states(_conn())
        return json.dumps({
            source: {**state, "stale": sync_state.is_stale(state, settings.sync_interval_minutes)}
            for source, state in states.items()
        }, ensure_ascii=False)
    except _TOOL_ERRORS as e:
        return _err(e)


def main():
    mcp.run()


if __name__ == "__main__":
    main()
