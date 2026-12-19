# 从聊天窗口到 SQLite：谁收请求，谁真正写入？

**公开插件的旧任务工具仍直接写库。** [Memory #12](https://github.com/Lichfa0405/cyrene-memory/pull/12) 里的同名拒写处理器只在实验服务里。这两条路共用工具名，但插件没有把请求转给实验服务。真实 ChatUI、QQ、宿主和独立服务之间的连线仍待核实；**不能据此开放试点写入或共享**。

静态基线：[`d09603c5e50df05321a12b9efb05b4f9957f8330`](https://github.com/Lichfa0405/cyrene-memory/tree/d09603c5e50df05321a12b9efb05b4f9957f8330)，树 `7960cd14d5d38cff11074f907bb7333d82c55757`。下文行号只指这个提交。核对了该树的入口、注册、调用点和 SQL；未运行旧工具，未连接宿主或读取真实数据。新增的 `wiring/` 是离线候选，不是该提交的生产接线。

## 1. 三条不同的路

```mermaid
flowchart TD
  C["真实 ChatUI 私聊"] -.-> H["AstrBot 适配器与工具分发：版本、身份待核"]
  Q["真实 QQ 私聊"] -.-> H
  H -.-> P["公开插件 main.py 中的旧工具"]
  P --> U["cyrene_update_task → CyreneStorage.upsert_task"]
  U --> T[("旧看板 SQLite · tasks")]
  W["插件管理页 AstrBotPluginPage"] --> G["page/tasks 与 page/stats · GET"]
  G --> T
  H -.-> S["若实际部署了桥或独立服务：进程、协议、写库者均待核"]
  subgraph LAB["离线实验，未与上方宿主接通"]
    B["旧看板分段桥 #8"] --> V["update_task_if_current"]
    V --> O[("临时看板 · tasks")]
    A["模拟 ChatUI 主人窗口"] --> D["WriteService.dispatch"]
    D --> R["绑定有效的旧工具名 → deny_legacy → denied"]
    D --> F["复核后提交 → Store.patch"]
    F --> X[("临时项目库 · state_versions")]
    A --> J["Gateway：主人预览、确认或撤销"]
    J --> E[("临时项目库 · share_events")]
    QQ["指定的模拟 QQ 私聊"] --> K["Gateway：交付前再核验"]
    K --> E
    K --> Y["仅返回 progress，或拒绝"]
  end
```

实线表示源码中的调用或查询关系，虚线表示需要隔离宿主证据。此树未见项目工具的 AstrBot 注册、独立项目服务的启动入口或套接字实现，不能由此断言线上没有独立服务。`state_versions` 与 `share_events` 是同一项目库的不同表；#12 的分组演练分别创建临时文件。上方管理页是插件后台，不是项目 ChatUI。下方旧看板桥也不是已在运行的网络桥。

## 2. 可复核的代码证据

表中 `P/` 代表 `experiments/project_memory_plan/`；其余路径均从仓库根起算。

| 边界 | 能确认的事实 | 证据 |
|---|---|---|
| 插件加载 | `astrbot_plugin_cyrene_memory` 声明 `v2.1.3`；构造函数直接建 `CyreneStorage()`。这不能证明宿主已加载该提交。 | [metadata.yaml:1–5](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/metadata.yaml#L1-L5)、[main.py:25–61](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L25-L61) |
| 旧工具与写者 | `@filter.llm_tool` 注册 `cyrene_update_task(title, summary, status="active")`。插件从事件取非空 `get_sender_id()`，直接调用存储；函数内没有项目、私聊、会话代次或原修订校验。成功后才记日志和回显。 | [main.py:1749–1770](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L1749-L1770) |
| 旧库事务 | `BEGIN IMMEDIATE` 后按 `user_id + title` 取首个非 `done` 行；匹配则按行 ID 和用户整段替换摘要、状态、时间，否则插入。`archived` 未被排除。锁只能串行化写入，不能证明写者看过最新版本。 | [storage.py:160–171](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/storage.py#L160-L171)、[755–773](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/storage.py#L755-L773) |
| 旧库位置 | 优先级：显式路径 → `CYRENE_DB` → `StarTools.get_data_dir` 下的 `cyrene_memory.db` → 旧默认路径。构造时会建目录和初始化库；代码结构版本 `2`，连接尝试启用 WAL。不能先启动插件再核库。 | [storage.py:15–56](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/storage.py#L15-L56)、[205–225](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/storage.py#L205-L225) |
| #8 看板桥 | `TrustedActor(namespace, account)` 组成看板用户键；`review_task_state → review_task` 在同一读事务选唯一开放项、取快照；`patch_task_state → write_reviewed_task → update_task_if_current` 在写锁内比较哈希修订，匹配才更新。直接调用低层仍可整段换摘要。插件旧工具没有调用此桥。 | [experiments/task_state_bridge.py:16–90](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/task_state_bridge.py#L16-L90)、[task_writeback.py:27–73](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/task_writeback.py#L27-L73)、[storage.py:792–852](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/storage.py#L792-L852) |
| 项目身份与绑定 | 假定宿主已核定平台、实例、工作区、机器人、主体、私聊、会话及代次；模拟端签发进程内句柄。`ChatUI.create` 生成项目 ID；`bind` 显式选项目，改名只改显示名。当前有效绑定取该会话最新事件。 | [P/binding/adapter.py:24–100](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/binding/adapter.py#L24-L100)、[P/schema/project_store.py:28–84](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.py#L28-L84)、[174–251](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.py#L174-L251) |
| #12 项目工具 | `WriteService.dispatch` 默认关闭新工具。`cyrene_review_project` 保存原快照，签发一次性凭据；`cyrene_patch_project` 核对同窗口凭据、项目、原修订和字段。绑定有效的 `cyrene_update_task` 无论新开关状态，先用只读事务核验绑定，再返回 `deny_legacy → denied`，不转交旧存储。失效句柄、未绑定、工具缺失不算拒写证据。 | [P/writeback/service.py:18–86](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/writeback/service.py#L18-L86)、[88–136](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/writeback/service.py#L88-L136) |
| 项目写事务 | `Store.patch` 以 `BEGIN IMMEDIATE` 重读归属、绑定与版本，再比原快照。有效变化只追加一版，记 `writer_binding_id`；省略保留，显式 `None` 清该字段。旧稿冲突可能进入一次写事务检查，但没有业务变更；拒绝旧工具则不请求写事务。 | [P/schema/project_store.py:159–172](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.py#L159-L172)、[293–363](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.py#L293-L363)、[P/writeback/drill.py:155–182](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/writeback/drill.py#L155-L182) |
| QQ 交付 | `Gateway` 默认关闭。主人预览指定端点的独立短句；确认发布或有效撤销时才追加 `share_events`。`read / cached / finish` 都重验当前授权、期限和最新发布；`_deliver_shared` 用写锁与撤销排序，只在进程内构造结果，并不改私稿。重启不继承授权。 | [P/sharing/gateway.py:58–159](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/sharing/gateway.py#L58-L159)、[161–250](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/sharing/gateway.py#L161-L250)、[P/schema/project_store.py:490–536](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.py#L490-L536) |

**编号不能互换。** 旧看板用库内整数 `tasks.id`，条件写的修订是主体与快照的哈希。项目试点用 `(owner_namespace, owner_account, project_id)` 唯一定位项目，库内 `project_key` 关联绑定和版本，`(project_key, revision)` 标识一版，修订为整数。试点的进度、阻塞、下一步、截止日（`progress / blocker / next_step / deadline`）属于项目；没有另外定义数字任务 ID，不能凭标题把旧任务自动并入。[项目表结构](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.sql#L1-L75) （`user_version=1`）中没有 `tasks`；[03 演练的同名旧任务](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/writeback/drill.py#L35-L64) 是另加的合成对照，不代表真实旧库已隔离。

## 3. 不能只盯写入函数

- **提示和预览。** [main.py:233–256](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L233-L256) 在启用的私聊中按发送者拼接上下文。[646–680](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L646-L680) 仍提示调用旧任务工具，并取最多三条活动或暂停任务。[预览命令](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L1076-L1085) 也会组装记忆块。关闭自动注入不等于撤销工具或关闭预览。
- **后台页面。** [dashboard:79–109](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/pages/dashboard/index.html#L79-L109)、[219–232](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/pages/dashboard/index.html#L219-L232) 经 `window.AstrBotPluginPage.apiGet` 请求 `page/tasks` 和 `page/stats`。[page_api.py:23–74](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/page_api.py#L23-L74) 定义的路由由插件在宿主支持时注册到 `/astrbot_plugin_cyrene_memory/page` 下；主体取 `page_api.owner_user_id`、顶层配置或默认值。[列表](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/page_api.py#L174-L175) 读该主体全部任务，[统计](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/page_api.py#L115-L129) 统计所有非 `done` 行。未见该页任务 POST，其他记忆层有修改接口。页面配置不能证明访问者是项目主人。
- **二次留存。** [工具后钩子](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L1018-L1073) 在条件满足时可将参数片段、结果摘要写入事件流，输出另存 `tool_evidence`；[普通对话](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L887-L957) 还可触发原料、事件、向量、事实和反思。[工作记忆工具](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L1772-L1817)、[检索和回查](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L1657-L1747) 不是项目接口。需单独核对错误日志、历史、缓存及再次注入，不把试点私稿或凭据送入这些路径。
- **旁路与其他库。** [承诺命令](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/main.py#L64-L136) 的授权映射和 [Core 运行时](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/commitment_entry.py#L67-L82) 不保护任务工具；[LivingMemory](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/data_reader.py#L22-L29) 还有独立来源。`backfill*.py`、`rebuild_vectors.py` 等维护代码会直接访问 SQLite，不能因此认定它们就是项目写者。`Store.patch / grant / shared_card / read_shared` 是底层接口，不能直接暴露给模型或 QQ；[内部卡片](https://github.com/Lichfa0405/cyrene-memory/blob/d09603c5e50df05321a12b9efb05b4f9957f8330/experiments/project_memory_plan/schema/project_store.py#L538-L565) 含额外元数据。

## 4. 隔离宿主待核表（本轮未执行）

仅在另行批准的隔离实例用合成账号和空白临时库核对。所有行目前均为**未取证**。同一合成请求用相同的关联代号跨层核对；回执只留代号、版本、布尔结论、计数和结果，不附原文、密钥、真实账号、地址、绝对路径或凭据。

| 核对点 | 要回答的问题 | 足以区分实际路径的证据 |
|---|---|---|
| ChatUI A/B 与 QQ | 前端、平台适配器、AstrBot 的版本和实例分别是什么？谁验证登录、私聊、真实发言人、会话和代次？两窗是同一主体的不同会话吗？QQ 是单独指定的接收端吗？ | 各入口的构建号、适配器名、宿主事件字段来源及脱敏对应表；同号异平台、其他窗口、群聊、定时唤醒和失效身份均不能取得项目权限。 |
| 插件与注册表 | 哪个进程实际加载了哪份 `main.py / storage.py`？工具名、别名、参数、回调归属和提示词是什么？重载后是否残留旧实例？ | 进程实例代号、启动代次、插件版本与文件摘要；运行时注册表及请求命中的处理器。不能用版本字符串、页面截图或模型回答代替。 |
| 进程与套接字 | 是进程内调用，还是桥转独立服务？谁是客户端、谁监听、谁做身份复核、谁写库？ | 同进程：登记调用者和存储所在进程一致，套接字记“不适用”。跨进程：核对桥与服务启动入口、版本、协议、端点代号、监听者和连接对端的进程代号、双方同请求回执；无服务端证据不得填“已接通”。 |
| 接口边界 | 身份、绑定和原快照从哪来？若经 JSON 或跨进程，谁保管复核凭据，何时让它失效？ | 服务端核验记录；禁用模型自报身份，原始 JSON 在构造字典前拒绝重复键，换窗、换绑、重启均不接受旧凭据。#12 的 `object()` 身份比较不是网络协议。 |
| 库与写者 | 哪个进程实际打开了普通库、试点库？是否另有旧进程、脚本、定时任务或直连写者？ | 启动前核路径来源、环境覆盖、挂载及文件身份；启动后按打开文件与进程复核，记录库代号、结构版本、文件身份一致性、WAL 及写者集合。普通库与项目库不能同文件或指向生产；来源不明就停。 |
| 持久化与恢复 | 新旧请求各到哪里终止？撤销、服务故障和重启后谁仍能交付？ | 分组核对 B 唯一新增版本及写者、A 旧稿冲突无变更、绑定有效的旧名在拒绝处理器终止且零写事务。独立观察两库、历史和旁路标记；重启后核同库、同项目、保留字段，旧授权和待发结果均不复活。 |

**停止条件：** 任一环节无法归属、发现未知写者、库未隔离或撤销后仍能返回内容，保持试点写入和共享关闭，保留脱敏证据。不要把异常回退为旧标题写，也不要以真库试写补证。
