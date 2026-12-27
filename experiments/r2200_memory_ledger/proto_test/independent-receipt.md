# R2.2-00 / 独立原型验收回执

**GO：仅隔离合成原型。** 未接入旧 runner、#25 作业链、真实数据、付费模型或生产。原型最终 SHA-256：`d612641f6cc6aa55567f741bfda0fdbb530c798995eeb2400a14b886aba352ca`。

## 冻结与原始结果

1. 先于读取原型实现冻结 `frozen_acceptance.md`（SHA-256 `91e1183ba904df33ec36e06faf0641c1247ef415270cf72abb305aee34f40f52`）和 `test_independent_ledger.py`（`241159ae8f36d1fe88fff73a9dbbab2c1a2f2d0eb802562c2b5c65f094536bda`）。使用开发者事先公开的 API，不读取实现细节。
2. 首版原型 13/13；原始回执 `first-run.log`。更新原型要求额外可信的 `reviewed_no_change=True` 后，原冻结原封不动复跑：12 通过、T07b 1 error（`invalid_proposal`），原始回执 `final-original-run.log`。这是刻意收紧的调用契约，不删除原始结果。
3. `test_suppl.py` 继承原用例，只覆写 T07b 的授权调用，保留“人工确认无变化可完成”的预期，并增加“只有模型返回 reviewed:true 必须拒”的负控及另外六个独立场景。
4. 最终固定版本，正常 19/19，`-O` 19/19；真实双子进程抢同批独占 25/25。相应完整原始日志见 `final-normal-run.log`、`final-optimized-run.log`、`race-repeat.log`。

## 关键证据

- 交叠两批、并发两个独立连接：一方成功占用，另一方被拒；已消费记录不能再次占用。不相关材料正常推进。
- 租约过期、关停与模式代次变化：旧持有者晚到严格拒绝，待决材料仍 HOLD；未涉及材料可继续。
- 领取前缓存被换、领取后内容版本被换：均拒绝旧清单；严格核对 SQLite 内真实材料。合成数据特意让 raw_id=1 对应 event_id=3，事件编号冒充 raw_id 时通过清单绑定拒绝，真正 raw1 正控成功。
- 错误 raw_ids、缺/多/重复 IDs、无效结果、未获可信确认的 no_change：均不产生正式标记、合成 effect 或回执；显式确认 no_change 通过且 effect=0。
- 实际 SQLite 写边界：独立子进程使用临时触发器在 INSERT effects 后及首个 UPDATE raw 后分别调用 os._exit(91)，硬退出而不是捕获/人为回滚。重新打开文件后 effects、标记、回执均为空，原占用仍 pending；仅显式重试同一次领取，正常产生一条回执。
- 相同幂等包重复提交返回同回执；改变 payload 或清单拒绝；跨 owner 读写回执拒绝。隔离的非原型 SQLite 拒绝接入，文件 SHA 保持不变。
- 历史 is_reflected=1 排除并标记 legacy 未核实消费，无事实回执；旧部分写入未知材料隔离 HOLD，禁止自动续跑。

## 复跑（目录相邻 prototype/ 与 proto_test/）

```sh
cd proto_test
python3 -B test_suppl.py
python3 -B -O test_suppl.py
for n in $(seq 1 25); do python3 -B -m unittest test_suppl.FinalAcceptance.test_T03_cross_process_race_and_positive || exit 1; done
```

原始旧 API 用例 T07b 在收紧后的最终原型预期报错，保留它用于审计，不将其混淆为新行为退步。

## 仍未验收边界

这是 SQLite 事务与消费权原型，不证明现有旧 runner/历史入库入口已接入。Memory 可信宿主必须负责授权 owner、模式、时间及人工批准信号；裸数字无法区分 raw 与 event，真正绑定依赖可信原材料命名空间、同库标识与版本/内容清单。合成 effect 不代表真 L0/L2 持久化；内容是否蕴含结论、错误 no_change、最新决定冲突仍由独立语义评审解决。授权时间回拨、生产级租约/跨数据库故障和长期 HOLD 人工核对仍须正式设计及实机测试。无自动重放未知旧部分写入。
