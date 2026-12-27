# Cyrene Memory · 记忆存储与 AstrBot 接入

这里维护 Cyrene 的记忆存储、召回注入、工具回执、AstrBot 插件和独立服务宿主。双核心的研发总入口在 [Cyrene Mind](https://github.com/Lichfa0405/cyrene-mind)。

[开发导航与兼容副本](docs/repository-map.md) · [独立服务](STANDALONE.md) · [插件安装](#安装) · [主仓实验任务池](https://github.com/Lichfa0405/cyrene-mind/tree/brief/index)

## 插件与分层记忆

以下为原有插件机制与配置说明。各阶段的增量实现及验收范围见[版本索引](docs/repository-map.md#原版本证据)。

## 为什么会有这个

大多数记忆插件做的是「存—取」：把对话切片、向量化、按相似度捞回来，整块塞进 prompt。

问题是机械。每次注入的都是同一批内容，用不上的信息占着预算，真正相关的反而被挤到后面。
时间久了，记忆变成一个只进不出的仓库，而不是一个会淡忘、会联想的东西。

这个插件想解决三件事：

1. **分层** —— 恒定的事实、正在发生的事、久远的故事，不该用同一种方式存
2. **浮现** —— 该出现什么，由当前话题决定，而不是每轮固定注入
3. **渐沉** —— 久不用就往下掉，但保留在库里，而不是物理删掉

---

## 数据模型

七张表，三个记忆层级加一个原料池。

### L0 · 核心画像 `l0_profile`

存**恒定事实**：身份、偏好、忌讳、环境。

只在明确出现新信息时才写。默认什么都不写 —— 写进一条假的，比漏掉十条真的糟糕。

实际内容长这样：

```
[identity]   身份背景     = 正在经历早八的大学生
[preference] 输出格式偏好 = 信息量大的内容一律渲成图片发送
[environment] dsh_web地址  = https://100.64.0.1（Caddy 自签）
```

### L1 · 工作记忆 `l1_working`

存**正在做的事**：过程性事实、临时结论、当前卡点。

条目有寿命。七天内没更新、且跌出最近 50 条的，会被切片压缩成 zip 归档，从主表移走 —— 不是删除，是降级。

### L2 · 长期事件 `l2_events`

存**带情绪的故事**：这个人身上发生过什么，他当时是什么心情。

这一层最难写好。判据是：把这句话讲给朋友听，像不像在说一个人？

```
好  跑满 41 次还去操场 —— 把任务过成了习惯
好  早八第一节全程划水，第二节才听明白，课后说要改作息
差  用户提出了重启前任务管理习惯      ← 动作转述
差  考虑调整作息                    ← 空洞，等于没写
```

被反复引用的事件，`importance` 会累积上升。

### 原料池 `raw_logs`

原始对话，七天过期。是反思器的输入，不是给人看的。

### 辅助表

- `tasks` —— 长线任务看板
- `relationship_state` —— 关系阶段与近期氛围
- `embeddings` —— 向量，按 `record_type` 区分归属层

---

## 注入机制

预算默认 3500 字符，按层切分：

| 层 | 配额 | 策略 |
| --- | --- | --- |
| 骨架层 | 10% | `identity` 类 L0 常驻，不参与排序 |
| 浮现层 | 38% | 其余 L0 + L1 + L2，按相关度排序后填充 |
| 剩余 | 52% | 留给对话本身 |

注入挂在 `@filter.on_llm_request` 上，拼在 `req.prompt` 前缀而不是 `system_prompt` —— 保护 system prompt 的缓存命中。

---

## 渐淡

排序分数是相关度和新鲜度的乘积：

```
score = 相关度 × (0.30 + 0.70 × 0.5 ^ (天数 / 半衰期))
```

那个 0.30 是刻意的地板。再久不用的东西也只是沉到后面，不会被剔除。

这就是「渐淡」和「过期删除」的区别 —— 人的记忆不会因为十年没想起来就消失，它只是变得很难被想起。

---

## 反思器

`raw_logs` 攒够 15 条未反思原料时，后台起一轮反思。

**prompt 的骨架**：

- 最重要的一条：默认什么都不写，绝大多数对话都该返回空数组
- 判断三问：一年后还成立吗？说的是这个人还是这件事？跟当前话题无关时它还有用吗？
- 口语检查：把写出来的句子当成朋友转述给他听，会不自然吗？
- 四条禁令：空洞概括 / 动作转述 / 一次性事件 / 你自己干的活

**上限**：L0 最多 2 条，L2 最多 3 条，都默认 0 条。

反思模型可配主备两个，失败自动重试。

---

## 语义去重

L2 写入前先查重，阈值 0.80：

1. 与库里既有条目比对
2. 与本批已接受的条目比对（它们还没入库，查不到）

命中就合并 —— 保留原条目，把新的 `importance` 叠加上去。

---

## cron 唤醒过滤

定时任务唤醒会往会话里注入一大段指令文本。如果让它进 `raw_logs`，反思器会把「请用 send_message_to_user 汇报」提炼成「用户提出了汇报习惯」这类垃圾。

两道拦截：

1. **按来源判断**（主）—— `platform_meta.name == "cron"`，或 `_extras` 里带 `cron_job`
2. **按关键词兜底**（辅）—— 正文含 `[CronJob]`、`【重要】结论必须` 等标记

来源判断是后加的，因为关键词会失效 —— 注入正文的前缀有时会被剥掉。

---

## 工具接口

给模型主动写入用的四件套：

| 工具 | 用途 |
| --- | --- |
| `cyrene_record_event` | 记一件有情绪的事（L2） |
| `cyrene_update_profile` | 更新恒定事实（L0），单条 40 字以内 |
| `cyrene_update_working_memory` | 更新当前工作状态（L1），支持 `old_key` 覆盖纠错 |
| `cyrene_update_task` | 建/更新长线任务看板 |

---

## 命令

| 命令 | 说明 |
| --- | --- |
| `cyrene_status` | 三层条目数概览 |
| `cyrene_recall <关键词>` | 手动检索 |
| `cyrene_remember <内容>` | 手动记一条 L2 |
| `cyrene_profile` | 查看 L0 全量 |
| `cyrene_inject_preview` | 预览本轮会注入什么 |
| `cyrene_l0_clear` / `cyrene_l1_clear` / `cyrene_l2_clear` | 清层级 |
| `cyrene_webui` | WebUI 面板 |

调试时最有用的是 `cyrene_inject_preview` —— 能直接看到这一轮到底喂了什么进去。

---

## 配置

```json
{
  "memory_injection": { "enabled": true, "max_chars": 3500 },
  "reflection": {
    "enabled": true,
    "trigger_count": 15,
    "primary_provider_id": "zhipu/glm-4.7-flash",
    "fallback_provider_id": "deepseek/deepseek-flash",
    "max_retries": 1
  },
  "embedding": {
    "enabled": true,
    "api_url": "http://127.0.0.1:11434/api/embed",
    "model_name": "qwen3-embedding:0.6b"
  }
}
```

`trigger_count` 是最需要调的旋钮。太小，原料不够，反思器会凑废话；太大，信息压太久才落库。15 是当前的经验值。

### 本地模式与数据库位置

默认 `remote_memory.enabled = false`，插件使用本地 SQLite 记忆库，不需要额外部署程序，也不需要手动建库：

- 主记忆库自动创建在 AstrBot 数据目录下的 `plugin_data/astrbot_plugin_cyrene_memory/cyrene_memory.db`，由 `StarTools.get_data_dir("astrbot_plugin_cyrene_memory")` 解析；不同部署的数据目录以各自的 AstrBot 配置为准。
- 同目录下的 `archives/`、`tool_evidence/` 等数据也属于插件数据；迁移或备份时直接备份整个 `astrbot_plugin_cyrene_memory` 数据目录。
- 主库路径不是配置项；普通安装不需要修改任何数据库路径。

下面两个库是可选的，需要时才配置：

- `livingmemory_compat.db_path`：只读兼容 LivingMemory 的数据库路径。只有已安装 LivingMemory 并希望读取其历史数据时才需要；默认值只是作者环境的示例路径，请改成自己 AstrBot 数据目录下的 `plugin_data/astrbot_plugin_livingmemory/livingmemory.db`。没有该库或不需要兼容时，把 `livingmemory_compat.enabled` 设为 `false`。
- `core_shadow_db`：Core 影子与授权私聊 Core 回忆试点使用的 Core 库路径。两个功能默认都关闭（`core_shadow_enable`、`core_recall_pilot_enable` 均为 `false`），只有启用时才需要填写；请指向隔离副本或已验证只读的 Core 库，不要直接指向正式库。旧配置里的 `commitment_db`、`commitment_subject_map` 仍可读取，新配置建议使用 `core_shadow_db`、`core_shadow_subject_map`。

如果开启 `remote_memory.enabled = true`，插件不再打开本地库，记忆读写与面板全部转给独立程序（默认 `http://127.0.0.1:8765`）。独立程序用自己的 `--data-dir` 指定数据目录，默认 `.cyrene-local`，其中包含 `cyrene_memory.db`，按需放置 `core.db`、`livingmemory.db` 与 `archives/`；启动、导入旧数据副本和桥接配置见 [STANDALONE.md](STANDALONE.md) 的「启动」「用旧数据副本复核」「让 AstrBot 使用同一套记忆」三节。普通本地模式用户不需要部署独立程序。

---

## 已知问题

诚实记录，免得后来的人重新踩一遍。

**L2 取景仍偏动作转述**（2026-11-20）

L0 已经能稳定写出「这个人是怎么想事的」，但 L2 仍会产出「在任务看板上划掉了 xxx」这种流水账。
prompt 里的口语检查和正反例都写了，模型只遵守了一部分。

样本还太少（两轮），暂时不改，先跑几天看真实分布。下次动手的两个方向：

1. 明写「l0 已写下的偏好，l2 不得复述」
2. 把「在…了」「完成了」「划掉了」这类句式列进禁令

**短句去重阈值偏严**

长文本调出来的 0.80，用在短句上按不响。实测：「考虑调整作息」和「给自己设了 22:30 闹钟」相似度只有 0.621，语义明明一样，机器认不出来。

长句去重是有效的（实测撞到过 0.925 并成功合并），短句这块还没解。

---

## Core 影子旁路（可选）

默认关闭。开启后插件仍走原有召回与回复，只在旁边调用已安装的 `cyrene_mind` 做一次对照，写入脱敏 diff 统计。

配置项：

- `core_shadow_enable`：默认 `false`，长期保持关闭，按需短时开启。
- `core_shadow_db`：指向隔离副本或已验证只读的 Core 库；不要直接把正式库当只读挂载。
- `core_shadow_limit`：每次向 Core 请求的条数，默认 10。
- `core_shadow_subject_map`：显式授权映射 JSON，`{连接实例命名空间: {发送者ID: 主体ID}}`。留空即全部跳过。

授权边界：

- 只给**已有转接**写明确映射。例如 webchat 入口转接到 NapCat 指定 QQ 私聊时，如果业务上确认两边共享同一个人的记忆，才为该入口/投递命名空间与发送者建一条映射。
- `host_namespace` 是事件入口的连接实例命名空间，`session_id` 是本次投递会话；两者只用于溯源，不参与自动合并。
- 不要因为号码相同就自动合并其他直接 QQ 或网页账号；它们必须各自通过可信身份验证后再单独映射。

换包与兼容性：

- 替换 `cyrene_mind` 版本后，请重启 AstrBot 让宿主进程重新导入；插件不会清理全局 `sys.modules`。
- 插件在构造 Runtime 前校验安装来源、版本、wheel 摘要与适配器 API；发现旧模块残留、非验收构件或 API 不兼容时关闭临时资源并跳过 Shadow，旧插件继续正常回复。

## Core 回忆回复接线（Stage 3 pilot，默认关闭）

`core_recall_pilot_enable` 默认 `false`。开启后会尝试用 Core 策略替换**唯一一条**
已明确授权的私聊入口的本轮记忆块；其余事件仍走原有回复链路：

- 群聊、未知身份、缺映射、命名空间缺失 —— 跳过；
- `core_shadow_subject_map` 里不止一条授权入口 —— 跳过（只允许一条）；
- Core 构件、策略源缺失，策略结构不合法、证据为空或调用异常 —— 记账并回退。

策略对象由插件内的真实 provider 调用固定 wheel 的
`cyrene_mind.policy.decide_answer(question, hits, reference_time)` 生成，再把四种
结果映射为插件策略契约；插件只消费这些字段：`decision`（`answer` / `partial` /
`clarify` / `blank`）、`evidence[]`（`evidence_id` / `text` / `source_ref`）、
`missing[]`（`slot` / `options`）、`render`（`clarify` / `blank`）。

- `answer` / `partial`：只使用 `decide_answer` 返回的 `evidence_ids` 对应证据渲染
  回复，并保留 `[source_ref]` 可回查引用；`partial` 额外带上 `must_state` 缺项。
  未选中的召回候选不会进入回复。
- `clarify` / `blank`：在 `on_llm_request` 内直接发出策略文案并 `stop_event()`，
  从源头跳过模型调用；仅当宿主不支持直发时才回退到 `on_llm_response` 覆盖。
- 澄清候选按授权主体 + 命名空间 + 会话隔离保存 120 秒，且仅在直发成功后登记；
  用户回复「第二场」或「第二场，11月5日」时按本轮展示顺序解析，并受控改写成
  「日期 + 原问句」再交给 Core。序号与日期冲突、越界、过期、换主体/会话或切换
  话题都不会误用旧候选；「那场」在插件侧清洗，避免 Core 对象匹配被额外二元组
  拖偏。普通数量（如「我明天有两个会」）不会当作场次选择；同日多场按证据 ID
  绑定，只引用所选场次，取不到所选记录则澄清。澄清文案由插件按保存顺序渲染
  编号和可区分时间，例如「第 1 场：11 月 5 日 09:00；第 2 场：11 月 5 日 16:00」。
  候选过期或没有上下文时，孤立回复「第二场」会提示重述日期或活动名，而不是猜测旧记录。
- 策略实现见 `answer_policy.py`：证据按 ID 去重限流，`partial` 无缺项降级为
  `answer`，`clarify` 缺文案时留白。
- 真实 Core 的召回库沿用 `core_shadow_db`；provider 首次请求才懒加载并校验
  安装来源、版本、wheel 摘要与 `service.recall` / `decide_answer` API，失败即回退。
- 策略源失败写入 `pilot.failures` 的固定原因码（如 `core_artifact_mismatch`、
  `core_api_incompatible`、`FileNotFoundError`），重试保持同一键。

真实构件隔离验收（临时 venv + 固定 wheel，合成查询/临时库；当前固定 wheel
SHA256 `29076c0a635aac0d158bfa48ec147fc666cfc1cd02dc9135c1fad3e19dd38253`，
对应 Core main f364705（#40→#39→#37）：

```bash
# 构件取自 Lichfa0405/Cyrene-Mind main f364705（#40→#39→#37）；摘要不符时脚本会直接失败
sha256sum /path/to/cyrene_mind-0.1.0-py3-none-any.whl
python tests/acceptance/stage3_private_recall_core.py \
  --wheel /path/to/cyrene_mind-0.1.0-py3-none-any.whl \
  --json tests/acceptance/stage3_private_recall_core_result.json
```

历史结果：旧构件
`853110496258a4955f6e71b274da26bcf53777c42471089f74f61a83d3d42959` 的同一
脚本曾 11/11 通过，已按原样存档在
`tests/acceptance/history/stage3_private_recall_core_result_85311049.json`；
它只作历史记录，不再作为当前验收门禁。

回退：把 `core_recall_pilot_enable` 改回 `false` 即恢复原链路；代码层可用
`git revert` 回退本次提交。

---

## 安装

```bash
cd /path/to/astrbot-data/data/plugins
git clone https://github.com/Lichfa0405/cyrene-memory.git
```

依赖本地 embedding 服务（默认 Ollama + `qwen3-embedding:0.6b`）。关掉 embedding 也能跑，会退化成纯关键词召回。

重启 AstrBot 生效。

---

## 文件说明

```
main.py                  插件主体，钩子、注入、反思、工具
storage.py               SQLite 封装，七张表的读写
_ conf_schema.json       配置面板定义
embedding_engine.py      向量服务客户端
backfill_vectors.py      给存量数据补向量
```

---

## 变更记录

见 [CHANGELOG.md](CHANGELOG.md)。

## 许可

MIT
