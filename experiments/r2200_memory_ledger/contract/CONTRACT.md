# R2.2-00 · Memory 原料归属与事务契约

## 边界与版本

- 只针对公开仓 main `ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6`，阅读 #25 `6147d75a2b7e83d48aede68c41b44766edf0495d` 的实验说明（文件 blob `ed1d10cf86e0ffc14ac665044f80431a5877559b`）。本说明是原型契约，不声称实际部署已具备该契约。
- 00 只做合成库反例和独立最小原型。不变更业务代码，不连接实际作业、模型、生产。#25 明确不读 raw_logs、不标已消费；同 thinker.db 的批次/事件占位不是 Memory 原料归属；配置互斥只对本实例有效。

## 从旧代码出发

| 路径（固定基线） | 现状与风险 |
|---|---|
| storage.py 195–215，435–450，695–704 | raw_logs 独立自增 id，user_id、role、content、created/expires_at、is_reflected；event_stream 又有独立自增 id 和 session/ref 等。领取原料只选未标记行的 id/role/content，不携带可靠项目、会话或事件映射。 |
| storage.py 708–773 | claim 基于调用方传入的缓存行，计算整批哈希；仅同 owner 单批 pending/writing，已提交整批哈希去重。不同内容集合即另一个哈希，部分重叠的原料可再次领；没有逐条校验当前 DB 行或已消费标志。过期即 failed，同哈希用 INSERT OR REPLACE 更换旧批次 ID。 |
| storage.py 775–815 | 状态更新仅按 batch_id；提交 raw_ids + user_id 与批次提交在一个事务内，却不校验 batch 是否存在、对应 owner/manifest、租约、当前状态或批次更新行数。旧租约晚到、错误 raw_ids 及输入漂移必须拒绝。 |
| main.py 1770–2013 | 旧 runner 的 L0/L1/L2 写入分别提交，最后才调用 commit_reflection；没有 batch_id 时直接 mark_l1_reflected。非空字符串无 JSON 匹配仍执行标记；解析异常可能已有前缀事实写入。故 pending/failed 不代表零副作用。 |
| storage.py 497–558 | 原料归档先选缓存行，创建 ZIP，后事务按 id/owner 删除；旧代码不认识尚未处理完的占位。迟到归档可以删除活动原料。 |

## Source / identity / mode

1. 归属键为稳定业务库实例标识 + 可信 owner + **raw_logs.id**（源种类固定 raw）。唯一键不包含批次、哈希、模式代次或 worker，否则切代可重复消费同一行；多实例/克隆副本必须有明确不同身份，复制旧库不得暗自重新成为唯一写入权威。
2. 记录不可变 manifest：每个原料的 raw_id、owner、role、原始内容摘要、created_at（若有可靠 revision 则同时绑定）；明确版本及授权或信任来源。使用无歧义 canonical 序列化、排序、拒绝重复 ID。源变更/删除/换主后必须拒绝提交，不允许自动把旧行解释成新行。对于现存历史没有可靠会话、项目归属，归属 UNKNOWN/HOLD，不根据文本推断。event:123、raw:123 是不同身份；实际 ingress 原始可信映射尚未建立，00 不设计靠碰撞数字/相等文本/近似时间的转换。
3. Memory 持有独立 mode 控制行 `off | legacy | thinker_review`、持久单调 epoch 及可选授权/配置指纹。原型默认 off，非原型宿主将来需要保留既有默认但必须显式迁移。任何模式/授权变化要在同一业务库事务中升代，旧 epoch/worker 无权继续；不允许自动把失败批次从一个 engine 转交给另一个。思考库是档案、不是消费权威。
4. 仅可信宿主（非模型）发起 claim，提供不可变意图、owner、source manifest。所有检查与 per-item INSERT/UPDATE 在 BEGIN IMMEDIATE 内；同一批任意一条不符即整体拒绝，不静默截掉重叠项。结果提交时重新检查实际原料及其版本、所有逐条占位、模式/epoch、授权、批次状态、租约 token/代次/期限。禁止在 SQLite 写锁期间调用模型、网络、压缩或异步向量服务；读取后到实际写入之间的变化只由最终事务检查解决。
5. lease 采用同一个事务时间快照，迟到旧 worker 即使拿到有效模型结果也无权改变原料或状态；重试尝试不能制造第二消费权。若旧模型已派发但是否生效不明，保留 HOLD。网络 lease 不提供外部模型恰好一次执行的承诺。原型冷启动应当能重读状态并拒绝陈旧 token。

## 最小数据结构与事务

以下为逻辑契约，字段名可与原型不同，均应使用合成 SQLite。

| 表/对象 | 最少内容 | 约束 |
|---|---|---|
| reflection_control | owner/db_instance, mode, epoch | 每 owner+实例只有一份权威 |
| reflection_work | batch_id, owner, stable request_id, mode, epoch, manifest digest, token/generation, lease_until, state, error | PRIMARY KEY batch，UNIQUE owner/request；相同请求不同内容冲突，历史保留 |
| reflection_source_items | db_instance, owner, raw_id, immutable observed tuple/hash, batch_id, state | 唯一原料键；最终 consumed 不释放；仅确定未产生副作用且明确放弃时可重新领取 |
| reflection_apply_receipt | decision/request ID, batch, owner, epoch, manifest digest, effect digest, terminal status | 一次决定一个收据，重放匹配才能返回原收据；不同 payload 不重放 |

- 原子 apply 包含：校验可信审批/输入/回执绑定 → 精确覆盖检查（返回列表只能与已核实 manifest 完整一致，不能直接用任意模型返回的 raw_ids 更新数据库）→ 写合成效果 → 更新原料标记及占位状态 → 持久终态和收据。使用同一 SQLite 连接与事务；每一步校验实际影响行数。任何异常回滚全部。实际生产若需变更已有目标事实须另加 CAS 或单调修订号及独立语义批准，00 不实现。
- 事务内 failpoint 可插在第一条效果写入后、raw 标记后或收据前。强制进程终止再用新连接/新进程检查所有写入都不存在，或全部存在且收据一致（已提交 ACK 丢失情况）。收据只证明 transactional commit，不能证明模型结论正确。已有分离事务旧写入无法依赖此收据补造历史。
- 模型返回无效 JSON、非法类别/字段、错 manifest、材料未完整读取、缺少证据、未知/取消/超时时：不得标记任何 raw consumed。严格区分合法结构化空提炼与无效输出，合法 no_change 也仅在 Memory 明确审查覆盖与适用性后才可决策处理；00 不建立语义批准机制。
- 向量索引、ZIP 等外部效果若以后接入，另设事务内 outbox、稳定 effect ID 和可重试修复，绝不能因异步索引失败盲目重放业务效果。原料归档删除必须在最终 DELETE transaction 再检查 pin/占位及版本；00 不改真实归档链。

## 恢复反例与判定矩阵

| 场景 | 必须冻结的旧行为反例 | 原型期望 / 对照 |
|---|---|---|
| 两批部分重叠 | 旧 A 先 claim/commit，缓存 B 与 A 重叠，整体哈希不同仍领取 | 重叠请求完整拒绝；不相交有效请求可成功；两个连接或两个进程竞争时仅一个取得同一原料 |
| 旧租约晚到 | A 过期，B 同哈希替换 A 后 A 仍能标记 | A commit/状态更新皆拒；B 占位及状态不受影响；合法 B 仍可完成 |
| 输入替换 | claim 后改内容/role 或删除再替换；旧 commit 未检查实际内容 | 正常未改的正控成功；发生漂移拒绝且不写效果/标记/收据 |
| 返回错误 raw_ids | 正确批次拿另一个真实 raw_id 或重复/缺少 ID | 逐条精确对比，禁止任意 ID；event id 数字相同也不能冒充原料 |
| 无效输出 | 非空文字无 JSON 对象仍标记 | 无效/未知/缺证据不消费；独立合法输出证明不一律拒绝 |
| 部分写入重启 | 旧先成功写 L0，再解析或写 L2 失败，raw 未标记；重启可重提 | 原型同事务效果回滚；旧历史 partial/unknown 原料不得自动重提。用不同进程重开合成库查看状态和效果 |
| 事务提交后 ACK 丢失 | 旧批次状态也不构成效果唯一收据 | 重开查询同一 receipt；完全相同 decision/request 只返回原结果；改内容拒绝，效果仍一次 |
| 模式/授权变化 | 旧 runner 本地配置不足以阻止另一实例写 | 持久 epoch 失效旧 token；新 claim 只允许当前 mode；无自动跨代续写 |
| 再交付 | 已消费材料重复领取或新的批次 ID 绕过去重 | durable consumed 逐条拒绝；不靠内存缓存 |
| 历史脏状态 | 现存 committed/failed/pending 缺完整审计 | 已反思记 legacy_consumed_unverified，旧未明状态记 legacy_unknown/HOLD；不伪造 receipt，不自动补消费 |

## 兼容与回退（后续接线前提）

实际业务库采用 WAL，schema_version 2。须采用新增表而非重建旧表，保留 old flags、reflection_batches 和旧归档。旧版本不认识新表并不意味着拒写；**不能据此宣称向后兼容或安全支持两套 runner 同时运行**。历史 committed 仅当旧 raw flag 确认已标记才归入 legacy_consumed_unverified，矛盾则 HOLD；pending/writing/failed 可能已有副作用，不按超时自动释放。历史未标记也不证明无副作用。旧无归属、原料已删除或不齐全必须保留未明。

演练顺序（仅合成副本）：
1. 记录实例、版本、表/行数、原料与业务效果摘要；关闭原型写入口并停止领取。
2. 等明确终态；在途/不明请求标 HOLD，不用等待时间替代确认；同事务 mode=off 并升 epoch，重启检查旧 token 无权继续。
3. 审查 receipt、原料标志和效果一致性；保留收据、旧记录、失败回执。原型实验文件可直接撤除，不碰原库。
4. 回切 legacy 前必须证明所有旧实例/直写旁路及归档 DELETE 已纳入同一个 Memory gate；否则仅 off。恢复早期旧二进制必须停所有新旧 writer，恢复审验一致的完整副本并隔绝新分叉，不能在当前库删新表来忽略账本。任何恢复中新增对话/采纳的正式记忆要另行批准迁移或对账。不得把仍然运行的生产库哈希变动当作只读证明，也不暂停生产以证明原型。
5. 原型不含真正 host 模式约束、可信 raw/event 映射、授权撤销、历史盘点、模型真实性与正式写回；这些都是后续接线门槛，不在此轮。

## 为未来 02 / 01 集成保留的独立控制（本轮不执行）

同一结构化合法 `no_change` 替身响应，同时用于 A: 未变化重复材料；B: 同材料外加明确同项目最新反转。#25 结构解析可能两者 completed，这不是 00 bug。真实语义以独立冻结答案审查：A 是真正负控；B 不得仅因 job 完成而 durably consumed 或从复核待办消失。保留原始已读材料、实际输出与评估回执。该控制补充“真实引文支持错误结论”的漏提炼反例。00 不接入 #25、不加入关键词语义分类器，后续独立验收前必须重新核对当时 head 和现有矩阵。
