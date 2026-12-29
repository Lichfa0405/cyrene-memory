# R3-A00 持续反思维护（Memory 侧）

状态：**实现与离线验证完成，默认关闭；未部署，未写生产库，未正式写回。**
分支 `agent/codex/r3-a00-reflection`，集成基线 `58e6778`。

基线：
- Memory: `Lichfa0405/cyrene-memory @ 183e52bd1ebc5e60adeda0511d9b4e128ad333c3`
- Mind: `Lichfa0405/cyrene-mind @ 242760b3c55b0f5cc76c83d72044308eaddfb97b`

## 1. 范围与不变量

本阶段只做 R3-A00 的自动发现、授权、原料、候选与只读诊断，不实现 B/C/D，不修改
`thinker/` 冻结快照，不修改 R2.4 试点拒绝逻辑与默认路径。

- 新能力默认关闭；配置 `enabled: true` **不等于**运行中。
- 只有显式构造 `ReflectionAuto` 才会创建独立的 `reflection_auto_*` 增量子表；
  只读诊断和 `status_for` 绝不建表。
- 原始材料只来自显式 `reflection_raw_event_links`，重新校验 raw/event 原始字节、
  owner、`kind=chat`、`source=live`、角色、`is_reflected=0`、`expires_at > now`、
  非旧批次、非系统唤醒与授权会话/时间窗。没有按文本/时间/number 猜测的兜底。
- 自动流程只产生/审核候选元数据，`formal_consumed` 恒为 0（表级 CHECK），不写正式记忆、
  不删除/消费原料；人工审核 `accept` 也只标记 `accepted_for_followup`，正式写回留给后续阶段。

## 2. `ReflectionAuthority` 复用审计

自动流程**没有**第二套原料占用或回执机制。`reflection_auto.py` 对授权账本只读诊断或调用既有
`ReflectionAuthority` 方法；不直接 `INSERT/UPDATE/DELETE` `reflection_*` 授权表。

| 既有能力 | 自动流程中的复用点 | 说明 |
| --- | --- | --- |
| `ReflectionAuthority.get_mode(owner)` | 状态判定、派发前复核、回执前复核 | 读取持久 mode/epoch；模式不是 `thinker_review` 或 epoch 变化即拒绝/挂起 |
| `ReflectionAuthority.claim(...)` | 阶段 2 原子领取 | 传入自动批次 `request_id`、排序后的 `raw_ids`、`event_ids`；重叠/竞争由授权账本裁决 |
| `ReflectionAuthority.check(claim)` | 阶段 4 派发前复核 | 复核租约、输入快照、模式/epoch 与占用；失败即 `hold`，不调用模型 |
| `ReflectionAuthority.mark_dispatched(claim)` | 阶段 5 持久派发标记 | 严格先于模型调用；标记后崩溃/异常只能进入 `UNKNOWN`/`hold` |
| `ReflectionAuthority.hold(claim, reason)` | 竞态、派发前失败、在途控制变化、崩溃恢复 | 统一由授权账本写入 `hold` 与占用状态 |
| `ReflectionAuthority.finish_review(claim, ...)` | 阶段 7 回执 | 候选/无变化/未知分别以 `proposed/no_change/unknown` 结算；UNKNOWN 不自动重派 |
| `resolve_events(...)` | 手动/宿主侧既有入口 | 自动发现不绕过它对应的显式链接校验；`claim` 再次原子校验快照与 manifest |

恢复逻辑 (`_recover_stale`) 只在租约过期后读取 `reflection_work` 摘要，并通过
`authority.hold(...)` 对账；不会自行改写授权表或重新派发。候选、批次、控制状态均存放在
`reflection_auto_meta/control/batches/candidates/review_history`，与授权账本以
`database_id`、`request_id`、`batch_id` 和回执状态关联。

`reflection_authority.py` 的 schema version 1 未修改；`thinker/` 未修改。

## 3. 只读诊断

`diagnose(db_path, owner)` 使用 SQLite `mode=ro` URI 打开，并执行
`PRAGMA query_only=ON`；不构造 `ReflectionAuthority`/`CyreneStorage`，不创建数据库或表。
测试用 schema/全表快照对比确认诊断前后数据库完全不变（含缺表、坏 schema、坏回执场景）。

拒绝码（`refusal_codes`）：

`invalid_database`、`missing_database`、`database_unreadable`、`missing_raw_event_links`、
`authority_missing`、`authority_schema_mismatch`、`owner_uninitialized`、
`legacy_history_unknown`、`old_batch_manifest_invalid`、`old_batch_owner_mismatch`、
`old_batch_receipts_unverified`、`authority_receipt_missing`、`authority_receipt_orphaned`、
`auto_schema_mismatch`、`auto_authority_mismatch`、`formal_consumption_invariant`。

警告：旧 `reflection_batches` 表在完整新账本中不存在时给出 `old_batches_table_absent`，
不据此拒绝，也不假设旧批次为空；若存在旧表则逐行核对 manifest、owner 与已消费回执。

宿主状态优先级：账本拒绝 → `incompatible_ledger` 或 `missing_authority`；授权 mode 非
`thinker_review` → `missing_authority`；无专用模型 → `missing_model`；控制 `stopped` →
`enabled_not_started`（最近失败时为 `failed`）；`paused` → `waiting` + `resume`；存在
在途批次 → `running`；无有效材料 → `no_valid_material`；其余 → `waiting`。

## 4. 候选、类别与风险下限

固定九类：

| 类别 | 最少证据引用 | 风险下限 |
| --- | --- | --- |
| `preference` | 1 | low |
| `fact` | 1 | low |
| `duplicate_or_contradiction` | 2 | medium |
| `stale_info` | 2 | medium |
| `unfinished_item` | 1 | low |
| `relationship_change` | 2 | high |
| `stage_experience` | 1 | low |
| `self_behavior` | 1 | medium |
| `answer_quality` | 1 | medium |

模型给出的 `risk` 只能被提升，不能被降低：类别下限先生效；`relationship_change` 或
` suggestion/rationale/support` 原文命中人格、身份、关系、承诺、画像、删除历史/记录/记忆、
遗忘等高风险词时下限强制为 `high`（`_HIGH_RISK`，宁可从严）；存在反证 `counter` 时至少
`medium` 并打 `explicit_counter` 标记，候选置 `hold`。证据不足、引文不在原文、编号不存在、
额外字段、多证据类别引用数不够、模型返回 `unknown` 或无有效候选时不会存储候选，原料以
`hold` 结算且不会自动重派。

候选校验只信宿主分配的 `event:<id>`，引文必须是清洗后原文子串；模型输出不决定 owner、
模式、风险上限或审核状态。

## 5. 生命周期与故障语义

- 控制状态持久化为 `stopped / paused / running`；构造后初始为 `stopped`，`start()` 才进入
  `running`，`pause()` 进入 `paused`，`resume()` 恢复，`emergency_stop()` 直接 `stopped`。
- 重启保留持久状态：`paused` 重启后仍暂停，必须显式 `resume()`；`stopped` 必须显式 `start()`。
- 暂停/撤权/模式或 epoch 变化发生在模型调用期间：丢弃在途结果，对授权 claim 执行 `hold`
  （`control_changed_at_receipt`），不写候选、不自动重派。
- 模型调用期间崩溃或抛出非取消异常：批次进入 `UNKNOWN`，恢复时通过授权 `hold`
  （`dispatch_unknown`），`dispatch_unknown`/held 原料不再被自动发现；迟到结果因
  `held_or_terminal` 无法结算。
- 双 worker 竞争同一材料时，`claim` + 本地 CAS（`pending → reserved`）保证最多一次模型调用；
  竞争失败记 `overlap`/`race_lost` 并归零模型调用。
- 手动批次与自动批次共享同一授权账本；已占用、部分重叠原料会被过滤，不会重复派发。
- 无新增有效材料、达到并发/最小间隔/空闲窗口/批量阈值时零模型调用；批次自身的输出不会
  制造新原料，不存在自唤醒循环。
- 新批次按 `min_new_items / min_interval_seconds / idle_seconds / max_batch_items /
  max_concurrent / lease_seconds / poll_seconds` 约束；超长批次可跨轮拆分，仍不会重复调用。

## 6. 人工审核（仅元数据）

`review_candidate(candidate_id, action, reviewer, note)` 支持：

- `accept` → `accepted_for_followup`
- `reject` → `rejected`
- `defer` → `deferred`
- `hold` → `hold`

`rejected`/`superseded` 为关闭态；重复提交同一目标状态是幂等（`changed: false`），改为其他状态
报 `candidate_closed`。审核只更新 `reflection_auto_candidates.review_status` 并追加
`reflection_auto_review_history`，不触碰正式表、原料、授权回执，`formal_consumed` 始终为
`false/0`。拒绝审核不会释放原料重新生成候选。

## 7. Matrix 状态契约

`ReflectionAuto.matrix_status()` 返回 `reflection_auto.status.v1`；只含脱敏计数/状态，
不含候选正文、引文原文、原始对话、模型凭据或数据库路径。宿主只读路由为
`GET /astrbot_plugin_cyrene_memory/page/reflection_auto_status`（需宿主本地 token 鉴权）。

示例（脱敏结构）：

```json
{
  "contract": "reflection_auto.status.v1",
  "capability": "reflection_auto",
  "status": "no_valid_material",
  "control_state": "running",
  "enabled": true,
  "formal_consumed": false,
  "candidate_action": "metadata_only",
  "last_success_at": 1000.0,
  "last_failure": null,
  "next_condition": {"type": "new_items", "needed": 1, "have": 0},
  "backlog": {
    "eligible": 0,
    "in_flight": 0,
    "pending_batches": 0,
    "candidates_pending_review": 1
  },
  "exclusions": {"already_reviewed": 4},
  "failures": [],
  "candidates": {"pending": 1},
  "ledger": {"ok": true, "refusal_codes": []},
  "review_history_count": 1
}
```

`failures` 中的每一项只保留 `state/reason/result_status` 摘要；`exclusions` 只保留排除原因
计数；`ledger` 只有 `ok` 与 `refusal_codes`。

## 8. 宿主接线与配置

`standalone_app.LocalChat` 仅在以下条件同时成立时构造自动反思：

1. 无 R2.4 试点（`r24 is None`）；
2. `settings["reflection_auto"]["enabled"] is True`；
3. 宿主持久反思模式为 `thinker_review` 且授权账本可用。

专用模型必须写在 `reflection_auto.model`，包含 `base_url/model/api_key_env`；**不会回退**
到 `models.default` 或普通聊天模型，也不会读取聊天别名。环境变量值只由运行环境提供，
不写进项目文件。配置示例（占位符不是密钥）：

```json
{
  "owner_user_id": "<synthetic-or-local-owner>",
  "subject_id": "<synthetic-or-local-owner>",
  "memory": {
    "reflection": {"mode": "thinker_review"},
    "embedding": {"enabled": false},
    "memory_injection": {"enabled": false}
  },
  "reflection_auto": {
    "enabled": true,
    "scope": {
      "sources": ["event"],
      "projects": {
        "daily": {"sessions": ["<synthetic-session-id>"]}
      }
    },
    "model": {
      "base_url": "https://<dedicated-model-endpoint>/v1",
      "model": "<dedicated-model-name>",
      "api_key_env": "CYRENE_REFLECTION_AUTO_API_KEY"
    },
    "min_new_items": 1,
    "min_interval_seconds": 60,
    "idle_seconds": 30,
    "max_batch_items": 8,
    "max_concurrent": 1,
    "lease_seconds": 60,
    "poll_seconds": 5
  }
}
```

持续模式下，`LocalChat.start()` 调用 `ReflectionAuto.start(initial_only=True)` 并启动后台轮询，仅允许首次初始化自动启动，保留此前的暂停和紧急停止状态；`LocalChat.close()` 取消并
等待后台任务。配置存在但专用模型缺失时保留 `reflection_auto` 状态为 `missing_model`，模型
调用为零。R2.4 开启时即使配置了 `reflection_auto` 也不会构造该能力。

## 9. 预检、启停与回滚（首次人工复核前）

**预检（只读）**

1. 确认未部署/未自动启动：配置中没有 `reflection_auto` 或 `enabled: false`；宿主状态路由
   返回 `off`。
2. 在只读副本/脱敏环境运行 `diagnose`：`ok: true`、无拒绝码；核对 `owner_control` 为
   `thinker_review`、`configured: true`、epoch 符合预期，`auto` 表完整且 schema=1。
3. 确认专用模型与 `api_key_env` 已由运行环境注入（不要把密钥写入代码库或聊天）。
4. 备份当前数据库文件（由运维执行；本交付不操作生产库）。

**启动**

- 持续模式首次启用时在受信任宿主显式配置 `reflection_auto` 并调用 `LocalChat.start()`；控制状态才会
  从 `stopped` 变为 `running`。启动后立即查询状态路由，确认 `ledger.ok`、`control_state=running`、
  无 `unknown/held` 批次、无候选被自动写回。

**暂停/撤权/紧急停止**

- 运维暂停：调用 `ReflectionAuto.pause(reason)`；状态为 `waiting` 且 `next_condition={type:resume}`。
- 恢复：显式 `resume()`（若已 `emergency_stop` 则需显式 `start()`）。
- 紧急停止：调用 `emergency_stop(reason)`；在途调用结束后结果被丢弃并 `hold`，迟到结果不能
  结算；或撤销持久授权模式/从配置移除 `reflection_auto` 并重启宿主（默认不启动）。
- 授权撤权后本能力返回 `missing_authority`，零模型调用；不要在授权账本上手工补表或重置。

**回滚（不破坏授权账本）**

1. 设 `reflection_auto.enabled=false` 或移除该配置段，重启宿主；默认路径回到关闭。
2. 保留 `reflection_auto_*` 表作为惰性证据，不要删除授权表、不要重置 epoch、不要清空回执。
3. 如必须回退代码，恢复旧版本宿主/代码与运维备份；恢复前记录最终 `matrix_status` 与
   `diagnose` 结果。任何生产库操作均需运维按变更流程单独审批执行。

**首次人工复核**

1. 从 `list_candidates(review_status="pending" 或 "hold")` 读取候选元数据与证据引用。
2. 人工核对引文与风险等级；高风险、有反证、多证据不足的候选默认 `hold`，不得直接采用。
3. 使用 `review_candidate(..., action=..., reviewer=..., note=...)` 仅记录审核元数据；
   `accept` 只是 `accepted_for_followup`，不代表已写正式记忆。
4. 正式写回属于后续阶段（B/C/D），本阶段不提供入口、不产生 `formal_consumed=1`，审核后
   不会自动再次生成同一批候选。

## 10. 演示

离线演示（合成数据库/合成模型，不需要真实模型或凭据）：

```bash
cd cyrene-memory
python3 -B -m reflection_auto_demo
# 或：uv run python -B -m reflection_auto_demo
```

演示固定验证：首次 1 次模型调用并存候选；拒绝审核只改元数据；重启/复扫/手动触发 0 次模型
调用；正式表前后一致；诊断前后均为 `ok`。输出 JSON 结论中的 `ok` 应为 `true`。

## 首批试点（Fix01）

**试点须显式配置 `pilot`，不得直接套用持续模式示例。** 未配置 `pilot` 时，原有持续模式仍可在首次启用后轮询。只在尚未启动过自动反思的主体上使用首批入口。不要与旧版自动反思进程并行运行。

在上文的 `reflection_auto` 配置内加入下列字段，并按本地已核准清单替换合成值。保留专用模型和显式 scope，限定一个项目，项目只列已授权会话。操作者在宿主本地核对每个测试会话的完整 ID 并填入排除清单，不做前缀或关键词匹配。

```json
{
  "max_concurrent": 1,
  "max_batch_items": 20,
  "pilot": {
    "owner": "synthetic-owner",
    "epoch": 1,
    "pairs": [[3, 4], [7, 8]],
    "excluded_sessions": ["synthetic-smoke"]
  }
}
```

每对依次填写用户和助手的 raw ID，按事件时间和编号升序排列。最多 10 对，目标为 10 对时须明确列出全部 10 对。当前没有独立 turn ID，操作员须提前核对配对。程序再校验显式关联、同一会话、相同写入时刻、角色和连续的 raw 与 event 编号，符合 `append_chat_turn` 的写入约束。不会自动寻找配对。每条最多 2000 字符，总计最多 12000 字符。任一条超限、过期、已占用、身份不符或缺少关联，整批拒绝，不截断或换料。

### 受信任宿主的本地操作

1. 先执行只读账本诊断。创建宿主可能初始化自动反思增量表，需在获准环境进行。验证 `auto = host.reflection_auto` 存在且 `auto.start_background()` 在试点模式不会创建任务。不要在配置不明时手动调用启动方法。
2. 在本地调用 `preview = auto.preview_pilot()`。预览不占用材料，不调用模型。核对配置和预览的 items、pairs，首批计划须为 20、10。预览只返回数量和校验值，校验值仅用于绑定审核时的材料和配置，不能替代人工授权。保留原值，不要在执行时重新生成。
3. 获准后在宿主事件循环内仅调用一次 `result = await auto.run_pilot(approved_digest)`，其中 approved_digest 是审核时保存的 `preview["approval"]`。没有远程写接口。清单与授权范围取交集，SQL 按清单限制正文读取。复核时通过权威账本的内部只读方法 `_snapshot` 在同一事务获取 manifest，领取时传入 expected_manifest 防止预览后替换。
4. 调度器始终保持 stopped。预留标识和 pending 批次在同一写事务落盘。进入预留后即使失败、取消或进程退出，也不能重跑首批。预留前的配置或清单拒绝不会消耗机会。进程异常退出可能留下待核对的 pending、reserved 或 dispatched 记录，须人工对账，不删除批次、不重置授权代次、不重派。试点中 pause 等同紧急停止，resume 不会放行。
5. 检查本地批次、候选和正式表差异。Matrix 的 next_condition 为 pilot_approval 或 human_review，后者也可能包含异常未决批次，不能视为成功。不要公开配置、编号、摘要、原文或模型输出。结束时关闭能力，持续模式另行审批。

## 模型响应兼容（Fix02）

反思候选解析器允许模型消息外层附带 `reasoning_content`（字符串或 null），忽略其值。只解析 `content`，不从附带字段恢复缺失正文，不将附带字段写入候选、回执或审核历史。非助手角色、非空工具调用、函数调用和未知消息字段仍拒收。正文仍需完全符合候选协议，引用编号和引文须与本批材料对应。JSON 语法正确本身不能证明候选有效。

复验应使用新建的隔离合成库，保留旧结果和 hold 回执。不要复用已预留的试点或手动重置账本。分别记录模型返回、协议解析、候选保存、审核和正式消费。有效的 no_change 或 unknown 不产生待审候选。人工接受状态为 accepted_for_followup，拒绝为 rejected，二者都不写回正式记忆。

## 远端反思模型凭据与首批审批

独立宿主创建专用模型时检查环境变量。非回环地址需要非空、仅含可见 ASCII 且无空格的凭据。回环模型可以省略凭据。提供了格式错误的凭据时同样拒绝。缺失或格式无效时返回 missing_model，预览和领取均被阻止。此检查不能识别已过期的密钥或上游故障。发布前用同一专用模型和纯合成输入独立探活，再对照真实清单预览。

审批摘要绑定 pilot、scope、模型配置和来源 manifest。模型配置包括地址、模型名和环境变量名，密钥值不进入摘要。由空配置改为专用模型后必须重新预览、重新确认。仅轮换密钥值时需要重建客户端并重新探活。禁止用替身客户端生成生产审批，禁止把授权摘要或密钥贴入公开材料。
