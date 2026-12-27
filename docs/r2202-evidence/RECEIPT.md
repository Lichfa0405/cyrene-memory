# R2.2-02 独立验收回执

**GO：仅合成候选；真实宿主、数据迁移、生产部署、语义采纳 HOLD。**

固定源码检出（本地组合，不合并任何远端 PR）：
- 公开 main `ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6` / tree `4e60a87cef10c224372f55059d5de3ce030afa3d`。
- #25 `6147d75a2b7e83d48aede68c41b44766edf0495d` + #26 `11544a99659dce5c0a4158fb725b87ba48a7621f` 的组合树 `cdbe36ea32177aecdfccf3ab23894018487b86a3`（本地组合提交 `3ec13194b4e12fe6f1e2de80fa235c33474e0fe1`）。
- 最终业务与测试源码冻结 `109d9c1a5e218f473af058df53df41766e05967b` / tree `40eba234cf6b564fd98f0abb0a9c7e4b8ea4aada`。本回执等仅补文档，不改受测业务/测试。公开候选根据两个实际 PR 父提交创建，tree 值相应加入文档。详见独立 JSON 记录。

| 完整分组复跑 | passed | failed |
|---|---:|---:|
| 公共 main | 650 | 22 |
| #25 + #26 组合 | 754 | 22 |
| R2.2-02 候选 | 844 | 22 |

两组基线比较均为 candidate_only=0、baseline_only=0；同一 22 个失败节点（8 个旧 QQ ticket gate，14 个旧 wiring），runner_errors=0。显式运行 tests、根 test_reader.py（无用例）、所有原有 experiments 测试目录；#26 已注明故意失败的手工证据不纳入常规 pytest，单独照原脚本重跑成功。全部使用相同 Python 3.12.16、pytest 9.0.2、现存 Core 合成测试依赖。不是全绿，也未试用生产。

- Root 集成定向：194 passed（含独立 27），4 warnings；编译及 dashboard JS 检查通过。
- 独立冻结矩阵 Q01–Q18，实际测试 27/27 普通及 27/27 -O；pytest 在 -O 会重写测试断言，受测实现为优化模式。覆盖两个进程部分重叠竞争、旧 epoch/租约、输入漂移和错误 raw/event、实际 native/LocalChat 入口、回执重放、真正子进程中断、模式切换及 peer 取消后迟到、无效输出与 no_change 正反控、旧路径绕过、历史不明及归档保护。全部仅合成库与 stub。
- 首次移入独立测试到仓内后，单独检出发现 6 个 fixture import 未找到 stage3_acceptance；原日志保留于交付证据包。添加明确 acceptance 目录的一行导入适配，无更改断言，最终干净检出通过。
- 额外合成向量替身实际 legacy runner：首次事务内写入 L2 与向量，第二次相似向量合并，保持 1 L2 / 1 vector，收据分别为 append 和 merge；未调用 embedding API。复跑 `PYTHONPATH=.:tests python -B docs/r2202-evidence/vector_probe.py`。

最重要的未验项：真正旧二进制仍可无视新表，要求所有 writer 同时换至受管版本或保持 off；不提供历史猜测映射、跨库原子提交、网络恰好调用一次、自动释放未知原料、正式候选采纳、人类决定语义正确性。模型输出 no_change 不代表消费。负责人需在批准隔离宿主、数据副本、账号及权限之前保持生产不变。

复跑：见上级 [R2.2-02 说明](../R2.2-02-unified-reflection.md) 和 [full_compare.py](full_compare.py)。在同一依赖环境下分别检出公开 main、#25/#26 组合及候选，运行 `python full_compare.py main /path/to/main --out /tmp/r2202-compare`（标签依次为 main、combined、candidate）；再 `python diff_failures.py /tmp/r2202-compare`，以实际脚本参数为准。原始回执与完整日志在交接 ZIP。
