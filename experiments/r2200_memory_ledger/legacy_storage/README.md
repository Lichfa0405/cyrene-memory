# 冻结反例：旧 Reflection 批次归属（存储边界）

基线公开仓 ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6，树 4e60a87cef10c224372f55059d5de3ce030afa3d。只调用原版 `storage.CyreneStorage`，每个用例独立临时合成 SQLite 库，无真实记忆、模型或生产调用。

## 复跑

从仓库副本核对 HEAD 与 baseline.pin，在本目录执行：

```sh
sha256sum -c frozen.sha256
PYTHONPATH=/path/to/ad5d0af-checkout python3 -B test_legacy_batch_identity.py
```

预期基线 10 个测试、7 FAIL、3 PASS、退出码 1。baseline-original.log 为原始输出，非期望通过的测试日志；不能为了全绿而更改这些安全断言。测试文件先计算冻结哈希再执行。

| 反例 | 实际观察 | 安全要求 |
|---|---|---|
| F01 部分重叠 | A=[1,2,3]、B=[3,4,5]；A 提交后，B 仍 claimed 并 committed，共两份提交，原料 3 重复 | 领取时在同一事务重新核对每条未消费、未占用且版本未变，整个过时 manifest 拒绝；可重新构造不重叠新批 |
| F02 旧租约晚到 | 旧批过期被同 hash 新批替换；旧 ID 已不存在，但 commit 返回 true，3 条被标记，新批仍 pending | 事务终点必须核对 Memory 批次、模式代次、租约 fence、状态及逐条归属 |
| F03 领取前替换 | 修改同 ID 内容后，缓存的旧内容仍领取并标记更新后的行 | 领取不得信任缓存，匹配当前权威原料哈希 |
| F04 领取后替换 | 领取后同 ID 内容变化，仍 accepted，替换文本被标记 | 提交同事务重读每条当前版本/内容与归属；任何不符均不写标志 |
| F05 错误 raw_ids | 原批次 [1,2] 却提交 [3,4]，前两条保持未消费，后两条误消费，批次成为 committed | 提交原料只能由 Memory 已存 manifest 决定，返回的 ID 只能用于精确一致性检查 |
| F06 跨主体 | A 批次、B 调用主体与 B IDs，B 被标记，A 批次 committed | 绑定批次持有人、请求授权主体、原料持有人；任一不同拒绝 |
| F07 未知批次 | 不存在的批次 ID 仍返回 true，原料被标记，无相应提交记录 | 不存在、过期、取消、终止批次拒绝；已提交的重试只能读取同一事务回执 |

正控：C01 正常批次可提交且同 hash 再次领取 duplicate；C02 混合另一主体 raw_id 时行数不符回滚；C03 同主体已有 pending 时另一批 busy。说明旧有 guard 并非完全失效，而是仅对批次整体状态、给定 owner 与影响行数生效，不能约束逐条归属和 fence。

F03/F04 的直接 SQL 是用于模拟权威原料在缓存窗口中被替换，不宣称生产存在同一写入口；F05/F06/F07 是直接存储接口边界反例，不宣称当前模型可直接构造这些参数。F02 新建 CyreneStorage 代表关闭重开连接后的持久状态观察，不冒充真正进程重启；进程恢复由另一独立 runner/原型用例覆盖。真实频率、宿主调用与 #25 作业链均未验证。

## 设计接点

以 Memory 已授权连接读取 `raw_logs.id`、owner、role、content、created_at，实际 source type 为 raw_logs。不可用 `event_stream.id` 替代；交叉引用须另有权威关系。持久占用键建议至少包含数据库身份、owner、source kind、raw ID；版本/内容 hash 另作一致性验证，不以 hash 改变就创建新的可消费原料。模式代次由 Memory 独占推进，不提供旧路径隐式回退。提交先验证批次、owner、epoch、lease、manifest 和实际原料版本，再在同一事务写入批准效应、逐条消费、唯一回执；提交 ACK 丢失只查询回执。该目录不实现或更改业务代码。
