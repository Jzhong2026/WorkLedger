# WorkLedger 第三轮日常体验修复 — 设计文档

日期：2026-11-27 · 状态：用户已批准继续修复 · 分支：main

## 1. 背景与目标

第二轮已上线（194 测试绿，HEAD d33d663），但日常入口仍有三个 P2：

1. 默认仍是项目全量：RW summary 实测 ~794KB / 1383 open tickets，不适合日常简报。
2. Insights 被 5044 条 Jira 快照淹没（总事件 5074），且 by_source 不能下钻。
3. Retrospective 没有 mine/来源分节，本周第一页 410 条事件，合并完成容易被冲掉。

本轮新增修复：

4. `scope=mine` 只按当前经办人过滤，导致已完成且经办人清空的票（RW-81209、RW-82113）从 done 消失。
5. FTS5 未索引 jira_key，`q=RW-82353` / `q=82353` 均 0 条。
6. discover 现象需澄清：后端已分页（默认 20、上限 100），前端 page_size=10；`total=5083` 不是返回条数。保留分页，增加 scope 过滤与回归测试。
7. 导出 week 为周一到今天，周回顾为周一到周日，窗口不一致。

## 2. 非目标与不回退约束

- 不做 Knowledge Vault / Confluence、webhook。
- 不回退：分页/分块刷新、历史 Done 不建 work item、PR 只用 pr_created 锚点、accountId 归属、AIP-96 排除、event_type/stage CHECK 闭集、失败只记录不崩。
- 不把 discover 改成一次全量返回；总数与当前页必须分离。
- 不改变底层 Jira `event_type='manual'`；只在展示/导出层使用来源标签。

## 3. 参与证据（mine 票的新定义）

一张 Jira 票满足任一条件即视为 mine：

1. 当前 `assignee_account_id == my_account_id`；
2. `extra_json.participant_account_ids` 包含 my_account_id（Jira 导入时保留历史经办人）；
3. 存在 `work_items.jira_key == 该票`（用户已跟踪）；
4. 存在该作者/reviewer 是我的 Bitbucket PR，且其 `jira_keys` / `jira_key` 包含该票。

实现：

- `jira_import._import_issue` 将当前与历史经办人合并为 `participant_account_ids`（去重排序）；显式 null 不再抹掉历史。
- `sources.mine_predicate` 的 jira 分支扩展为上述四项 OR；SQL 参数顺序为 `[my_account_id, my_account_id, my_uuid, my_uuid]`（participant JSON + work item + PR author/reviewer）。
- `sources.is_mine_row` 不持有 DB，无法判断 work item/PR；weekly 的 mine 过滤改为 SQL 谓词（weekly 无分页，但可安全使用 SQL），或增加可选 conn 参数。计划采用 SQL 谓词，删除 Python 后过滤。
- summary 的 ticket mine 过滤复用同一 SQL 子查询获取 mine Jira keys，避免 Python/SQL 分叉。

## 4. FTS 票号索引 — migration 011

- 重建 `work_events_fts`，列变为 `summary, detail, root_cause, jira_key`，仍为 external content + trigram。
- 迁移内先 drop 三个 trigger，再 drop/recreate FTS 表、trigger，并从 work_events 全量重建。
- `q=RW-82353` 与 `q=82353` 都必须命中；更新/删除 Jira key 后索引同步。

## 5. 活动时间与周窗口

- 新 `sources.activity_sql(alias="")`：
  - jira-import：优先 `json_extract(extra_json,'$.jira_updated')`，缺失回退 occurred_at；
  - bitbucket-sync pr_created：优先 `$.bitbucket_updated`，缺失回退 occurred_at；
  - 其他：occurred_at。
- `events.search_events` 新增 `date_basis: Literal["occurred_at","activity"]="occurred_at"`；activity 模式下日期过滤与排序使用活动时间。
- weekly、retrospective、export 的事件窗口统一使用 activity。
- MERGED PR 只出现在合并/更新周，不再同时出现在创建周。
- `period_range("week")` 改为周一→周日（start + 6 天），与 weekly 一致。

## 6. 默认 mine 与 Insights

- 日常入口默认 `scope="mine"`：summary、retrospective、export、weekly、insights（HTTP + MCP + 前端）。显式 `scope=all` 保留全量。
- Insights `get_insights(..., scope="mine")`：events totals/by_month/by_repo/by_project/root_causes 全部按 scope；accomplishments/cases 关联同步事件的也按 scope，人工未关联记录保留；返回 scope。
- `by_source` 下钻 filters 带 `source` + `scope` + 日期/项目；`by_type` 带 `source=human`。
- `events.search_events` / `/api/events` / SearchView 新增 `source=human|jira|bitbucket`。

## 7. Retrospective

- `retrospective_page(..., scope="mine")`：events 走 scope；accomplishments/cases 关联同步事件的按 scope，人工未关联记录保留。
- 响应保留平铺 `events`，新增 `events_by_source: {human, jira, bitbucket}`（当前页分组，空组可省略）。
- 前端 periods 增加 week，默认 week；scope 默认 mine，可切 all；按 Human/Jira/Bitbucket 三节渲染 events。
- 导出与 narrative 默认 mine，并传 scope。

## 8. 打磨项

- SyncStatus：手动同步或 `last_attempt_at > last_success_at && !last_error` 显示 Syncing；Jira detail.truncated 显示 badge。
- 新建自动 work item 写 next_step：active=`Continue <key> and record verified progress`；verification=`Verify acceptance for <key> and attach evidence`；done=`Record final outcome for <key>`。已有 item 不覆盖。
- discover 增加 scope 过滤（默认 mine，显式 all 保留）；保持分页，测试 `items.length <= page_size` 且 total 独立。
- 导出行使用活动日期与来源标签（jira/bitbucket/人工 event_type），不再把 Jira 印成 manual。

## 9. 测试与验收

- 单测：migration 011 FTS 票号；participant 历史 + work item/PR 证据；默认 mine；Insights scope/source 下钻；Retrospective mine/来源分节；activity 窗口与 PR 单周出现；week 周一→周日；chip/truncated；next_step；discover 分页。
- Live：默认 RW summary 体积显著下降且 done 含 RW-81209/RW-82113；Insights 默认 mine 数字不再被 5000 快照淹没；Retrospective 第一页包含合并 accomplishment/PR；FTS 两种票号查询命中；discover 仍分页；导出与周回顾周界一致。
