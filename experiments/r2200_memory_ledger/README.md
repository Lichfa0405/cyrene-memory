# R2.2-00 | Memory 原料消费权隔离实验

**结论：GO（合成反例/隔离原型交接）；真实作业链、历史迁移和部署 HOLD。**
基线：`ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6`，树 `4e60a87cef10c224372f55059d5de3ce030afa3d`。对照交接：#25 `6147d75a2b7e83d48aede68c41b44766edf0495d`，不以 #25 为开发基线、不修改该 PR。

## 为什么需要 Memory 自己持有消费权

真实旧实现的批次哈希不能代表每条原料的归属。独立冻结的存储测试 10 项，**7 项故意要求安全性质的测试失败、3 项正控通过**；实际旧 runner 又重现 **4 项缺陷、3 项对照**。两套有一项重叠（输入被替换），不是 11 个独立漏洞。真实模型和真实记忆均未使用。

| 用户要求的场景 | 旧版观测 | 最终原型验收 |
|---|---|---|
| 部分重叠 | A=[1,2,3] 已提交后缓存 B=[3,4,5] 又被领取、提交 | 原料唯一占用；拒绝整批、独立原料仍可成功；双进程争抢一次通过 |
| 旧租约晚到 | 旧 ID 已被替换，仍标 raw，新的批次仍 pending | 过期/旧代拒绝；过期且未明占用 HOLD，不自动重放 |
| 输入替换 | 领取前/后均未核对；模型期间更换 raw 后仍写旧 L0 | 缓存输入须绑定 expected_manifest；领取返回权威原文；提交再验原料内容、版本、owner |
| 错误 raw_ids | 合法批次标错同 owner 记录；换 owner 或不存在 batch 也可标记 | 精确 raw manifest、owner、token、epoch、请求 ID 全部检查；不同数字 event ID 不赋权 |
| 无效输出 | 非 JSON 非空、错误 schema 都将 raw 标 committed | 无效/unknown 不消费；模型自称 reviewed 的 no_change 也不够，另有可信审核参数 |
| 部分写入后重启 | 首条 L2 已提交后子进程退出，重开老化 lease 再跑得到 [1,1,2] | 一 SQLite 事务写 synthetic effect、标志和回执；真正进程退出在 effect INSERT 和第一条 raw UPDATE 后均完全回滚。ACK 丢失仅返回同回执 |

## 成果索引、复跑和验收

- [旧存储反例与说明](legacy_storage/README.md)、[旧 runner 反例与说明](legacy_runner/README.md)：原始标准输出及冻结散列在各目录。原始失败刻意保留，旧 runner 的退出 0 表示成功复现已知行为，不是旧系统通过安全验收。
- [仅合成原型 API/限制](prototype/README.md)、[Memory 契约/回退](contract/CONTRACT.md)。
- [独立冻结矩阵和回执](proto_test/independent-receipt.md)、[独立审查](review/REVIEW.md)。最终 ledger SHA256 `d612641f6cc6aa55567f741bfda0fdbb530c798995eeb2400a14b886aba352ca`。
- 独立冻结试验初始 13/13。收紧人工 no_change 参数后原 13 条出现 1 个 API 契约错误（原日志保留）；仅在继承版中适配已明确的人工审核参数、追加未审核拒绝对照与 6 项新验收。最终同一冻结原型 **19/19 正常 + 19/19 Python -O、25/25 跨进程争抢重复复验**。另一个独立审查者以硬退出、预先替换、历史 HOLD、原型标记/非原型 DB 拒绝做额外复现。root 独立复跑获得一致结果。
- 仅手工运行本实验的反例、冻结脚本与最终正反控；实验局部 conftest 不将故意失败的历史验证纳入常规 pytest。没有改动任何原有业务代码或全仓测试配置。

从干净检出开始（Python 3.12、Git、SQLite 标准库；无模型 API、无 AstrBot 宿主）：

```sh
git clone https://github.com/Lichfa0405/cyrene-memory.git baseline
git -C baseline checkout ad5d0af
git clone -b dot/r2-2-00-memory-ledger-prototype https://github.com/Lichfa0405/cyrene-memory.git experiment
sh experiment/experiments/r2200_memory_ledger/replay.sh baseline
```

脚本检查基线与工作树，校验冻结文件散列、原始失败名称集合、运行器正常/-O 回执，执行最终独立验收与额外控制。单独执行 `python3 -B proto_test/test_suppl.py` 或其 -O 版本可直接复跑原型。仅用临时合成库。

## 暂不接线；下一步由负责人审批

原型只证明合成库的事务行为，不建立真实授权、历史 raw/event 唯一映射、实际写入方管控、完整模型语义及审批。模拟时间由可信测试调用方传入，未来实际系统需要持锁后取得统一时间快照及处理时钟回退。旧进程不认识新账本，不能靠新版局部配置阻止它直写或归档；禁止两套真实 writer 同时运行。历史部分写入未知时 HOLD，禁止简单清空 flag 或旧批次后重做。正式切换、回退、历史迁移和 L2 采纳需单独审批；未接入当前 job chain，未调用付费模型，未合并、未部署。
