# WorkLedger

WorkLedger is a personal work ledger for connecting notes, Jira issues, pull requests,
follow-ups, and evidence. The browser app and stdio MCP server share a SQLite database.

- Use **Today** for due and unscheduled follow-ups.
- Use **Project progress** to track work items, decisions, blockers, next owners and handoffs
  shared with your external agents. Select an existing Jira event to start tracking past work.
- Use **Weekly review** to prepare a Monday–Sunday report from events, confirmed accomplishments
  and applications of lessons. Review suggested highlights before saving them.
- Use **Lessons** to turn a skill or process improvement into a sourced practice, then record
  how it worked on another assignment. Confirmed lessons are included in relevant agent context.
- Use **Inbox** to capture a note, then record it manually or review an AI-generated draft.
- Use **Search** to retrieve past work by text, date, project, Jira key, or PR.
- Create an accomplishment or case from an event to retain its source and evidence.
- Use **Retrospective** to export the selected period as complete Markdown.

See the [Quick Start](examples/quickstart.md) for installation, configuration, Jira import,
and backup. See [SKILL.md](SKILL.md) for MCP tool use.

## Live sync, summary, and health

Set `ATLASSIAN_USER_EMAIL`, `ATLASSIAN_API_TOKEN`, and `TWG_CLI_PATH` in `.env` (never
committed) and restart the server. Sync then also runs in the background every
`SYNC_INTERVAL_MINUTES` (default 15; `0` disables polling).

- `POST /api/sync/jira`, `POST /api/sync/bitbucket`, or `POST /api/sync` for both.
  `GET /api/sync/status` reports the last attempt, success, error, and staleness per source.
- Jira sync refreshes the same snapshots as the import script, at project level
  (`SYNC_JIRA_PROJECTS`, default `RW,AIP`) minus `SYNC_JIRA_EXCLUDE` (`AIP-96`), restricted to
  tickets assigned to you, updated within `SYNC_JIRA_WINDOW_DAYS` (default 30), or previously
  imported — not every project ticket. It pages through up to 5000 issues; when that cap is
  hit (`truncated: true`) it merges one unbounded `assignee = currentUser()` query so your
  own tickets are never dropped. twg socket failures retry up to twice (1s, then 3s backoff)
  before the error is recorded. Identity is your Jira `accountId`, not your display name.
  Tickets assigned to you in an active stage become work items automatically; backlog tickets
  and tickets already done at the previous sync stay events only.
- Bitbucket sync covers only PRs you authored or review in `SYNC_BITBUCKET_REPOS`, updated
  within `SYNC_BITBUCKET_WINDOW_DAYS` (default 30). Each PR is a single `pr_created` anchor
  whose metadata carries state, reviewers, and Jira keys — no transition events are invented.
  A PR observed as MERGED also records an idempotent accomplishment
  (`source_key` `bitbucket-merge:<repo>:pr:<id>`); set
  `SYNC_RECORD_MERGE_ACCOMPLISHMENTS=false` to disable.
- `GET /api/summary/project?key=RW&window=7d` returns ticket and PR data, open work items,
  to-dos, and per-source freshness (`stale`) in one call. `tickets.inventory` is the current
  stock, also available as `tickets.counts`. `tickets.completed_in_window` lists each ticket
  once with its latest observed completion in the window, including tickets later reopened.
  The report uses the server's local time zone. Imports preserve completion dates seen in Jira
  snapshots. Transitions between snapshots are visible only when a snapshot contains their date.
  `window=week` is the same Monday–Sunday week used by weekly/export;
  `Nd` is a rolling window. It defaults to `scope=mine`; add `scope=all` for the full project.
  `GET /api/health` reports database status, schema version, and the same freshness.
- `GET /api/export?period=week&as_of=YYYY-MM-DD` exports Monday–Sunday Markdown for the
  period containing that date (defaults to today, scope=mine).
- `GET /api/retrospective?period=week&as_of=YYYY-MM-DD` defaults to mine and groups events by source
  (`events_by_source`); the web Retrospective page defaults to this week + mine and shows
  Human / Jira / Bitbucket sections. Past months, quarters and years cover the entire calendar
  period in the page, Markdown and narrative exports.
- `GET /api/work-review/weekly` groups the week's evidence by work item, Jira key, or PR;
  Weekly, retrospective, Markdown export and narrative export accept either `day` or `as_of`.
  When both are supplied, `as_of` takes precedence. A supplied date selects its Monday–Sunday
  week. With no reference date, Monday opens the previous complete week and other
  days open the current week. The same default applies to weekly exports and summaries.
  `GET /api/insights?period=week` and `GET /api/events?period=week` accept `as_of`
  for historical weeks. Use the same scope across endpoints for matching event counts.
  Jira and Bitbucket activity is dated in server local time using the source update,
  falling back to the recorded occurrence. Events remain paginated.
  `POST /api/work-review/weekly/candidates` drafts AI highlights from the same records.
- Daily read surfaces default to `scope=mine` (summary, retrospective, export, weekly,
  insights, and discover); explicit `scope=all` keeps full-project views. Mine includes
  tickets currently assigned to you, historical participants, your work items, and tickets
  referenced by PRs you authored or reviewed — so completed tickets do not disappear when
  the Jira assignee is cleared. Manual records always stay. The topbar Weekly and Insights
  pages and the work-item discover panel expose Mine/All toggles.
- Insights also supports `source=human|jira|bitbucket` drill-down from the **By source**
  chart; event search and `GET /api/events` accept the same source filter. Full-text search
  indexes Jira keys, so `RW-82353` and `82353` both match without `jira_key=`.
- Events are separated by origin: Insights shows a **By source** chart (human / jira /
  bitbucket) and its type chart counts manual records only; the export renders
  `Human records`, `Jira snapshots`, and `Bitbucket PRs` subsections with activity dates;
  weekly evidence rows carry a source badge.
- `GET /api/work-items/discover` stays paginated and defaults to `scope=mine`; `total` is
  the full count while `items` is the current page (page_size 10 in the web form).
- The topbar **Sync** chip aggregates per-source freshness (green fresh, amber stale, red
  error) and shows **Syncing…** while a sync runs. Click it for last-success times, recent
  errors, a `truncated` badge when the Jira cap was hit, and a **Sync now** button.

Local IDE agents reach the same data over stdio MCP; copy `examples/mcp-config.json`.

Manual capture, search, follow-ups, and Markdown export work locally. Optional drafting,
AI search, and narrative generation send the selected input to CodeBuddy. Capturing an
evidence snapshot requests the evidence URL and stores readable text in SQLite.
