# R2.0-03 隔离开发与验收回执

## 结论与基线

- 公开 PR #20 的候选仍为 `63cf48b592208a9488b4fd08670b1f78b6efe50c`（开工时核对公开 GitHub PR、分支 HEAD 与 `git ls-remote`）。本轮在该提交上增量开发，独立分支 `feat/r2-03-thinker-memory-access`；不合并、不部署。
- 实际执行测试、截图的源码冻结提交：`314f83d267c2b1b3114979c3b0d6d5de5609efd9`，tree `507052d0c70298da92c72b5b66ae9deb4079b2a7`。本回执和对照数据是测试后补交的说明，不改变运行代码。各工作面由原生子智能体并行实现与独立验收。
- Python 3.12.16，pytest 9.0.2，Core `e053e330fcfae5580cab304b16649bc54560533d`。测试数据库由程序新建，仅使用合成资料、替身推理、局域回环 HTTP 与独立 Chromium 页面。真实付费模型请求 0、真实个人记忆访问 0。
- 现有模式保持默认关闭；只修改独立思考代码和面板，未修改旧业务写入/表结构/桥接链路。未切换生产、未安装到 AstrBot。

## 验收项目与可复跑证据

本轮验证的是确定性授权、检索和模型协议的接线行为；模型替身预先给出可控答案/检索动作，不能据此宣称真实模型的自主判断能力已达标。

| 项目 | 本轮合成验收证据 |
| --- | --- |
| 1. 总结追溯原始记录 | `test_raw_followback_only_explicit_eligible_links`、`test_loop_uses_delivered_evidence_and_keeps_database_unchanged`：先获得 L2，总结链接回查原话，程序核验已发送编号。 |
| 2. 当前决定与旧决定 | `test_retrieve_raw_then_latest_and_reconcile_total`：旧 amber 新 blue 同时交付替身，独立回答采用 blue，旧记录仍保留。 |
| 3. 历史任务与当前状态冲突 | `test_loop_uses_delivered_evidence_and_keeps_database_unchanged`：过去关闭陈述与 `task:1` 当前 active 快照共存，结果明确区分。 |
| 4. 多项证据的综合 | 上述两项分别提供多条原始事件、总结和当前任务快照，核验多个来源引用；`test_reader_six_sources_and_exact_scope` 核验六个来源。 |
| 5. 证据不足时追加 | `test_retrieve_raw_then_latest_and_reconcile_total`：初始 5、回查 1、关键词再查 1，三次模型替身调用。真实页面演示另外复跑初始 5、回查 1。 |
| 6. 无依据保留未知 | `test_no_new_evidence_stops_query_and_does_not_assert_fact`、`test_termination_and_invalid_queries`：不足时不生成可用的无据结论。 |
| 7. 跨主体与跨项目拒绝 | `test_reader_six_sources_and_exact_scope`、`test_bad_model_actions_cannot_expand_or_fabricate`、`test_link_map_cannot_expand_project_subject_or_time`：同名兄弟项目、另一主体、越界来源、越界时间、路径、SQL 均无越权结果。 |
| 8. 重复与预算终止 | `test_fourth_unique_query_never_reads_db`、`test_cumulative_material_budget`、`test_termination_and_invalid_queries`：第四个独立追加请求不访问数据库；重复/无新增/预算耗尽终止。 |
| 9. 敏感信息过滤 | `test_secret_filter_on_actual_payload`、`test_known_and_unlabelled_secret_not_in_archive_or_payload`、`test_loopback_actual_request_is_valid_redacted_json`：合成密钥不进入实际发送 JSON，内容仍可解析；归档过滤另验。 |
| 10. 聊天及桥接并行 | `test_new_scope_http_keeps_bridge_and_chat_available`：思考替身被阻塞时实际回环服务仍完成 bridge prepare、普通 `/api/chat`；释放后思考完成。 |
| 零写入、终止状态与重启 | 主库 SHA-256 前后一致；`test_cancel_is_terminal_even_when_transport_returns_late`、`test_loopback_cancel_blocks_late_failed_primary_fallback`、`test_global_timeout_across_calls`、`test_archive_concurrent_cancel_vs_complete`：取消/超时/重启后迟到回执不可覆盖终态，不自动重发。 |
| 假引用与事实类别 | `test_bad_model_actions_cannot_expand_or_fabricate`、`test_legacy_free_text_fabricated_reference_rejected`：拒绝不存在或未递交编号。面板明确区分原始记录、既有总结、当前任务快照、模型推断及待验证假设。 |

独立验收 `tests/test_r203_acceptance.py` 的固定答案/反例先于最终主代码冻结，代码实现方未对评分放宽。六类来源的覆盖、未检索来源控制、逐条引用核验、零写入、重启和真实回环正控均可用以下命令复跑。

```sh
python -m pytest -q tests/test_thinker*.py tests/test_r203*.py
python -m compileall -q thinker standalone_app.py
node --check standalone_dashboard.js
python tests/thinker_r203_demo.py
python tests/r203_panel_smoke.py
python tests/r203_regression_compare.py /path/to/clean-pinned-baseline --output-dir /tmp/r203-regression
```

## 全量回归失败集对照

根目录直接 `pytest` 在基线已发生同名 `test_drill.py` 收集冲突；importlib 模式另触发基线 import error。脚本按 `tests`、根 `test_reader.py`、每个 `experiments` 测试目录分别执行相同命令 `python -m pytest -q <group> --tb=no -r fE`。根 `test_reader.py` 无可收集 pytest 用例（exit 5）。以下计数是普通测试项，不把 subtests 当作额外用例。

| 完整分组结果 | 通过 | 失败 |
| --- | ---: | ---: |
| 开工时基线：tests 165/8，experiments 133/14 | 298 | 22 |
| 集成方同命令复跑基线：tests 164/9，experiments 133/14 | 297 | 23 |
| 候选：tests 247/8，experiments 133/14 | 380 | 22 |

- [逐组原始对照与失败节点](R2-thinker-memory-access-comparison.json) 记录第二轮实际执行：22 个共同旧失败、1 个仅基线失败、0 个仅候选失败、0 个收集/运行异常（允许根 test_reader.py 无测试）。候选 82 个新测试项全通过；旧失败集合与开工时完全一致。
- 8 个旧 QQ TicketGate 相关失败，例：`expected a verified ChatUI to QQ main private fixture`；14 个旧 project-memory wiring 相关失败，例：固定来源校验 `IsolationError(source_mismatch)`。不在本轮改代码或重写旧断言，不把这些用例算作通过。
- 第二轮独有的旧失败 `tests/test_standalone_http.py::test_project_handoff_is_recalled_by_short_question_after_restart`：隔离单项重跑基线 1 pass（2.73 s）、候选 1 pass（3.61 s）。第二轮在其他独立验证并发时运行；不能声称修复了这条旧测试，按间歇性异常保留。

**独立验收最终串行复跑**（另起干净检出，停止其余浏览器与测试负载后才开始）：

- 同一候选源码 `314f83d267c2b1b3114979c3b0d6d5de5609efd9`，独立定向测试 **101 通过**（原 thinker 19 与 R2.0-03 新增 82）。
- 基线 298 通过、22 失败（tests 165/8，experiments 133/14）；候选 380 通过、22 失败（tests 247/8，experiments 133/14）。
- 22 项失败逐个编号完全一致，基线独有 0，候选独有 0，收集/运行异常 0。基线的间歇性 HTTP 失败本次未出现。不据此声称旧缺陷已修复。
- [独立串行逐组原始对照及失败节点](R2-thinker-memory-access-independent-comparison.json)。本次串行回执是最终结论；上文保留并发阶段的实际数据而非掩盖波动。

## 浏览器和实际演示

源冻结版使用真实 `LocalChat` / `LocalHTTPServer` / 现有 dashboard，在临时合成数据库上运行。替身收到初始 5 条，主动要求回查 `l2:1`，获得新增 1 条 `event:1`，返回已调整按需加载、任务仍待验收；未收到部署回执故明确保留未知。合成用量两次各 120 tokens，合计 240，模拟费率估算 CNY 0.00028；没有实际费用。业务库文件 SHA-256 前后相同。浏览器不允许离开本机合成服务的请求；截图前等待实际结论和总用量显示，并展开证据。无 JS pageerror。`node --check standalone_dashboard.js` 通过；17 个 Python 源/测试文件 AST 解析通过。

- `r203-desktop.png`：1420×2230，完整页面，SHA-256 `a7ddbac13af07b2072579ad1af895564cb4ae8ec7b148f8ed478a25a8e78adf2`。
- `r203-mobile.png`：390×3219，完整页面，SHA-256 `0751e724ea3cde7a819baa0da3bb577a24aa369945448612ad31bceca0deb15c`。

截图由本次合成 UI 实际渲染，不是设计稿；单独交付，不膨胀源码库。Chromium 实测 158.0.8127.0，Playwright 1.66.1；系统 Chromium 启动不可用，Playwright 官方下载被当前网络限制，因此在独立临时目录从固定版本 `@sparticuz/chromium@158.0.1` 取得可用本地浏览器。如使用系统或 Playwright 自带浏览器，不需要这个 npm 包。纯前端拦截 API 烟测也通过（界面窄化、重试编号、停止思考、历史/检索记录、未知总用量、字面 XSS 内容、旧范围和 390px 无横向溢出），与真实本地服务演示属于不同证据。

## 遗留限制与下一步

1. 真实个人记忆与真实模型的自主查询能力没有运行。由负责人另行选择合成/脱敏可信授权范围、确定允许的模型与费用，并让实际实例负责人操作；不自动调用付费端点。
2. 旧业务表没有完整项目归属及总结原文外键，授权项目与来源编号/链接必须由可信宿主或人工核对建立。来源不明确或超出映射时不查询，不自动把同名任务归为同一项目。来源版本哈希只代表读取到的行；各轮读取不是同一长事务，不能保证多轮结果对应同一全局快照或真实历史正确性。未来需稳定项目身份/版本映射和原始证据关联治理；不迁库。
3. 授权来源可配置，单条材料超出字符预算或包含 NUL 等不完整内容时跳过，不裁掉后半段后仍当作完整证据；命中数代表预算内返回材料数，不是整个数据库匹配总量。Evidence 字符预算按保留正文计量，不是整个 API 请求字节数，也不等于 token 预算。
4. 发送前过滤覆盖已知凭据格式和有标签/歧义的结构化密钥，兼顾归档过滤；不能凭规则证明任意无标签秘钥都能识别。实际资料接入仍需人工/数据治理级敏感项授权和更强的 DLP 验证。模型引用经过程序核验，但模型结论是否真正被证据支持仍需要人工或独立评估；不能将模型自己的推断视为原始事实。
5. 取消后迟到结果不得覆盖终态；已发 HTTP 可能仍在服务端执行、费用可能已发生；当前保留本机忙碌位等实际回执结束，重启未完成作业只取消/标中断，不自动承诺归还费用。真实模型端无取消承诺。
6. EverOS 延后接入，暂未引入真实数据迁移、自动唤醒、任务/人格写回、外部执行器、正式部署。关闭 `thinker.enabled` 并重启独立服务即可停用，不需修改原记忆库。旧 QQ/wiring 失败仍需另立任务处理。
