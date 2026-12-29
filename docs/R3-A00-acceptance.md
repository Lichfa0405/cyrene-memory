# R3-A00 验收报告（Memory 侧）

- 能力：德谬歌持续反思与维护 · Memory 侧自动发现/授权/原料/候选
- 状态：**代码、测试、演示、文档与补丁包完成；未部署、未写生产库、未正式写回。**
- Memory 基线：`Lichfa0405/cyrene-memory @ 183e52bd1ebc5e60adeda0511d9b4e128ad333c3`
- Mind 基线：`Lichfa0405/cyrene-mind @ 242760b3c55b0f5cc76c83d72044308eaddfb97b`
- 目标分支：`agent/codex/r3-a00-reflection`
- 集成基线为 `58e6778`。原补丁通过后追加宿主紧急停止重启回归，修复自动重启问题。

## 1. 交付物

新增与修改文件

- `reflection_auto.py`：设置校验、只读诊断、显式链接动态发现、授权复用引擎、候选解析与
  风险下限、元数据人工审核、状态查询与 `reflection_auto.status.v1` 契约。
- `reflection_auto_demo.py`：离线合成演示。
- `standalone_app.py`：`LocalChat` 默认关闭接线、专用模型构造、`start()/close()`、只读状态路由。
- `tests/test_reflection_auto.py`：核心不变量与并发/故障/诊断/风险/审核测试。
- `tests/test_reflection_auto_host.py`：standalone 宿主实际启动/关闭、默认 off、专用模型不回退、
  R2.4 不共存与状态路由测试。
- `docs/R3-A00-reflection-auto.md`：设计、复用审计、契约、运维与首次人工复核说明。
- `docs/R3-A00-acceptance.md`：本报告。

未修改：`thinker/` 冻结快照、`reflection_authority.py` schema version 1、R2.4 拒绝/默认路径、
`reflection_config.py` 既有模式解析（继续由宿主使用）。

## 2. `ReflectionAuthority` 复用结论

已复核 `reflection_auto.py` 全部授权相关调用：仅使用既有公开方法
`get_mode / claim / check / mark_dispatched / hold / finish_review`；恢复路径通过 `hold` 对账。
`reflection_auto.py` 不直接写 `reflection_work / reflection_source_items / reflection_control /
reflection_apply_receipts / reflection_authority_meta`，没有第二套领取/占用/回执实现。
`reflection_authority.py` 与基线一致，未新增表、未改 schema、未重置生产授权账本。

## 3. 验证环境与命令

Linux 计算作业中使用系统 `python3` 与 `uv run --with pytest`；Mind 按上述基线克隆到临时目录并
通过 `PYTHONPATH=$MIND_ROOT/src:$PWD` 提供 `cyrene_mind`（工作区不包含 `cyrene-mind`）。
所有数据库均为临时/合成 SQLite，模型为 stub 或未发起网络请求；不含真实凭据、生产库或真实路径。

### 3.1 新能力核心与宿主测试

```bash
cd cyrene-memory
uv run --with pytest python -B -m pytest -q \
  tests/test_reflection_auto.py tests/test_reflection_auto_host.py \
  tests/test_reflection_authority.py tests/test_reflection_input.py \
  tests/test_reflection_claims.py tests/test_reflection_review.py \
  tests/test_reflection_flow.py tests/test_r2202_reflection_host.py \
  tests/test_r2202_independent_authority.py tests/test_r2202_independent_routes.py
```

结果：**231 passed**（含 `test_reflection_auto.py` 28 项、`test_reflection_auto_host.py` 4 项）。

### 3.2 Standalone / R2.4 试点 / R2.5 / HTTP 回归

```bash
PYTHONPATH=$MIND_ROOT/src:$PWD uv run --no-project --with pytest python -B -m pytest -q \
  tests/test_r2500_host.py tests/test_standalone_http.py \
  tests/test_reflection_http.py tests/test_thinker_http.py tests/test_thinker.py
```

结果：**26 passed**（合计本轮相关回归 **257 passed**）。

说明：`tests/test_r24_host.py` 在工作区基线中不存在；R2.4 宿主回归由
`tests/test_r2500_host.py` 覆盖，另外在 `test_reflection_auto_host.py` 中验证了 R2.4 开启时
不构造 `reflection_auto`。

### 3.3 离线演示

```bash
cd cyrene-memory
uv run --no-project python -B -m reflection_auto_demo
```

结果：`ok: true`，`first_round.outcome = candidate_stored`，`model_calls = 1`；
`second_round.outcome = no_valid_material`，`model_calls = 0`；`model_calls_total = 1`；
`formal_memory_unchanged = true`；`diagnostics.before/after = true`；
`matrix_status = no_valid_material`。

## 4. 覆盖对照

| 验收关注点 | 覆盖位置（测试） |
| --- | --- |
| 配置默认 off / enabled 不等于运行 | `test_reflection_auto.py::test_default_off_and_config_never_implies_running` |
| 只读诊断拒绝码且数据库前后不变 | `test_readonly_diagnostics_refusals_leave_database_unchanged` |
| 显式链接动态发现、过滤与旧批次 | `test_discovery_uses_only_explicit_valid_links`、`test_old_batch_malformed_refuses_round_without_model_call` |
| 核心轮次、重启零调用、正式表不变 | `test_round_persists_candidate_zero_calls_after_restart_and_no_formal_write` |
| 九类候选与风险下限 | `test_nine_categories_and_risk_floor`（9 参数） |
| 模型不能降低高风险主题 / 反证 hold | `test_model_cannot_lower_high_risk_topics_and_counter_sets_hold` |
| 坏引文、多证据不足、no_change、unknown | `test_bad_citations_insufficient_multi_evidence_and_no_change` |
| 人工审核仅元数据、不重复生成 | `test_human_review_is_metadata_only_and_candidates_not_regenerated` |
| 双 worker 竞争 | `test_dual_worker_race_calls_model_once` |
| 手动批次竞争、部分重叠、失去重叠 | `test_manual_batch_competition_and_partial_overlap` |
| 跨主体同号隔离 | `test_cross_owner_isolation_with_same_numeric_ids` |
| 原料过期边界 | `test_expiry_boundary_is_strictly_expires_after_now` |
| 模型调用期间来源替换 | `test_source_replacement_during_call_holds_without_candidate` |
| 模式 / epoch 变化（事前与在途） | `test_mode_and_epoch_changes_block_dispatch_and_receipt` |
| 暂停、恢复、紧急停止、重启与在途暂停 | `test_pause_resume_emergency_stop_and_restart` |
| 调用期间崩溃 UNKNOWN、不重派、迟到结果 | `test_crash_during_model_call_unknown_never_redispatch_and_late_result` |
| 调用期间取消 | `test_cancel_during_model_call_holds_without_redispatch` |
| 阈值、间隔、空闲、批大小、无自唤醒 | `test_threshold_interval_idle_batch_limit_and_no_self_wake` |
| 状态区分与 Matrix 契约/脱敏 | `test_status_distinguishes_missing_model_authority_incompatible_and_matrix` |
| standalone 实际启动/关闭、默认 off、专用模型不回退、R2.4 不共存 | `test_reflection_auto_host.py` 全部 4 项 |

## 5. 关键风险下限复核

Continue-01 确定的正式下限已落地并有测试：

- `duplicate_or_contradiction`：medium；
- `stale_info`：medium；
- `relationship_change`：high；
- 人格、身份、关系、承诺、正式画像、删除历史记录/遗忘等高风险文本：floor=high；
- 模型给出更低 `risk` 时由实现强制提升，不能降低；
- 反证 `counter` 至少 medium 且 `hold`；多证据类别不足时整条候选判无效，不写成低风险候选。

## 6. 未解决问题与边界

1. **集成复验**　首次启用允许自动启动。紧急停止后重建宿主仍须保持停止，即使停止原因与初始化标记同名。
2. **未部署、未操作生产库**：没有在生产配置/真实账本上启动、迁移或调用真实模型；所有验证
   基于临时 SQLite、stub 模型和测试环境专用模型配置。生产首次启用前仍需按
   `docs/R3-A00-reflection-auto.md` 第 9 节由运维完成备份、预检与人工复核。
3. **宿主测试未发真实模型请求**：`test_reflection_auto_host.py` 验证专用模型对象选择与不回退，
   但不访问模型端点；真实模型输出质量/延迟属于后续部署验证范围。
4. **控制操作入口**：宿主只读状态路由已提供；`start/pause/resume/emergency_stop` 目前为受信任
   宿主/运维 Python API，不新增远程写控制路由（避免扩大攻击面）；如需 Dashboard 控制按钮，
   属于后续独立变更。
5. **R2.4 不共存边界**：R2.4 开启时自动反思不构造；两者兼容运行若未来需要，应另行设计而非
   在本次默认路径中放开。

## Fix01 单批试点复验

在原集成提交 `aa5d60d` 上新增 30 项测试。使用合成库和模型替身，未访问生产、未调用外部模型。使用与本文件原验收相同的依赖，设置 MIND_ROOT 为 Mind 检出目录。

```sh
export PYTHONPATH="$MIND_ROOT/src:$PWD"
python -B -m reflection_auto_demo
python -B -m pytest -o addopts= -q tests/test_reflection_{auto,auto_host,authority,input,claims,review,flow}.py tests/test_r2202_{reflection_host,independent_authority,independent_routes}.py tests/test_r2500_host.py tests/test_standalone_http.py tests/test_reflection_http.py tests/test_thinker_http.py tests/test_thinker.py
python -B -m pytest -o addopts= -q tests/test_r1_message_interception.py
```

上述 Bash 命令依次得到演示通过、288 passed、31 passed。两次 pytest 各有 4 条导入弃用警告。三个变更 Python 文件的 Ruff 诊断由 42 项降至 41 项，本次没有新增诊断。

- 12 轮中指定 10 轮，核对模型实际证据及授权占用集合，正式表逐项不变。另用 LocalChat 预览后新增一轮，验证本次输入未扩大。
- 剔除缺关联、过期、跨主体、跨轮、排除会话、超长或授权代次不符的整批。测试预览后替换、领取前替换及标记派发时紧急停止。
- 双进程竞争与进程在模型调用中直接退出的反例连续复跑三轮。竞争失败方不覆盖当轮状态，退出后留待人工核对，重启不再派发。
- 复核模型未知、取消、撤权和结算间隙。修复三条派发前失败路径漏等异步结算的问题。当前未验证真实模型输出质量与生产试点。

## Fix02 模型消息兼容复验

基于 `1106ee6`。两个宿主用例只替换 HTTP 响应，经过 LocalChat、ChatModel 解码、20 项试点、候选存储及人工审核。修复前两例均返回 insufficient / invalid_model_output。修复后接受、拒绝分别通过，未重派，合成标记未出现在 SQLite 逻辑导出、返回值、审核历史或 Matrix 状态中。

另有 14 项解析器用例，覆盖元数据为空或带值、无正文、错误角色、非空工具及函数调用、未知字段、错误引用和不匹配引文等。按 Fix01 命令复跑，304 passed 和 31 passed，两组各有 4 条导入弃用警告，离线演示通过。本轮未用真实模型。需要另行在隔离环境确认真实候选可审核，旧质量结果不用于评价修复后的模型表现。
