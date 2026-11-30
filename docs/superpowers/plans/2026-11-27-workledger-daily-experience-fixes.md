# WorkLedger 第三轮日常体验修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 默认 mine、Insights 不被 Jira 快照淹没且可下钻、Retrospective mine+来源分节、票号可全文搜索、完成票不丢失、周窗口统一，并补同步芯片/next_step/discover 打磨。

**Architecture:** 保留现有 FastAPI/SQLite/Vue 结构。新增 migration 011 重建 FTS；sources.py 扩展参与证据与活动时间；各读服务复用同一 scope/source/activity 规则。底层 event_type/stage 闭集不变。

**Tech Stack:** Python 3.14 / FastAPI / SQLite FTS5+JSON1 / Vue 3 + vue-tsc / Chart.js

**Spec:** `docs/superpowers/specs/2026-11-27-workledger-daily-experience-fixes-design.md`

## Global Constraints

- 解释器 `.venv/Scripts/python.exe`；pytest 必须 `--basetemp="D:\tmp\Debug\pytest-workledger"`。
- Git：main，不新建分支；英文祈使句提交信息；每任务 commit 后 `git push origin main`（预授权，瞬时 SSH 中断重试一次）。
- 绝不提交 `.env`、`data/`、截图；临时产物放 `D:\tmp\Debug\`。
- 不回退：分页/分块刷新、历史 Done 不建 item、PR 锚点-only、accountId 归属、AIP-96 排除、event_type/stage CHECK 闭集、失败只记录不崩。
- discover 保持分页；`total` 与当前页 `items` 分离，禁止一次全量返回。
- 日常入口默认 mine，显式 `scope=all` 保留全量；非法 scope/source 422。
- 前端构建 `cd frontend && npm run build`（vue-tsc 必须过）；UI 验证用无头 Chrome 截图，不开 GUI。
- 测试基线：194 passed。

---

### Task 1: FTS 票号索引 migration 011

**Files:**
- Create: `src/workledger/migrations/011_fts_jira_key.sql`
- Test: `tests/test_search.py`

**Interfaces:**
- Produces: FTS5 `work_events_fts` 列 `summary, detail, root_cause, jira_key`；现有 `events.search_fts` 无需改签名即可命中票号。

- [ ] **Step 1: 写失败测试**（追加 tests/test_search.py）

```python
def test_ticket_key_and_digits_are_searchable(conn):
    from workledger.schemas import EventCreate
    from workledger.services import events
    from datetime import UTC, datetime

    events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime.now(UTC),
        summary="Atlas forms", jira_key="RW-82353", source_agent="jira-import",
    ))
    assert events.search_fts(conn, "RW-82353")[1] == 1
    assert events.search_fts(conn, "82353")[1] == 1


def test_ticket_key_index_updates_on_edit(conn):
    from workledger.schemas import EventCreate, EventUpdate
    from workledger.services import events
    from datetime import UTC, datetime

    row = events.create_event(conn, EventCreate(
        event_type="manual", occurred_at=datetime.now(UTC),
        summary="Atlas forms", jira_key="RW-82353",
    ))
    events.update_event(conn, row["id"], EventUpdate(jira_key="RW-99999"))
    assert events.search_fts(conn, "82353")[1] == 0
    assert events.search_fts(conn, "99999")[1] == 1
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_search.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL（票号 0 条）

- [ ] **Step 3: 实现 migration**

`src/workledger/migrations/011_fts_jira_key.sql`:
```sql
DROP TRIGGER work_events_ai;
DROP TRIGGER work_events_ad;
DROP TRIGGER work_events_au;
DROP TABLE work_events_fts;

CREATE VIRTUAL TABLE work_events_fts USING fts5(
    summary, detail, root_cause, jira_key,
    content='work_events', content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER work_events_ai AFTER INSERT ON work_events BEGIN
    INSERT INTO work_events_fts(rowid, summary, detail, root_cause, jira_key)
    VALUES (new.id, new.summary, new.detail, new.root_cause, new.jira_key);
END;

CREATE TRIGGER work_events_ad AFTER DELETE ON work_events BEGIN
    INSERT INTO work_events_fts(work_events_fts, rowid, summary, detail, root_cause, jira_key)
    VALUES ('delete', old.id, old.summary, old.detail, old.root_cause, old.jira_key);
END;

CREATE TRIGGER work_events_au AFTER UPDATE ON work_events BEGIN
    INSERT INTO work_events_fts(work_events_fts, rowid, summary, detail, root_cause, jira_key)
    VALUES ('delete', old.id, old.summary, old.detail, old.root_cause, old.jira_key);
    INSERT INTO work_events_fts(rowid, summary, detail, root_cause, jira_key)
    VALUES (new.id, new.summary, new.detail, new.root_cause, new.jira_key);
END;

INSERT INTO work_events_fts(rowid, summary, detail, root_cause, jira_key)
SELECT id, summary, detail, root_cause, jira_key FROM work_events;
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_search.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: 全绿

- [ ] **Step 5: 全套回归 + 提交**

Run: `.venv/Scripts/python.exe -m pytest tests/ -q --basetemp="D:\tmp\Debug\pytest-workledger"`（Expected: 196 passed）
```bash
git add src/workledger/migrations/011_fts_jira_key.sql tests/test_search.py
git commit -m "Index Jira keys in full-text search"
git push origin main
```

---

### Task 2: mine 参与证据（完成票不丢）

**Files:**
- Modify: `src/workledger/services/jira_import.py`
- Modify: `src/workledger/services/sources.py`
- Modify: `src/workledger/services/summary.py`
- Modify: `src/workledger/services/work_review.py`
- Test: `tests/test_scope_mine.py`

**Interfaces:**
- Consumes: Task 1 无依赖；现有 `sources.my_identities`
- Produces:
  - Jira extra_json 新增 `participant_account_ids: list[str]`
  - `sources.mine_predicate(conn, alias="") -> (sql, params)` 扩展为当前/历史经办人 + work item + 我的 PR 证据
  - `sources.mine_predicate_named(conn, alias="") -> (sql, dict)` 供 weekly 命名参数查询
  - summary/weekly 的 mine 使用 SQL 谓词，不再只按当前 assignee

- [ ] **Step 1: 写失败测试**（追加 tests/test_scope_mine.py）

```python
def test_mine_includes_done_ticket_with_my_merged_pr(conn):
    from workledger.services import master_data, sources, summary, sync_state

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
    assert result["tickets"]["counts"]["done"] == 1
    assert result["tickets"]["counts"]["open"] == 0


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
    assert result["tickets"]["counts"]["done"] == 1
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_scope_mine.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL（done=0 / tracked缺失）

- [ ] **Step 3: 实现**

**jira_import.py**：在 `_import_issue` 写 assignee 字段处，保留历史参与人：
```python
    if "assignee" in fields:
        assignee = fields.get("assignee") or {}
        metadata["assignee_account_id"] = assignee.get("accountId")
        metadata["assignee_name"] = assignee.get("displayName")
        participants = set(metadata.get("participant_account_ids") or [])
        if assignee.get("accountId"):
            participants.add(assignee["accountId"])
        if participants:
            metadata["participant_account_ids"] = sorted(participants)
```

**sources.py**：扩展 `mine_predicate`，并新增 named 版本：
```python
def mine_predicate(conn: sqlite3.Connection, alias: str = "") -> tuple[str, list]:
    account_id, uuid = my_identities(conn)
    p = f"{alias}." if alias else ""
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


def mine_predicate_named(conn: sqlite3.Connection, alias: str = "") -> tuple[str, dict]:
    sql, values = mine_predicate(conn, alias)
    names = ["my_account_id", "my_account_id", "my_uuid", "my_uuid", "my_uuid", "my_uuid"]
    for name in names:
        sql = sql.replace("?", f":{name}", 1)
    return sql, dict(zip(names, values, strict=True))
```

**summary.py**：ticket 查询加 alias，mine 时直接追加 SQL 谓词：
```python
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
```
删除原 Python `if scope == "mine": ticket_rows = ...` 过滤。

**work_review.py**：删除 Python 后过滤，主查询 WHERE 追加 named 谓词：
```python
    if scope == "mine":
        mine_sql, mine_params = sources.mine_predicate_named(conn, alias="e")
        params.update(mine_params)
        where_mine = f" AND {mine_sql}"
    else:
        where_mine = ""
```
在主 SQL 的项目条件后插入 `{where_mine}`（用 f-string；其余命名参数不变）。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_scope_mine.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: 全绿

- [ ] **Step 5: 全套回归 + 提交**

Run: `.venv/Scripts/python.exe -m pytest tests/ -q --basetemp="D:\tmp\Debug\pytest-workledger"`
```bash
git add src/workledger/services/jira_import.py src/workledger/services/sources.py src/workledger/services/summary.py src/workledger/services/work_review.py tests/test_scope_mine.py
git commit -m "Include completed tickets in mine scope via participation evidence"
git push origin main
```

---

### Task 3: 日常入口默认 mine（后端 + MCP）

**Files:**
- Modify: `src/workledger/services/summary.py`、`services/export.py`、`services/work_review.py`
- Modify: `src/workledger/routers/summary.py`、`routers/api.py`、`routers/work_review.py`、`routers/inputs.py`
- Modify: `src/workledger/mcp_server.py`
- Test: `tests/test_scope_mine.py`、`tests/test_export.py`、`tests/test_weekly_review.py`

**Interfaces:**
- Produces: summary/export/weekly 的 service/router/MCP 默认 `scope="mine"`；显式 all 不变。

- [ ] **Step 1: 写失败测试**

```python
def test_daily_services_default_to_mine(conn):
    from workledger.services import export, summary, work_review
    # seed one mine + one other event; no scope argument
    # assert summary/weekly/export only include mine
```
测试需使用现有 fixture 模式；断言 `project_summary(conn,"RW")["scope"]=="mine"`、`weekly_review(conn)` 不含他人事件、`export_markdown(conn,"all")` 不含他人摘要。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_scope_mine.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL（默认 all）

- [ ] **Step 3: 改默认值**

- `summary.project_summary(..., scope="mine")`；router `scope: Literal["all","mine"]="mine"`；MCP `get_project_summary(..., scope="mine")`。
- `export.export_markdown(..., scope="mine")`、`narrative_input(..., scope="mine")`；`/api/export` 默认 mine；`NarrativeRequest.scope="mine"`；MCP `export_retrospective(..., scope="mine")`。
- `work_review.weekly_review(..., scope="mine")`；`/api/work-review/weekly` 默认 mine；`WeeklyRequest.scope="mine"`；MCP `get_weekly_review(..., scope="mine")`。
- docstring 更新为默认 mine。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_scope_mine.py tests/test_export.py tests/test_weekly_review.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: 全绿（旧测试若依赖默认 all，改为显式 scope="all"）

- [ ] **Step 5: 全套回归 + 提交**

```bash
git add src/workledger/services/summary.py src/workledger/services/export.py src/workledger/services/work_review.py src/workledger/routers/summary.py src/workledger/routers/api.py src/workledger/routers/work_review.py src/workledger/routers/inputs.py src/workledger/mcp_server.py tests/test_scope_mine.py tests/test_export.py tests/test_weekly_review.py
git commit -m "Default daily read surfaces to mine scope"
git push origin main
```

---

### Task 4: Insights scope + source 下钻 + SearchView

**Files:**
- Modify: `src/workledger/services/events.py`（source 过滤）
- Modify: `src/workledger/services/insights.py`
- Modify: `src/workledger/routers/api.py`（/events、/insights）
- Modify: `src/workledger/mcp_server.py`（search_events source）
- Modify: `frontend/src/types/index.ts`、`frontend/src/views/InsightsView.vue`、`frontend/src/views/SearchView.vue`
- Test: `tests/test_insights.py`、`tests/test_search.py`

**Interfaces:**
- Produces: `events.search_events(..., source: str|None=None)`；`insights.get_insights(..., scope="mine")` 返回 scope；by_source filters 带 source+scope。

- [ ] **Step 1: 写失败测试**

```python
def test_insights_defaults_to_mine_and_source_drilldown(conn):
    from workledger.services import insights, sync_state
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    # seed mine jira + other jira + human
    result = insights.get_insights(conn)
    assert result["scope"] == "mine"
    assert result["totals"]["events"] == 2  # mine jira + human
    by_source = {r["label"]: r for r in result["by_source"]}
    assert by_source["jira"]["filters"]["source"] == "jira"
    assert by_source["jira"]["filters"]["scope"] == "mine"
    assert by_source["human"]["filters"]["source"] == "human"


def test_search_source_filter(conn):
    from workledger.services import events
    # seed jira-import / bitbucket-sync / human
    assert events.search_events(conn, source="jira")[1] == 1
    assert events.search_events(conn, source="human")[1] == 1
    with pytest.raises(ValueError):
        events.search_events(conn, source="bogus")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_insights.py tests/test_search.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL

- [ ] **Step 3: 实现**

**events.py**：search_events 签名加 `source: str | None = None`；校验并追加：
```python
    if source not in (None, "human", "jira", "bitbucket"):
        raise ValueError("Source must be human, jira, or bitbucket.")
    if source == "human":
        conditions.append("COALESCE(source_agent, '') NOT IN ('jira-import', 'bitbucket-sync')")
    elif source == "jira":
        conditions.append("source_agent = 'jira-import'")
    elif source == "bitbucket":
        conditions.append("source_agent = 'bitbucket-sync'")
```

**insights.py**：`get_insights(..., scope="mine")`；构造 event_where 后追加 `sources.mine_predicate(conn, alias="e")`；accomplishments/cases 的 join 条件加 `(e.id IS NULL OR <mine predicate alias e>)`；返回 `"scope": scope`。by_source lambda 改为 `{"source": row["label"], "scope": scope}`；by_type lambda 改为 `{"event_type": row["label"], "source": "human", "scope": scope}`。

**routers/api.py**：`/events` 加 `source: Literal["human","jira","bitbucket"]|None` 透传；`/insights` 加 `scope: Literal["all","mine"]="mine"` 透传。
**MCP search_events** 加 `source: str|None=None` 透传。

**frontend types**：`InsightsFilters` 加 `scope?: 'all'|'mine'`；`EventSearchFilters` 加 `source?: 'human'|'jira'|'bitbucket'`；`Insights` 加 `scope`。
**InsightsView**：filters 从 route 读 scope，默认 mine；表单加 Mine/All select；by_source `:link-for="eventLink"`；apply 带 scope。
**SearchView**：readFilters/search 加 source；advanced filters 加 Source select（All/Human/Jira/Bitbucket）。

- [ ] **Step 4: 前端构建 + 后端测试**

Run: `cd frontend && npm run build`
Run: `.venv/Scripts/python.exe -m pytest tests/test_insights.py tests/test_search.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add src/workledger/services/events.py src/workledger/services/insights.py src/workledger/routers/api.py src/workledger/mcp_server.py frontend/src/types/index.ts frontend/src/views/InsightsView.vue frontend/src/views/SearchView.vue tests/test_insights.py tests/test_search.py
git commit -m "Scope insights to mine and add source drill-down"
git push origin main
```

---

### Task 5: Retrospective mine + 来源分节 + 前端 week

**Files:**
- Modify: `src/workledger/services/retrospectives.py`
- Modify: `src/workledger/services/export.py`
- Modify: `src/workledger/routers/api.py`、`src/workledger/mcp_server.py`
- Modify: `frontend/src/api/client.ts`、`frontend/src/types/index.ts`、`frontend/src/views/RetrospectiveView.vue`
- Test: `tests/test_export.py`、`tests/test_retrospectives.py`

**Interfaces:**
- Produces: `retrospective_page(..., scope="mine")` 返回 `events_by_source`；前端 periods 含 week，默认 week+mine。

- [ ] **Step 1: 写失败测试**

```python
def test_retrospective_mine_groups_events_by_source(conn):
    from workledger.services import export, sync_state
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    # seed mine jira, other jira, human, my merged PR in current week
    result = export.retrospective_page(conn, "week", page=1, page_size=100, scope="mine")
    assert result["scope"] == "mine"
    assert {e["summary"] for e in result["events"]} == {"Mine Jira", "Human", "Merged PR"}
    assert [e["summary"] for e in result["events_by_source"]["jira"]] == ["Mine Jira"]
    assert [e["summary"] for e in result["events_by_source"]["bitbucket"]] == ["Merged PR"]
    assert [e["summary"] for e in result["events_by_source"]["human"]] == ["Human"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_export.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL

- [ ] **Step 3: 实现**

**retrospectives.py**：`list_accomplishments` / `list_cases` 加 `scope: str|None=None`；有 scope 时 LEFT JOIN work_events e，并加 `(e.id IS NULL OR <sources.mine_predicate alias e>)`，保证人工未关联记录保留。
**export.py**：`retrospective_page(..., scope="mine")`；accomplishments/cases/events 都传 scope；events 额外传 `date_basis="activity"`（Task 6 会实现；若 Task 6 尚未完成，先传 occurred_at，Task 6 再改）。返回：
```python
    events_by_source = {
        src: [e for e in items["events"] if event_source(e.get("source_agent")) == src]
        for src in ("human", "jira", "bitbucket")
    }
    events_by_source = {k: v for k, v in events_by_source.items() if v}
```
响应加 `"scope": scope, "events_by_source": events_by_source`。
**router/MCP**：`/api/retrospective` 与 MCP retrospective 加 `scope: Literal["all","mine"]="mine"` 透传。
**frontend api**：`retrospective(period,page,page_size,scope)`；`exportMarkdown(period,scope)`；`exportNarrative(period,scope)`。
**types**：Retrospective 加 `scope`、`events_by_source`。
**RetrospectiveView**：periods = ['week','month','quarter','year','all']，默认 week；scope ref 默认 mine；表单加 Mine/All；events 段按 human/jira/bitbucket 三节渲染（用 EventCard）；download/synthesize 传 scope。

- [ ] **Step 4: 前端构建 + 后端测试**

Run: `cd frontend && npm run build`
Run: `.venv/Scripts/python.exe -m pytest tests/test_export.py tests/test_retrospectives.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add src/workledger/services/retrospectives.py src/workledger/services/export.py src/workledger/routers/api.py src/workledger/mcp_server.py frontend/src/api/client.ts frontend/src/types/index.ts frontend/src/views/RetrospectiveView.vue tests/test_export.py tests/test_retrospectives.py
git commit -m "Add mine scope and source sections to retrospective"
git push origin main
```

---

### Task 6: 活动时间、周窗口统一、PR 单周出现、导出标签

**Files:**
- Modify: `src/workledger/services/sources.py`
- Modify: `src/workledger/services/events.py`
- Modify: `src/workledger/services/work_review.py`
- Modify: `src/workledger/services/export.py`
- Test: `tests/test_weekly_merges.py`、`tests/test_export.py`、`tests/test_search.py`

**Interfaces:**
- Produces:
  - `sources.activity_sql(alias="") -> str`
  - `events.search_events(..., date_basis="occurred_at")`
  - week 范围周一→周日；weekly/retrospective/export 用 activity 时间

- [ ] **Step 1: 写失败测试**

```python
def test_week_period_is_monday_to_sunday():
    from datetime import date
    from workledger.services.export import period_range
    assert period_range("week", today=date(2026,11,25)) == ("2026-11-23", "2026-11-29")


def test_merged_pr_appears_only_in_merge_week(conn):
    from datetime import date
    from workledger.services import work_review
    # PR created 2026-11-16, merged 2026-11-24
    # week containing 11-16 -> no PR; week containing 11-23 -> PR once
    assert all(e.get("pr_number") != 1 for g in work_review.weekly_review(conn, date(2026,11,18))["groups"] for e in g["events"])
    groups = work_review.weekly_review(conn, date(2026,11,25))["groups"]
    assert sum(e.get("pr_number") == 1 for g in groups for e in g["events"]) == 1


def test_export_uses_source_label_and_activity_date(conn):
    from workledger.services import export
    md = export.export_markdown(conn, "week", scope="all")
    assert "**jira**" in md and "**manual**" not in md
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_weekly_merges.py tests/test_export.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL

- [ ] **Step 3: 实现**

**sources.py**：
```python
def activity_sql(alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    return f"""CASE
      WHEN {p}source_agent='jira-import' AND json_valid({p}extra_json)
           AND json_extract({p}extra_json, '$.jira_updated') IS NOT NULL
        THEN json_extract({p}extra_json, '$.jira_updated')
      WHEN {p}source_agent='bitbucket-sync' AND {p}event_type='pr_created' AND json_valid({p}extra_json)
           AND json_extract({p}extra_json, '$.bitbucket_updated') IS NOT NULL
        THEN json_extract({p}extra_json, '$.bitbucket_updated')
      ELSE {p}occurred_at END"""
```

**events.py**：search_events 加 `date_basis: Literal["occurred_at","activity"]="occurred_at"`；非法值 ValueError；日期条件与 ORDER BY 使用 `activity_sql("work_events")`（当前查询无 alias，表名 work_events）。_row_to_dict 增加 `source` 与 `activity_at`（Python 解析 extra_json，失败回退 occurred_at）。

**work_review.py**：主查询 WHERE 改为：
```sql
WHERE substr(({activity_sql}), 1, 10) >= :start
  AND substr(({activity_sql}), 1, 10) < :stop
  [AND project filter] [AND mine predicate]
ORDER BY ({activity_sql}) DESC, e.id DESC
```
删除原 occurred_at OR merged 分支；SELECT 加 `({activity_sql}) AS activity_at`。

**export.py**：`period_range("week")` 返回 `(start, start+timedelta(days=6))`；retrospective/export 的 events window 传 `date_basis="activity"`；`_event_lines` 用 `item.get("activity_at") or item["occurred_at"]`，标签用 `event_source(source_agent)`（jira/bitbucket）或人工 event_type。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_weekly_merges.py tests/test_export.py tests/test_search.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: 全绿

- [ ] **Step 5: 全套回归 + 提交**

```bash
git add src/workledger/services/sources.py src/workledger/services/events.py src/workledger/services/work_review.py src/workledger/services/export.py tests/test_weekly_merges.py tests/test_export.py tests/test_search.py
git commit -m "Use activity dates and align weekly windows"
git push origin main
```

---

### Task 7: 同步芯片、next_step、discover scope（打磨）

**Files:**
- Modify: `frontend/src/components/SyncStatus.vue`
- Modify: `src/workledger/services/sync_jira.py`
- Modify: `src/workledger/services/work_items.py`、`src/workledger/routers/work_items.py`
- Modify: `frontend/src/api/workItems.ts`、`frontend/src/views/WorkItemsView.vue`
- Test: `tests/test_sync_jira.py`、`tests/test_work_items.py`

**Interfaces:**
- Produces: chip 显示 Syncing/truncated；自动 item 有 next_step；discover 支持 scope 且保持分页。

- [ ] **Step 1: 写失败测试**

```python
def test_discover_is_paginated_and_defaults_to_mine(conn):
    from workledger.services import work_items, sync_state
    sync_state.record_success(conn, "jira", {"my_account_id": "acc-jason"})
    # seed 3 mine + 2 other
    items, total = work_items.discover_events(conn, page=1, page_size=2)
    assert total == 3 and len(items) == 2
    items_all, total_all = work_items.discover_events(conn, page=1, page_size=100, scope="all")
    assert total_all == 5 and len(items_all) == 5


def test_auto_work_item_gets_next_step(conn):
    from workledger.services import sync_jira
    # use existing fake runner pattern with one Jason In Progress issue
    result = sync_jira.sync_jira(conn, runner=runner)
    row = conn.execute("SELECT next_step FROM work_items WHERE jira_key='RW-1'").fetchone()
    assert row["next_step"] == "Continue RW-1 and record verified progress"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_sync_jira.py tests/test_work_items.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
Expected: FAIL

- [ ] **Step 3: 实现**

**SyncStatus.vue**：
```typescript
const inProgress = computed(() => syncing.value || rows.value.some(r =>
  r.last_attempt_at && (!r.last_success_at || r.last_attempt_at > r.last_success_at) && !r.last_error
))
const tone = computed(() => inProgress.value ? 'busy' : /* existing error/stale/ok */)
const label = computed(() => inProgress.value ? 'Syncing…' : /* existing */)
```
template Jira 行加 `<span v-if="r.detail?.truncated" class="sync-badge stale">truncated</span>`；CSS `.tone-busy .sync-dot{background:#2563eb}`。

**sync_jira._auto_work_items**：创建 WorkItemCreate 时按 stage 传 next_step：
```python
        next_step = {
            "active": f"Continue {key} and record verified progress",
            "verification": f"Verify acceptance for {key} and attach evidence",
            "done": f"Record final outcome for {key}",
        }.get(stage)
        work_items.create_work_item(conn, WorkItemCreate(..., next_step=next_step))
```

**discover**：`work_items.discover_events(..., scope="mine")` 透传到 `events.search_events(scope=scope)`；router 加 `scope: Literal["all","mine"]="mine"`；前端 workItemsApi filters 加 scope；WorkItemsView 加 Mine/All select，默认 mine。

- [ ] **Step 4: 前端构建 + 后端测试 + 截图**

Run: `cd frontend && npm run build`
Run: `.venv/Scripts/python.exe -m pytest tests/test_sync_jira.py tests/test_work_items.py -q --basetemp="D:\tmp\Debug\pytest-workledger"`
重启服务，无头截图 chip 面板，确认 truncated badge（若 live truncated=true）。

- [ ] **Step 5: 提交**

```bash
git add frontend/src/components/SyncStatus.vue src/workledger/services/sync_jira.py src/workledger/services/work_items.py src/workledger/routers/work_items.py frontend/src/api/workItems.ts frontend/src/views/WorkItemsView.vue tests/test_sync_jira.py tests/test_work_items.py
git commit -m "Show sync progress and add actionable work-item defaults"
git push origin main
```

---

### Task 8: Live 验收 + 文档 + 收尾

**Files:**
- Modify: `README.md`、`SKILL.md`
- 运维：备份、重启、真实同步、断言

- [ ] **Step 1: 备份 + 重启**

```bash
.venv/Scripts/python.exe -m workledger.cli backup "data/backups/pre-round3-$(date +%Y%m%d-%H%M%S).db"
```
netstat 找 PID → taskkill → Start-Process 脱离启动；health schema_version>=11。

- [ ] **Step 2: 真实同步 + 重点断言**

- `GET /api/summary/project?key=RW&window=7d`（不传 scope）：scope=mine；done 包含 RW-81209/RW-82113；响应体积显著小于 794KB。
- `GET /api/insights`（不传 scope）：scope=mine；totals.events 接近个人事件量级，不是 5000+；by_source filters 含 source+scope。
- `GET /api/retrospective?period=week&page=1&page_size=100`（不传 scope）：scope=mine；events_by_source 存在；第一页包含本周 merge accomplishment / PR。
- `GET /api/search/fts?q=RW-82353` 与 `q=82353` 均命中。
- `/api/work-items/discover` 默认 mine 且 items≤page_size，total 独立。
- 导出 week 与 weekly 的 end 都为周日；MERGED PR 只在合并周出现一次。
- 无头截图：Insights 默认 mine、Retrospective 第一页来源分节、Sync chip。

- [ ] **Step 3: 文档**

README/SKILL 更新：默认 mine、显式 all、source 下钻、Retrospective week/来源分节、活动时间语义、FTS 票号、discover 分页、chip Syncing/truncated、next_step。

- [ ] **Step 4: 全套测试 + 提交 + push**

Run: `.venv/Scripts/python.exe -m pytest tests/ -q --basetemp="D:\tmp\Debug\pytest-workledger"`
```bash
git add README.md SKILL.md
git commit -m "Document daily mine views and activity-based retrospectives"
git push origin main
```

---

## Self-Review 记录

- Spec 覆盖：§3→T2；§4→T1；§5→T6；§6→T3+T4；§7→T5；§8→T7；§9→T8。
- 类型一致性：mine_predicate 的 6 个参数顺序在 qmark/named 版本一致；activity_sql 在 events/weekly/export 复用；Retrospective.events_by_source 与前端类型一致。
- 依赖顺序：T5 的 events date_basis="activity" 在 T6 实现；计划允许 T5 先传 occurred_at、T6 再切换，最终状态一致。
- 风险：migration 011 会重建 FTS，但只影响索引；participant SQL 子查询需用 alias 避免 jira_key 歧义；weekly 命名参数通过 mine_predicate_named 保持现有参数风格。
