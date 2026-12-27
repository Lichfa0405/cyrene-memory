# R2.2-00：Memory 消费账本最小原型（仅合成库）

基线：公开 cyrene-memory `ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6`。这个实验与现有 `storage.py`、旧 reflection runner、#25、thinker 作业链均不接线；没有实际模型调用、业务记忆写入、生产配置修改。仅用于复跑授权与事务设计。无需第三方依赖，Python 3.10+、标准库 sqlite3 即可。

## 约束与接口

`Ledger(path)` 使用明确指定的新合成 SQLite；现有文件必须已有实验专用标志才可打开。不得将生产库、真实记忆、其路径或副本传入。标志是防误用护栏，不是操作系统沙箱或生产授权证明。每个实验库持久化随机 database_id。实际原料身份是 (database_id, owner, raw_id)，event_id 只是独立注解，不做任何 ID 映射；整数必须来自可信 Memory raw 记录而非 event 表、模型参数或用户猜测。

| API | 契约 |
|---|---|
| add_raw(owner, raw_id, content, *, version=1, event_id=None, is_reflected=False) | 合成造数。已反思旧原料标记 consumed/legacy_unverified，不自动重放。 |
| replace_raw(owner, raw_id, content, *, version, event_id=None) | 合成替换，必须提高版本，用于复现输入漂移。 |
| switch_mode(owner, mode, expected_epoch) | 默认 off/0；模式 off、legacy、thinker_review；CAS 切换代次，未结束批次和原料持有权转 held；相同模式返回原代次。 |
| observe(owner, raw_ids) | 读事务内返回 advisory manifest/materials。 |
| claim(owner, mode, epoch, request_id, raw_ids, *, now, ttl, expected_manifest=None) | 写事务内重读实际原料，检查授权代次及逐条占用。**若调用方曾先读材料，必须传 expected_manifest**，防止选择与领取之间的变化。每次成功领取直接返回同一锁内的 authoritative manifest/materials，后续分析只能使用这份材料，不可另用早先缓存。同 request_id 同一仍有效的批次可复取同 token；不延长租约。 |
| apply(owner, mode, epoch, request_id, token, raw_ids, proposal, *, now, fail_after_effect=False, reviewed_no_change=False) | 实际原料、完整 manifest、持有权、租约、代次及 token 一致才可提交；快照不得从模型返回的 ID 构造。严格匹配全部原料 ID（重复、空、非正整数、错 ID 拒绝）。经验合成 proposal 为 `{"kind":"experience","value":"synthetic"}`，产生一条合成 effect。合法无变化为 `{"kind":"no_change","reviewed":true}`，**另外必须由可信审核方传 reviewed_no_change=True** 才可消费；仅模型布尔值/作业完成状态不能消费。 |
| quarantine(owner, raw_ids, reason) | 未知旧批次副作用、历史部分写入等隔离 HOLD。不会覆盖已知消费；若原料属于进行中批次，整个批次 HOLD。 |
| snapshot(owner) | 同一读事务返回 control、raw、batches、occupancy、effects、receipts。 |

`LedgerError.code`：overlap（已有占用或已消费）、held（不确定状态或已过期跨批次请求）、stale（本租约已过期/旧 token）、input_changed、wrong_raw_ids、invalid_proposal、mode_epoch、not_found、request_conflict、invalid_input、not_prototype。实际 SQLite 错误不吞掉、不当作成功。过期/模式切换不会释放旧占用或悄悄重试。

## 事务和恢复

- BEGIN IMMEDIATE 内每条原料只有一个 occupancy 主键。不同 request_id 即使有部分重叠也不能同时持有同原料。Manifest 包含身份、版本、内容摘要，批次及占用与 mode/epoch 同一数据库。
- apply 先核验真实行，再执行模拟 effect、精确 raw flag 更新、占用 consumed、批次 committed、唯一 receipt，**全部同一事务**。故障注入在 effect 后、消费前抛异常，事务全回滚；没有任何单独提交的真实写回。
- 同一不可变提交请求（owner/request_id、原 mode/epoch、token、范围、proposal hash 一致）在事务已提交但回执遗失时，只重读 receipt，不再次执行 effect。该回执是模拟内部确认；不等价于外部工具的恰好一次执行。
- 对过期、模式切换、原料变化、不确定旧部分写入保守 HOLD。不会自动释放、迁移历史反思、覆盖旧错误结果、创建新任务后重派。显式纠错/人工重新审核和释放协议不在这单。

## 最小演示

在新临时目录运行：

```python
from tempfile import TemporaryDirectory
from pathlib import Path
from ledger import Ledger, LedgerError

with TemporaryDirectory() as d:
    db = Ledger(Path(d)/"synthetic.sqlite")
    # 故意让两个 raw 的 event ID 互换：不能作为消费身份使用。
    db.add_raw("owner-A", 1, "old decision", event_id=2)
    db.add_raw("owner-A", 2, "new decision", event_id=1)
    epoch = db.switch_mode("owner-A", "legacy", 0)
    prior = db.observe("owner-A", [1])
    c = db.claim("owner-A", "legacy", epoch, "r1", [1], now=1, ttl=10,
                 expected_manifest=prior["manifest"])
    assert c["materials"][0]["raw_id"] == 1
    try:
        db.apply("owner-A", "legacy", epoch, "r1", c["token"], [2],
                 {"kind":"experience", "value":"wrong"}, now=2)
    except LedgerError as ex:
        assert ex.code == "wrong_raw_ids"
    else:
        raise AssertionError("wrong material accepted")
    proposal = {"kind":"experience","value":"synthetic approved effect"}
    receipt = db.apply("owner-A","legacy",epoch,"r1",c["token"],[1],proposal,now=2)
    db2 = Ledger(Path(d)/"synthetic.sqlite")
    assert db2.apply("owner-A","legacy",epoch,"r1",c["token"],[1],proposal,now=100) == receipt
    assert len(db2.snapshot("owner-A")["effects"]) == 1
```

## 刻意不证明的内容、回退

- `owner`、权限、`now`、`ttl`、`reviewed_no_change` 由可信合成宿主注入，不是模型可控制参数。这里的时间仅为确定性实验钟，不是生产租约证明。真实服务必须在获得写锁后内部采样可信时间、定义时钟回退/重启和租约更新策略，不能接受外部随意传入的 now。关闭模式/代次是账本内行为，**未加固旧二进制绕过**。
- 真实 L0/L2 等业务表、模型语义真实性、真实 raw/event 映射、OS 文件限制、服务鉴权、审查身份绑定、跨 DB outbox、崩溃后远端调用协调、实际存储迁移、生产历史部分写入修复，均未实现或声称已验证。
- 实验无业务代码改动；回退只需丢弃实验分支/取消采用实验目录，保留原始回执。如希望删除临时合成库，仅在确认路径为本实验且进程均退出后删除；不得将这些命令指向生产库。后续真实接入需另开实施/审查单，不可直接启用或合并。

