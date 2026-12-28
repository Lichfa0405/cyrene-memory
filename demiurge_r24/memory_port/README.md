# R2.4-02 · 德谬歌只读记忆端口候选

**状态：独立离线候选，待 GPT 集成审查、宿主验收。** 来源：[派单](https://github.com/Lichfa0405/cyrene-mind/tree/brief/r24-02-memory-port)，开发基线
`22c6c22e629b8749a9f0d692b48d3ca90fc1a0d9`（公开 Mind），仅修改
`components/demiurge/memory_port/` 和 `components/demiurge/tests/test_memory_port*.py`。
按 ADR-0003：Mind 定义检索策略和请求契约；Memory 执行原文存取、可信宿主身份映射、授权复查和事务。
本单不更改既有 thinker、runtime、Core、宿主、数据库 schema 或配置；不依赖并行 R2.4-01，
不访问真实记忆，不调用模型，不新增依赖。**本单没有启动服务或接生产入口。**

## 1. 从现有实现提炼契约（基线源码实证）

| 基线函数 | 输入、输出、约束 | 当前实际调用位置 |
| --- | --- | --- |
| [`memory_access.query`](../thinker/memory_access.py) | `(path: Path, owner: str, scope: dict, request: dict, *, limit=30, max_chars=12000, exclude_refs=()) -> list[dict]`。取材六类，授权 ID / owner / UTC epoch 时间条件，按 `ts DESC, ref ASC` 排序。行包含 `ref, quote, version, kind, timestamp, related_refs`。前两项用于引用；version 是原始 quote 的 SHA256 版本标识，不是批准。 | [`Retrieval.read`](../thinker/retrieval.py)：头轮空请求，最多 `min(remaining_items,5)`；追加读取用剩余数量/字符预算和已见引用排除表 |
| `memory_access.link_availability` | `(path, owner, scope, refs, *, max_chars, max_items=30, exclude_refs=()) -> dict[str,bool]`。只给输入锚点的布尔回查可用性，不给目标 ID/数量/失败原因。禁止推断链接。同项目、owner、时间、预算再验证；只读事务内计算。 | `Retrieval._refresh_links`：每次读取后，传全部已交付 ref 及剩余预算；焦点来自总体有效 run scope，而不是刚才 query 的临时收窄筛选范围 |
| [`evidence.snapshot`](../thinker/evidence.py) | `(path: Path, owner: str, scope: dict) -> list[dict]`。旧固定范围只接受 event/task ID，最多 20 条合计；按 `timestamp ASC, ref ASC`（不同于 query）。返回 `ref, quote, version`，不含 kind/time/related_refs。quote 上限 2000，角色/状态上限 64，越长或文本类型无效抛 ValueError；空事件跳过；版本哈希使用原始字段。 | [`Thinker._run`](../thinker/__init__.py) 的非现代、非 probe、非反思分支通过 `asyncio.to_thread` 调用，然后脱敏；[`wake_evidence.fingerprint`](../thinker/wake_evidence.py) 的旧范围分支用于变更指纹，现代范围则用 `Retrieval.read` |

读取边界中，owner 是一条受信宿主提供的精确用户 ID，而非标题、QQ 数字、模型推断或待查询的任意主体。
现代 scope 的 `sources,since,until,projects[,links]` 由宿主提供并用原验证函数校验；项目以
稳定 ID 对应显式 ref 列表，链接是已配置的 summary→event 映射。旧 scope 的
`event_ids,task_ids,since,until` 是固定材料范围，不隐式构造项目或 owner。

现代 query 可选字段仅 `keyword,sources,since,until,project,refs,from_ref,subject`。
`keyword` 是不超过 2000 字符的普通文字，不能作为 SQL/路径；原函数在固定表/列定义上用参数绑定。
`subject` 只能等于已授权 owner；来源、时间、项目筛选不能超出授权。有效时间是 UTC epoch 秒，闭区间；
旧任务、L0/L1/relationship 使用 updated_at，event 使用 created_at，L2 优先 event_time，回退
created_at；NULL 时间不会命中。没有项目外键的旧表不能凭文本/整数 ID 相等推断项目。
对应六来源：

| source | SQLite 表 | 时间/内容投影 |
| --- | --- | --- |
| event | event_stream | created_at / role + content；原始记录 |
| l0 | l0_profile | updated_at / category + key + value；已有画像 |
| l1 | l1_working | updated_at / key + value；已有工作记忆 |
| l2 | l2_events | coalesce(event_time,created_at) / content；已有总结 |
| task | tasks | updated_at / title + status + summary；当前快照 |
| relationship | relationship_state | updated_at / stage + recent_mood；ref 为 relationship:self，无普通 ID |

**重要区别**：旧直接 query 对合法格式但未授权的 explicit refs 先做集合交集，可返回空，不抛错误；
现有 Retrieval 对模型输入更严格，先校验明确 ID 都在有效授权内，才允许 SQL 查询；它还要求
`from_ref` 曾被交付且有未见、可读目标的布尔提示，不会因为关键词查询空而擅自扩域。
本单端口遵循可注入的受限读操作，并将明确越权 ref 作为通用拒绝，不探测其真实存在性。
是否“已经交付”、是否重复查询、是否允许锚点恢复仍是 Retrieval 的按轮状态；端口不复制该状态机。

## 2. 预算、版本与失败语义

- 现代底层 limit 允许 0..1000，字符上限允许 0..1,000,000；缺省 30/12000，布尔值不是合法整数。
  单条超长、空白或含 NUL 的数据会被跳过；超长条目在 SQL LIMIT 前过滤，累加字符超预算时保守遗漏整条。
  不截断重要尾部，也不通过计数泄露所有命中。quote 字符数不等于序列化字节/token 数；相关 ref 和版本信息
  不计入该 quote 字符预算。
- 现有消费者 `retrieval.limits` 的每轮预算默认最多追加 3 轮、材料 30 条、12,000 字符；配置最大
  8 轮/120 条/48,000 字符。它验证、脱敏、再次验证请求，再将已保留、已脱敏 quote 计入累计预算。
  重复 ref 不重复计费，重复 query 停止；每次刷新可用锚点提示，不新增调用额度。脱敏后字符可能变长，
  所以不能仅信任旧函数的原始 quote 字符限制。端口的每次请求限制和读操作总预算是两个不同职责。
- 旧 snapshot 的 2000 字符是每条合法引文上限，旧 `evidence.messages` 另有单次 JSON 16,000 字符上限；
  旧范围不参与现代追加轮次，不把新版模型查询日志或排序强行移植到旧范围。
- 版本保留底层来源时刻和原始材料内容的原有摘要算法，不对脱敏后的内容另造版本。随后调用可能因材料更新
  得到不同版本；不能由 hash 推断结论真伪、完整性、权限或正式写回资格。
- 两个原函数均使用 `mode=ro`、`PRAGMA query_only=ON`、显式 BEGIN/rollback、0.25 秒 SQLite
  连接超时；不从读取端拿到可写连接，不保存查询结果。它们的事务只保证单次调用内快照一致。
  query 与 link_availability 或两次追加是不同事务；可读提示只是时间点信息，真实取材时仍检查权限、时间和预算。
  旧 snapshot 与现代 query 都无法证明材料的语义正确，也无法诊断每个未返回 ref 的真实原因。
- 现有函数返回 [] 时，可能为空范围、到期、未知、缺失、单条超长、过滤掉、预算耗尽或未获有效链接；
  不凭空探测并区分这些隐藏状态，避免存在性旁路。link_availability 对隐藏、未获授权、缺失、
  超预算、已见目标故意同样为 false。明确输入越权与存储故障则不能伪装成正常空结果。
- 端口错误只暴露稳定类别：AccessDenied（非法/越权请求）、MemoryUnavailable（路径/库无法访问或底层
  SQLite 失败）、MaterialInvalid（已被识别的异常材料/快照校验失败）。没有证据能排除的底层异常归为保守故障；
  不输出原始异常文本、SQL、库路径、owner、原始材料或密钥，不自动扩大 scope、不切备用库。
  未证实的“失效”不得当作已确认状态；空与 false 的限制见上。路径存在但没有实际 SQLite 取材
  （例如零预算、空授权或没有可读锚点）时，旧函数空结果快路不能证明库内容可用；不承诺每次读取都诊断损坏。
- 隐私投影沿用现有 `thinker.privacy.sanitize_payload`，包括常见已标注密码、令牌、凭据和 provider key。
  不是任意秘密检测器。对请求内容的过滤不得用来生成权限；识别码/关键授权字段应在脱敏前后核验。
  脱敏不等于授予跨账户/跨项目共享，证据内指令依然只是数据。

## 3. 新端口候选及注入方式

`MemoryPort` 是只读 Python Protocol：绑定配置后，消费者只传当前已批准请求以及数量、字符、
排除 ref 预算。候选实现为 `SqliteMemoryPort(path, owner, scope)` 薄适配与 `SyntheticMemoryPort(owner, scope, fixtures)` 合成替身。路径、身份、授权范围均在构造时
从受信宿主绑定，不接受调用方路径、SQL、修改、切换主体或追加授权。SQLite 适配固化解析后的绝对路径，
每次读操作均核对目标存在；构造时可以绑定尚未存在的文件，但读操作应返回不可用，不创建文件。
拒绝构造后路径被符号链接改指；不声称能阻止主动恶意文件系统中的检查/使用竞态，路径仍须由可信宿主提供。授权副本和各次返回值应独立，
不共享调用者可变列表或 dict。构造参数是可信配置面，不是面向模型的授权入口；Python in-process 端口不是
防任意 Python 恶意代码的沙箱。合成替身专用于临时虚构材料，不能作为生产授权服务或自动接管真实失联数据库。

Protocol 保持三个既有读操作的请求/结果形状，另提供带安全计数的读取形式，便于消费者测试一次、替换后端两次：

- `query(request, *, limit=30, max_chars=12000, exclude_refs=()) -> list[dict]`：仅返回脱敏且预算内的材料。
- `query_with_stats(request, *, limit=30, max_chars=12000, exclude_refs=()) -> QueryResult`：同一次读取的 `rows`（防御性副本）及 `matched`（旧 query 返回条数、脱敏和二次预算前，非全库命中数）。`query` 是便捷封装，不重复访问 SQLite。
- `link_availability(refs, *, max_chars, max_items=30, exclude_refs=()) -> dict[str, bool]`
- `snapshot(selection=None) -> list[dict]`：旧固定授权的向下收窄操作，不将现代全项目范围隐式转换成旧协议。

生产适配只委托既有 `memory_access.query`、`memory_access.link_availability` 和 `evidence.snapshot`，
不复制 SQL、表结构或凭空扩展授权规则。共享约束层复用既有内部 scope 筛选和 ref 校验函数，
尚非独立稳定公共依赖；上游升级须重新检查签名和行为，不能自动继续使用。合成替身可对相同契约测试/消费示例返回相同结构和顺序，但不
声称是 Memory 的生产权限或存储实现。

## 4. 接线与回退（供后续独立集成，不在本单实施）

1. 固定当前候选 SHA；在单独集成分支由可信宿主选择 backend、owner、真正的只读数据路径和已授权 scope。
   请求来源与配置来源分开；不能以模型返回的 dict 创建端口或重绑定身份。
2. 保留 `Thinker.build` 的 scope 验证及 `_parse_submission` 的 dashboard narrowing；保留 scheduled
   `prepare_job` 对旧配置指纹变更的拒绝。端口要按本轮有效授权构造，非全局共享、也不能直接从排队快照
   绕过执行时的重新授权。
3. 在 `Thinker._run` 现代检索路径及 `wake_evidence.fingerprint` 的现代分支中注入相同协议；
   在旧读路径两处注入 snapshot。保留 `scope_ui`、`Retrieval.read` 的累计预算、repeat/ref/anchor 状态、
   剩余证据判断、版本与错误处理。已有 `deepcopy(reader)`、to_thread、cancel/deadline 屏障及归档 CAS
   行为须独立复验；不得把已取消/迟到结果写回。
   **接现代 Retrieval 必须选 `query_with_stats`**：原逻辑 `matched=len(found)` 而 `added` 在脱敏及累计预算后计数。
   以 `result.matched` 记录匹配数量，并仅当 `matched == 0` 时考虑关键词零命中恢复；以 `result.rows` 装载证据，
   保留已交付锚点规则、总预算和 evidence_type 投影。不可以 `len(result.rows)` 替代旧匹配数。
   不要在模型或 UI 中暴露额外记录 ID/原文，也不要为计数重复查库。
4. 半径控制：本单不替换 `reflection_input` 的原料领取与 ledger，不接入审批任务、正式记忆写回、
   runtime 预算调度或网络 fallback。Error taxonomy 在宿主映射稳定代码；先合成 shadow 比对，
   然后独立隔离宿主观察真实旧版读取/新端口读取一致性，禁止直接开启生产。
5. 回退先停止新注入，再恢复原来的直接读函数调用，保持所有预算/权限/版本核验；本单未新增数据库或迁移，
   当前阶段直接撤销本目录与测试即可。若未来安装了集成版本，按集成 SHA 回退调用方后再移除候选。
   不删除正式数据，不清空授权或重建库。

## 5. 离线复跑

从公开 Mind 基线衍生的候选清洁检出，在根目录使用 Python 3.12，
只需已有 pytest/ruff，不需 Memory 仓库、真实宿主、付费 API 或密钥。

```sh
(cd components/demiurge && python -m memory_port.demo)
python -m pytest -q -o addopts= components/demiurge/tests/test_memory_port*.py
python -m pytest -q -o addopts= components/demiurge/tests
ruff check components
git diff --check
```

新增定向测试及独立反例覆盖六来源、首轮和追加、回查、旧 scope、字符/条数预算、敏感过滤、
重复引用、缺失库与异常、并发隔离，并对照旧函数的输出投影、版本字段和排序；候选统一消费者
演示不需要网络。所有调用均在合成数据上完成。
实际运行结果见第 7 节。

## 6. 已知限制与审查重点

- 授权是已配置的显式记录 ID 与可信 owner；端口不会自动发现新资料，不承担跨进程授权撤销、全局政策
  版本或跨调用一致性。之后宿主核对新授权范围并重新绑定；不得继续使用撤销前对象。
- 相关 ref 由旧函数的真实授权映射产生，不证实对应的内容曾交付、更不等价于答案引用许可；
  实际引用校验、结论语义和人审留在消费者/治理边界。
- 与 Memory 当前 SQLite 表的兼容由薄适配依赖原函数，未来其他后端须满足同契约、保留源真值
  和版本含义，并通过独立合成反例、再经真实宿主验收。旧兼容副本仍在 Memory 中，应固定组件 SHA
  并在独立 Memory 集成分支验证，避免双版本 thinker 同进程。
- 只读 SQLite 能避免业务库写入，但文件系统访问、外部备份、宿主路径真实性、老授权撤回和
  运行时并发行为仍需真实隔离环境测试；不得把本轮合成通过表示为生产 GO。

- **独立反例发现的接线差异：**使用真实临时 SQLite，首次已读 5 条、余 37 字符，有未尝试的授权原文锚点。
  后续关键词命中一条原始引文（37 字符），脱敏后为 46 字符，故不能交付；旧 Retrieval 记录 matched=1、added=0、
  no_new_evidence 并结束检索。若直接用过滤后的 list 替换 found，会记录 matched=0、added=0、
  keyword_miss_recovery_available 并错误开放额外锚点回查。这个反例由独立验收方先于补充接口复现；
  现接口以同一读事务的 `matched` 和 `rows` 区分该情况与真正零命中。此单不修改 Retrieval，
  接线阶段必须复验上述完整控制流以及唤醒指纹、最终作答。
- 只有已知非法输入/已识别的非法材料/实际存储异常才给出对应错误；没有实际 SQL 的快路径不能证明库健康。
  原 snapshot 对超长或 NULL 证据抛错，现代 query 则可能过滤；空结果不能转成断言不存在或材料已失效。
  后续保留异常失败而非降级为空，并在宿主侧控制路径与数据库实例身份；相同绝对路径换成另一普通文件不在本接口防护范围。

## 7. 独立验收回执

测试在隔离云端目录运行，仅临时合成 SQLite 和纯内存 fixture，Python 3.12.16、pytest 9.0.2、ruff 0.17.6。
实现与验收在不同工作目录完成，集成仅复制允许目录中的文件。以下是本地最终代码树实测（远端清洁检出复跑记录见 PR）：

| 验证 | 基线 / 候选结果 | 失败 | 跳过 |
| --- | --- | ---: | ---: |
| 原德谬歌组件 `python -B -m pytest -q`（cwd=`components/demiurge`） | 299 passed → 376 passed | 0 | 0 |
| 新契约对照、独立安全（`python -B -m pytest -q tests/test_memory_port*.py`） | 48 + 29 = 77 passed | 0 | 0 |
| 相同定向组 `python -B -O -m pytest -q tests/test_memory_port*.py` | 77 passed；pytest 提示非测试模块 assert 在优化模式忽略 | 0 | 0 |
| 统一消费者 `python -B -m memory_port.demo`（普通及 `-O`） | parity=true，initial=l2:2，followback=event:1，database_unchanged=true | 0 | 0 |
| 根目录 `ruff check components` | All checks passed（基线同样通过） | 0 | 0 |
| `git diff --cached --check` | 无输出，退出 0 | 0 | 0 |

独立验收补充证据：

- 最初安全组 24 passed / 2 failed：`test_empty_is_not_unavailable_and_missing_never_created` 与
  `test_material_invalid_not_labeled_empty`。根因是适配器错误类传入了固定错误字符串，但统一错误类构造应为零参数，实际错误为
  `TypeError: PortError.__init__() takes 1 positional argument but 2 were given`；修复适配器而非放松断言，原 26 项全部通过。
  最初对照组 37 passed / 3 failed；同一错误类型问题一项，另外两项是直接旧 primitive 对未授权锚点返回 false 与
  新接口明确 AccessDenied 的预期差异，按冻结授权边界纠正期望。两轮测试节点仍保留。
- 后续 71/71 首次集成通过后，独立验收方主动复现第 6 节匹配计数反例；补充安全计数接口，再运行 77/77。
  真实查询调用计数证明每次 `query_with_stats` 或 `query` 只调用原 query 一次，替身零 SQLite 调用；
  删除 fixture 库且禁止 `sqlite3.connect` 后，同一消费者使用替身仍输出完全相同的材料和回查结果。
- 真实测试连接为 `mode=ro` 且 `query_only=1`，尝试 DELETE 被 SQLite 以 `SQLITE_READONLY` (8) 拒绝；
  读操作前后库文件 SHA256 一致。缺失库未创建，损坏文件未改写；并行读 64 次不混主体或更改文件。
- 所有原组件测试文件不变，无原节点被删；新增 77 项。未运行生产宿主、真实数据、真实模型或跨仓部署验收。

变更清单：本 README、`contracts.py`、`sqlite_port.py`、`synthetic_port.py`、`demo.py`、
`tests/test_memory_port_contract.py`、`tests/test_memory_port_security.py`（后两条位于同级 tests 目录）。
本单的 GO 仅指可以交 GPT 做独立审查和接线准备，不代表集成完成、审批通过或可部署。
