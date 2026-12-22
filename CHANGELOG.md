# 变更记录

规则：每次改动插件代码都递增 metadata.yaml 的 version，并在本文件顶部追加一条。
任何 CREATE / ALTER / 索引变更还要同步递增 storage.py 的 SCHEMA_VERSION。

## v2.3.11 — 2026-12-22
R1 返工（PR #17 评审五项整改，基于 31dba3a 继续）：
1. 残留关键词误召回清理：技术词（重复/去重/sha256/像素指纹/照片/示例案例/示例经历）不再触发经历检索（keyword_routing 开/关均不触发）；任务书、代码块、引用材料、指令型消息、明确跳过在 natural_experience_fallback 开启时也跳过经历兜底（按内容结构判定，不靠长度阈值）；自然经历交流正控保留。
2. 任务写入歧义判断修正：完全匹配先于近似候选截断确定；标题空格规范化（折叠连续空白）贯穿匹配、落库与提示；`cyrene_update_task` 新增可选 `task_id`（按 ID 精确更新并校验归属）与 `create_new`（用户确认后明确新建，不被同一段歧义逻辑无限拒绝）；「C++ 复习」与「C 语言复习」不再误判歧义；受管项目拒绝与分段写回保护保留。
3. 课程绑定回退修正：`course_aliases` 绑定缺 `project_id` 或 `requirement_path` 时拒绝检索（`course_binding_incomplete` + 缺失字段原因），零 API 调用、零文件读取，绝不回退默认项目/默认文件；唯一完整绑定正控保留。
4. 真实组合回归：真实 `EverOSAdapter` + standalone `LocalChat` prepare 路径 + 模型替身，断言模型调用次数、检索调用目标、注入内容与任务库差异。
5. 测试环境：同源码 Core wheel 环境下基线 `fa3948d` 与候选失败集合逐条一致；standalone 测试子进程保留 PYTHONPATH；`_tool_spec` 支持 bool 参数。
无 schema 变更（SCHEMA_VERSION 保持 2）。

## v2.3.10 — 2026-12-22
R1 整改（Issue #16）：只读 EverOS 检索不再拦截消息：
1. 新增 `everos_adapter.keyword_routing_enabled`（默认关闭），公开配置构造入口真实读取；关闭时全文关键词路由不再把普通任务书误判为课程资料或歧义写入。
2. 只读适配器不再返回阻断式 clarify，移除固定 task id 1/2 查询；宿主入口兼容忽略旧适配器的 clarify，原始消息继续原链路。
3. 区分「明确跳过检索」与「未分类」：明确跳过不再被 natural_experience_fallback 捞回；经历试用仅限 experience 路由。
4. 课程检索要求明确课程绑定且唯一对象；无绑定或多绑定一律拒绝，不按默认项目猜测。
5. `cyrene_update_task` 写前对象确认：同名多项或近似歧义时澄清、零写入、不顺手新建；保留受管项目拒绝与分段写回保护。
6. 新增 tests/test_r1_message_interception.py 隔离回归（16 例），更新既有 EverOS 回归与钩子测试。

## v2.3.9 — 2026-12-19
公开仓同步 v2.3.8 基础能力：
1. 同步独立程序、远端记忆桥接、私有召回、核心影子、任务写回、澄清续答与 QQ 私聊试点闸门等模块及对应测试文档。
2. 保留市场审核要求：插件侧统一从 astrbot.api 导入 logger；独立程序无 AstrBot 时回退到 standalone_host.logger。
3. 移除含本机路径、实机回执与历史结果 JSON 的原始过程材料，示例账号与测试路径改为占位值。
4. 公开仓库地址：https://github.com/Lichfa0405/cyrene-memory

## v2.3.8 — 2026-12-19
插件市场审核修复：
1. data_reader.py、storage.py、commitment_entry.py 统一使用 from astrbot.api import logger，移除 logging.getLogger / logging.basicConfig 回退。
2. core_shadow.py、private_recall.py 同步改用 astrbot.api logger；独立程序无 AstrBot 时只回退到 standalone_host.logger。
3. 验证：相关回归 23 passed；真实 AstrBot 4.30.3 环境加载、L0 读写、承诺入口初始化通过；独立服务无 AstrBot 启动通过。

## 未发布 — 本地独立程序与 AstrBot 转接试用

- 独立程序提供浏览器聊天和记忆管理，统一保存长期记忆、项目进度与承诺。
- AstrBot 开启转接后，通过接口读取和保存记忆，执行记忆查找工具和承诺命令。支持同机、单个授权 QQ 私聊入口。
- 已覆盖转接模式下确认前查空、确认后跨入口找回，以及画像写入和工作记忆查找。安装与试用见 [STANDALONE.md](STANDALONE.md)。
- 修复独立程序从名称含点号的目录启动时无法加载本地模块的问题。

## v2.3.7 — 2026-12-08
V03/V04 收尾：
1. V03 原始记录保留；新增真冲突题「第二场，6 月 17 日那场」（第 2 场仍是 5 月 20 日），只澄清、零模型调用、无引用。
2. V04 用可控时钟让候选自然过期；用户只回「第二场」时提示重述日期或活动名，零模型调用、无引用。
3. 无候选的孤立序号统一走该重述提示；普通数量仍不会被误判为场次选择。
4. 验证：unittest 49 passed；宿主门禁 39/39。

## v2.3.6 — 2026-12-08
澄清候选按实际保存顺序显示编号与可区分时间：
1. 插件侧直接渲染「第 1 场：11 月 5 日 09:00；第 2 场：11 月 5 日 16:00」，编号严格对应本轮保存的候选顺序。
2. 同日两场回归拆成两段断言：首轮确实显示两个可区分选项；第二轮回复「第二场」只引用第 2 项。
3. 验证：unittest 49 passed；宿主门禁 38/38。

## v2.3.5 — 2026-12-08
澄清续答再补两条回归：
1. 普通数量不再消费澄清候选：有待选场次时说「我明天有两个会」，不会把「两个」当成第二场；不按旧候选改写，也不引用上一轮记录。
2. 同日两场按证据 ID 绑定：候选日期相同时改写带上时间；作答只保留所选证据，取不到所选记录则澄清，另一场不会进入引用。
3. 验证：unittest 48 passed；宿主门禁 37/37（新增两条真实 wheel 回归全过）。

## v2.3.4 — 2026-12-08
补两条澄清续答回归：
1. `第二场班会几点开` 在真实 wheel 下按本轮候选顺序解析并引用第二场原记录。
2. `第二场：11 月 5 日那场班会几点开` 同时覆盖序号、日期与「那场」，改写后引用第二场原记录。
3. `_strip_selection_tokens` 清洗全角/半角冒号，避免改写后残留标点影响 Core 对象匹配。
4. 验证：unittest 47 passed；宿主门禁 35/35（新增两条回归全过）。

## v2.3.3 — 2026-12-08
澄清续答（合成两场班会）：
1. `PrivateRecallPilot` 保存本轮澄清候选，按授权主体 + 命名空间 + 会话隔离，120 秒有效；仅在澄清文案直发成功后登记，序号成功使用后清除。过期、无上下文、越界、换主体、换会话或切换话题都不会误用旧候选。
2. 短回复「第二场」按本轮实际展示顺序解析并受控改写成「日期 + 原问句」再交给现有 Core wheel；「第二场，10月29日」序号与日期冲突时直接请求澄清且不调用模型；「那场」在插件侧清洗，修复 Core 对象匹配被额外二元组拖偏的问题。
3. 新增 `ClarificationFollowUpTest` 与 hook 级直发成功/失败用例；宿主门禁真实 wheel 补完整日期、那场、第二场续答、第二场引用反查、过期/换主体、冲突与越界检查。
4. 验证：`unittest discover` 47 passed；宿主门禁 33/33（wheel `29076c0a…`）。

## v2.3.2 — 2026-12-08
补合成并发/直出/回退用例，并固定策略源失败码：
1. 新增 `tests/test_pilot_hooks.py`：并发直出与并发答案互不串线、澄清/留白请求前直发并停止模型、直发不可用/发送异常回退、来源与 API 失败码跨重试稳定。
2. `CoreRecallProvider._ensure` 统一抛出 `PolicyError(code)`，保留 `CoreProvenanceError.code` 及显式 `core_api_incompatible` / `policy_request_invalid`，不再退化成 `RuntimeError` 或异常类名。
3. `PrivateRecallPilot.plan` 的 `failures` 键优先使用异常 `.code`；`artifact_mismatch_falls_back` 期望改为 `core_artifact_mismatch`。
4. 验证：全量 52 passed（2 subtests），合成验收 11/11，固定 wheel 隔离验收 11/11。

## v2.3.1 — 2026-12-08
按 Core `decide_answer(question, hits, reference_time)` 接四种结果：
1. `CoreRecallProvider` 改为调用固定 wheel 的 `cyrene_mind.policy.decide_answer`，把 `answer` / `partial` / `clarify` / `blank` 映射为插件策略契约；只消费返回的 `evidence_ids` 与 `must_state`。
2. 证据严格按 `decision.evidence_ids` 选取并绑定 `source_refs`；未选中的召回候选不进入回复，选中项缺引用时降级 `partial` 或留白。
3. `clarify` / `blank` 在 `on_llm_request` 内直接发送并 `stop_event()`，零模型调用；仅当宿主不支持直发时回退到原 `on_llm_response` 覆盖路径。
4. 固定 wheel 更新为含策略入口的 `0.1.0` 构件（SHA256 `7c6775b5…be704`，对应 Core PR #37），Core 隔离验收改用时间问题与 `event_time` 夹具；复跑需显式传 `--wheel`，摘要不符直接失败。
5. 新增合成验证：四种结果映射、只引用选中证据、并发请求互不串线、澄清/留白请求前停止模型；合成验收 11/11，安装新 wheel 后全量 45/45 通过。
6. 旧构件 `8531…` 的 Core 隔离验收 11/11 结果按原样存档到 `tests/acceptance/history/stage3_private_recall_core_result_85311049.json`，仅作历史记录，不再作为当前门禁。

## v2.3.0 — 2026-12-08
首版回答策略接入（复用已验收的真实 Core 召回，不重跑 wheel 召回测试）：
1. 新增 `answer_policy.py`：`answer` / `partial` 直接由选定证据渲染最终回复并保留 `[source_ref]` 引用，不再把证据交给模型自由发挥。
2. 证据不足不硬答：`answer` / `partial` 无可用证据时，有澄清文案转 `clarify`，否则留白；`partial` 无缺项降级为 `answer`。
3. `clarify` 缺渲染时留白，`blank` 缺文案时使用安全默认值；证据按 ID 去重并限流。
4. 回复路径统一走直出：`on_llm_request` 写入策略文案，`on_llm_response` 覆盖模型输出；结构不合法仍按固定原因回退老链路。
5. 新增合成策略测试与合成验收项（证据充分、部分支持、澄清、留白、证据不足、异常回退），不依赖真实数据。

## v2.2.1 — 2026-12-08
Stage 3 pilot 接上真实 Core provider 并用固定 wheel 跑隔离验收：
1. 新增 `CoreRecallProvider`：懒加载宿主已安装的 `cyrene_mind`，复用来源/版本/wheel 摘要校验，只调用 `service.recall`。
2. 把真实 `RecallHit` 映射成策略契约：有引用命中作为选定证据，缺引用的命中按 Invariant 7 丢弃并记为部分支持缺项；无命中或全被丢弃时采用留白渲染。
3. `build_from_config` 在开关打开且未注入 provider 时自动接真实 Core，库路径沿用 `core_shadow_db`；构件/库/API 不可用时首次请求即回退原链路。
4. 新增 `tests/acceptance/stage3_private_recall_core.py`：临时 venv 安装固定 wheel（SHA256 8531…），覆盖真实证据进入回复、部分支持、留白、默认关闭、未授权、缺库与摘要不符回退，召回零写入；11/11 通过。

## v2.2.0 — 2026-12-08
Stage 3 授权私聊的 Core 回忆回复接线（默认关闭）：
1. 新增 `core_recall_pilot_enable`，默认 `false`；开启后只在唯一一条已明确授权的私聊入口生效，其余群聊、未知身份、缺映射、多入口、策略/构件不可用全部走原回复链路。
2. 新增 `private_recall.py`：消费 Core 策略的证据 ID、缺项与选项；`answer` / `partial` 只用选定证据回答并保留可回查引用，`clarify` / `blank` 直接采用策略渲染。
3. 回复路径接入：策略命中时替换本轮记忆块，直出文案在 `on_llm_response` 覆盖模型输出；异常、结构不合法或空证据只记账并回退。
4. 门禁与影子共用 `core_shadow.precheck_reason`，日志只记固定原因、计数与不可逆短摘要。
5. 新增合成策略单元测试与隔离验收脚本，覆盖选定证据进入回复、部分支持、澄清、留白、未授权跳过、异常回退与默认关闭。

## v2.1.6 — 2026-12-06
复审修订：去掉全局模块清理，保留来源与兼容性门禁：
1. 删除 TypeError 时清空 `cyrene_mind*` 再递归重试的逻辑；旧模块残留只校验来源、版本、wheel 摘要与适配器 API，不兼容就关闭临时资源并跳过 Shadow。换包需重启宿主进程，已写入 README 运维说明。
2. 预检跳过日志改为固定原因与计数，命名空间/身份只输出不可逆短摘要，配置只输出映射规模；去掉原始 namespace 和配置 map_ns。
3. 移除一次性入口探针，保留受控的固定原因跳过日志。
4. 新增旧模块残留、构造中途抛错关闭 runtime、artifact 摘要不匹配、日志无原值、入口探针移除等回归；验收 44/44 通过。
5. README 明确 webchat→NapCat 指定私聊的已有转接可按需显式映射，不按同号码自动合并；其他入口须各自验证可信身份后映射。

## v2.1.5 — 2026-12-06
试用无 diff 的最小修订：
1. 宿主边界回读 `sender.user_id`，把非布尔整数 actor 与去空白后的非空字符串 actor 统一规范成字符串；授权预检与 Core 适配器消费同一个值，布尔值视为无身份。
2. 未进入 Core 的分支记录固定脱敏原因与计数：`switch_off` / `event_fields` / `non_private` / `missing_namespace` / `no_authorization`；不记录原始 actor、查询或记忆正文。
3. 预检仍在 Runtime 初始化之前，未知身份失败关闭。
4. 验收新增同一授权身份的 int / str 首触发对照，缺映射、错误身份、非私聊、缺字段、开关关闭均断言 `build_runtime` 0 次；合法私聊首触发断言 1 次且旧回复不变。

## v2.1.4 — 2026-12-06
影子门禁前移到 Runtime 初始化之前：
1. `CoreShadow.compare` 在 `_ensure` 前预检私聊类型、连接实例命名空间、发送者与授权映射；群聊、未知账号、缺映射、缺命名空间的首条消息不再触发 `build_runtime` 打开目标。
2. 适配器原有检查保留，作为第二道防线；合法私聊首次触发才初始化隔离库。
3. 验收新增首触发回归：上述跳过场景断言 `build_runtime` 调用次数为 0 且库未被改动，合法私聊首触发断言调用 1 次并保持零记忆/事件写入。

## v2.1.3 — 2026-12-06
Core 影子接入已安装包与授权私聊旁路（Stage 3 首版）：
1. 只导入宿主已安装的 `cyrene_mind`，删除工作区 src 注入、`core_shadow_src` 配置与自动回退；包装缺失/库缺失/初始化失败时静默跳过，日志只记异常类型，不含路径、正文或账号标识。
2. `_shadow_compare` 改从可信 AstrBot 事件读取连接实例命名空间、发送者、消息类型、会话与实际检索词，交给 `AstrBotShadowAdapter` 做授权私聊映射；取消固定主体。未知身份、未知命名空间、非私聊、缺映射由适配器跳过并计数。
3. 新增 `core_shadow_subject_map` 配置（`{namespace: {actor: subject}}` JSON）；留空即全部跳过。
4. 验收脚本使用临时合成库，覆盖零记忆/事件写入、召回异常、关停、包缺失、真实插件调用点与日志无正文。

## v2.1.2 — 2026-11-30
recall.py 补跨用户隔离（不改变排序行为，实测十题逐题一致）：
1. auto_facts 专名路 A / A2 补 user_id 过滤
2. event_stream 专名路 B、关键词路、稀有词 df 统计补 user_id 过滤（df 不按用户算会让 IDF 权重失真）
3. embeddings 向量路改 JOIN event_stream 过滤，因 embeddings 表本身无 user_id
验证：注入块级十题 A/B 对照 4/4 完全一致；面板重载成功。

## v2.1.1 — 2026-11-29
正确性修复九项（不改变注入行为）：
1. L2 向量召回补 user_id 过滤，堵住跨用户候选泄漏
2. 删除 __init__ 末尾无条件 page_api = None，页面 API 首次成功注册
3. 归档 SQL 改按用户的相关子查询，「最近 50 条」只在本人范围内比较
4. 删除 L1 时同步清理对应 embeddings，治孤儿向量
5. storage._conn 加 busy_timeout=10s 与 journal_mode=WAL；main.py 内 9 处裸连接统一走它
6. inject_l1 真正读配置，并补进 _conf_schema.json
7. _current_query 实例属性移除，改为 _build_memory_block(user_id, query) 显式传参
8. 删除无调用点的死代码 _rank_l0
9. 注入块超限改为按行切，不再切半行

结构变更：新增 meta 表存 schema_version，SCHEMA_VERSION 由 1 起算为 2。

## v2.1.0 — 2026-11-29 之前
P3 渐淡、双路召回、使用痕迹字段、归档打包等既有功能。
