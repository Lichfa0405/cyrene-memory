# R2.2-00 独立复验意见：GO（仅合成原型交接）

固定公开仓 `ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6`，tree `4e60a87cef10c224372f55059d5de3ce030afa3d`。已阅读 #25 的 `6147d75a2b7e83d48aede68c41b44766edf0495d` 交接，确认该 PR 使用 event_stream（不读 raw_logs、不标已消费），并明确要求 00 原型不接入现作业链。旧 runner 与 storage 反例针对实际基线；原型则是独立 SQLite 实验，不是业务修复。

## 独立实测

在查看原型前冻结 `frozen-review-criteria.md`（SHA256 `7a6698a74459b3d8a11780b511e69f17450080bab34fa90d01f16c16ba45dd1e`）。

| 复跑项 | 实际结果 | 原始回执 |
|---|---|---|
| 临时 `git clone --no-local` 干净检出、冻结哈希校验、原版 storage | 10 项，3 正控通过、7 安全断言失败，退出 1 符合冻结预期 | clean-legacy-replay.log |
| 原版 runner，真实方法 + 本地模型替身 | 4 项旧故障被重现、3 控制符合，退出 0；其中真实进程退出码 73 后重启看见第一条 L2，租约时间注入后重跑造成重复 | clean-legacy-replay.log |
| 额外独立真实 storage 三分支 | 正常 ID 1 成功标记 1；另一主体 ID 3 拒绝、零标记；同主体错误 ID 2 被错误接受且仅标记 2 | raw_identity_independent.py/.log；clean-legacy-replay.log |
| 最终原型 SHA256 `d612641f6cc6aa55567f741bfda0fdbb530c798995eeb2400a14b886aba352ca` 临时目录新复制 | 独立 acceptance 19/19（含两处真实进程硬退出） | clean-prototype-replay.log |
| 新增 F03/原料身份/旧状态/数据库护栏控制 | 3 组均通过：领取前缓存漂移拒绝；实际 raw ID 与 event ID 不混用；无独立审查的 no_change 不消费；历史不明/已消费与 mode 切换 HOLD 保留；普通非原型 SQLite 拒绝且文件 SHA 不变 | prototype_boundary_controls.py/.log；clean-prototype-replay.log |
| 额外真进程故障注入 | 实际 INSERT effect 后 os._exit(77)，重开全快照与此前一致；显式重试一次，丢 ACK 重放同 receipt、effect 仅一、第三条原料未消费 | prototype_hard_crash.py/.log；clean-prototype-replay.log |
| 上述新增控制/硬退出 `python -O` | 全通过，证明独立脚本的安全断言不受 assert 优化删除影响 | clean-prototype-replay.log |

旧反例与原型测试不共享业务实现，不能将两组数量包装成“旧业务修复后同测试全绿”。原版仍保留失败输出，未改其代码。

## 审查过程与明确边界

- 原型初稿只有 raw_ids claim，事务绑定当前行却返回不含材料；读取旧 A、领取前替换为 B、继续拿旧 A 做推断的 F03 风险由静态审查发现，未把它冒充已执行的初稿反例。已增加 expected_manifest CAS 和权威冻结材料返回；本次独立复跑确认前置缓存漂移拒绝、鲜读材料正确。未来所有宿主必须只使用 claim 返回的真实材料；不得把旧缓存透传。若走已观察材料路径，必须传 expected_manifest 约束。
- 原型添加独立可信的 reviewed_no_change 参数，不能把模型字段 reviewed:true 当成授权。原冻结正控旧 API 复跑保留 invalid_proposal；适配独立可信授权后的新套件通过。模型体验候选的真实语义审批、批准签名/目标版本、项目和角色归属未实现，不能从 structure 或 synthetic effect 推导可生产写入。
- 过期/切代、历史 partial 采取保守 HOLD，原型不提供自动释放/重领；可继续处理不相干原料。这是安全优先的最小实验，实际可恢复重试须另行定义并持久化审批、任何已派发模型调用 side effect 的未知状态。相同 request 的重复领取返回同 token 不保证外部 dispatch 恰好一次。
- `now` 是可信实验虚拟时钟；未来实机必须在实际 Memory 写事务取锁后单点取样且处理时钟回拨，不允许把旧 caller clock 当权威。同一原型库的 SQLite 事务保证不能推广到 thinker.db、模型调用、外部压缩/向量服务。
- 模式 / owner 不是授权源。原型 fixture 用独立 raw 表和 UUID，未核实 host 会话、真实 role/created_at、撤权、原始 raw/event 对应、库复制身份与删除/归档边界。旧版本和其他未受控连接仍可绕开原型；必须停止旧 writer，接入同一权威 gate，才能谈安全 coexistence/回退。普通 SQLite 拒绝测试不是防恶意文件替换或 OS 隔离证明。
- 审查保留相同合法 no_change 对“无变化”及“明确新反转”两场景的语义待验控制；不能仅因 #25 job completed 自动消费。00 无语义分类，无付费模型。

结论：原型和反例交付可 GO。真实 #25 集成、历史迁移、自动唤醒、业务写回、部署仍 HOLD，等负责人独立批准。只允许将实验/文档加入独立分支。原型不是生产 migration，回退可删除实验副本；已生成审计/收据须保留，不能靠删账本恢复旧 writer。
