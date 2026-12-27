# R2.2-00：旧反思执行器冻结反例

基线 `ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6`。测试使用旧版 `CyreneMemoryPlugin._run_reflection` 的实际函数和真实 `CyreneStorage`，仅替换模型传输、向量任务与日志输出；不存在真模型调用。每个场景独立临时库，所有源记录为合成文本，退出清理。反例没有修改原实现，也没有接入 #25。

## 复跑

在具有该提交干净检出的环境中：

```sh
python -B repro_legacy_runner.py --repo /path/to/clean/checkout/ad5d0af
```

脚本复用基线仓库 `tests/acceptance/stage3_acceptance.py` 提供的最小 AstrBot import 桩；执行环境使用 Python 3.12.16 及已有项目测试依赖。要求精确 HEAD，测试不依赖 assert 语句（不因 -O 去除断言）。退出 0 表示旧行为成功复现，**不是旧代码通过正确性验收**。`frozen-legacy-runner.log` 为原始标准输出与错误输出合并；每个用例打印 DB 查询结果及 runner 原始日志。复跑应给出 4 项缺陷与 3 项控制相同结果。

| 用例 | 旧版观测 | 新原型/以后接线时的硬约束 |
|---|---|---|
| F_INVALID_NONEMPTY | 非空字符串无 JSON，2 条 raw 标记，批次 committed，0 事实写入 | 未通过结构校验，不能标记消费，保留可复验任务 |
| F_WRONG_SCHEMA_OBJECT | JSON 只含 unrelated，仍 committed，0 事实写入 | 缺合法结果字段，拒绝并保留材料 |
| F_INPUT_REPLACED_DURING_MODEL | 模型返回期间实际 SQL 改写 raw 内容，同一个 raw id；仍写旧 L0 事实、标记替换后的内容、批次 committed | 写回事务重验原料 owner/id/version/hash，原料变化即拒绝，不能先写业务事实 |
| F_PARTIAL_WRITE_PROCESS_EXIT_RESTART | 首条 L2 真实提交后子进程 os._exit(73)，批次 pending、raw 未标记；新存储实例读取、注入过期时间后再跑同批，L2 变成 [1,1,2] | 写回 receipt 与所有业务影响、消费状态同事务；旧部分写入无法证实是否完整，停在 HOLD，禁止因过期自动重做 |
| C_INVALID_BRACES | 坏花括号 JSON 解析失败，原料不标记，pending | 继续拒绝 |
| C_EMPTY_TRANSPORT | 空模型返回，原料不标记，pending | 继续拒绝 |
| C_VALID_EMPTY | 完整合法结构、空数组，committed，无事实 | 仅证明旧版结构分流；未来禁止按完成状态推断语义合法或消费，特别是有反转决定的原料 |

输入替换为故意注入的 SQL 修改，不表示线上已有任意人可修改原料的入口；证明旧提交边界缺少回查。部分写入用真正的独立子进程崩溃，不用异常模拟事务回滚。父进程在子进程退出后创建新的真实 `CyreneStorage` 对象，读出持久状态。过期时间通过测试 SQL 精确注入，不等待 600s；无真实物理并发时延结论。embedding 禁用是合法配置，故重复 L2 可确定性出现；即使向量去重成功，merge 仍可能增加 use_count 等副作用，不能替代事务去重。

## 对原型的接口约束

批次 ID 不代表任意 raw ID 的授权；原料清单和内容指纹必须由 Memory 持久化，模式代次、租约身份、源记录检查及写入回执应在真实写边界复核。输出缺少有效结果、旧 lease 晚到、source drift、写入异常均保留未决状态，不把未经批准的无变更结果当作消费凭证。回退只能关闭新入口并收敛活动批次，旧版部分写入需要人工核对，不应重置全部 raw flags 或删旧批次证据。
