"""Event source classification and mine-ownership filtering."""
from __future__ import annotations

import json
import sqlite3

from . import sync_state

SYNC_SOURCES = ("jira-import", "bitbucket-sync")


def event_source(source_agent: str | None) -> str:
    if source_agent == "jira-import":
        return "jira"
    if source_agent == "bitbucket-sync":
        return "bitbucket"
    return "human"


def activity_sql(alias: str = "", *, local: bool = False) -> str:
    """Return the source-backed activity timestamp, falling back to occurrence."""
    p = f"{alias}." if alias else ""

    def timestamp(field: str) -> str:
        value = f"json_extract({p}extra_json, '$.{field}')"
        if local:
            value = f"datetime({value}, 'localtime')"
        return f"COALESCE({value}, {p}occurred_at)"

    return f"""CASE
      WHEN {p}source_agent='jira-import' AND json_valid({p}extra_json)
        THEN {timestamp("jira_updated")}
      WHEN {p}source_agent='bitbucket-sync' AND {p}event_type='pr_created' AND json_valid({p}extra_json)
        THEN {timestamp("bitbucket_updated")}
      ELSE {p}occurred_at END"""


def my_identities(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    states = sync_state.get_states(conn)
    account_id = states.get("jira", {}).get("detail", {}).get("my_account_id")
    uuid = next(
        (s["detail"].get("my_uuid") for s in states.values()
         if s["source"].startswith("bitbucket:") and s["detail"].get("my_uuid")),
        None,
    )
    return account_id, uuid


def mine_predicate(conn: sqlite3.Connection, alias: str = "work_events") -> tuple[str, list]:
    account_id, uuid = my_identities(conn)
    p = f"{alias}." if alias else "work_events."
    sql = f"""(
  COALESCE({p}source_agent, '') NOT IN ('jira-import', 'bitbucket-sync')
  OR ({p}source_agent = 'jira-import' AND json_valid({p}extra_json) AND (
        json_extract({p}extra_json, '$.assignee_account_id') = ?
        OR EXISTS (SELECT 1 FROM json_each(json_extract({p}extra_json, '$.participant_account_ids')) WHERE value = ?)
        OR EXISTS (SELECT 1 FROM work_items w WHERE w.jira_key = {p}jira_key)
        OR EXISTS (
            SELECT 1 FROM work_events pr
            WHERE pr.source_agent='bitbucket-sync' AND pr.event_type='pr_created' AND json_valid(pr.extra_json)
              AND (pr.jira_key = {p}jira_key OR EXISTS (
                  SELECT 1 FROM json_each(json_extract(pr.extra_json, '$.jira_keys')) WHERE value = {p}jira_key))
              AND (json_extract(pr.extra_json, '$.author_uuid') = ?
                   OR EXISTS (SELECT 1 FROM json_each(json_extract(pr.extra_json, '$.reviewers'))
                              WHERE json_extract(value, '$.uuid') = ?))
        )
      ))
  OR ({p}source_agent = 'bitbucket-sync' AND json_valid({p}extra_json) AND (
        json_extract({p}extra_json, '$.author_uuid') = ?
        OR EXISTS (SELECT 1 FROM json_each(json_extract({p}extra_json, '$.reviewers'))
                   WHERE json_extract(value, '$.uuid') = ?)))
)"""
    return sql, [account_id, account_id, uuid, uuid, uuid, uuid]


def mine_predicate_named(conn: sqlite3.Connection, alias: str = "work_events") -> tuple[str, dict]:
    sql, values = mine_predicate(conn, alias)
    names = ["my_account_id", "my_account_id", "my_uuid", "my_uuid", "my_uuid", "my_uuid"]
    for name in names:
        sql = sql.replace("?", f":{name}", 1)
    return sql, dict(zip(names, values, strict=True))


def is_mine_row(source_agent: str | None, extra_json: str | None,
                account_id: str | None, uuid: str | None) -> bool:
    if source_agent not in SYNC_SOURCES:
        return True
    try:
        extra = json.loads(extra_json or "{}")
    except json.JSONDecodeError:
        extra = {}
    if not isinstance(extra, dict):
        return False
    if source_agent == "jira-import":
        return account_id is not None and extra.get("assignee_account_id") == account_id
    if uuid is None:
        return False
    if extra.get("author_uuid") == uuid:
        return True
    reviewers = extra.get("reviewers")
    if not isinstance(reviewers, list):
        return False
    return any(r.get("uuid") == uuid for r in reviewers if isinstance(r, dict))
