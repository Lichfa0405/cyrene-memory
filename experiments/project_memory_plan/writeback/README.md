# 03 · B 已保存，A 的旧稿还能覆盖它吗？

在两份独立的临时库里，A、B 都是同一主人已绑定的私聊窗口。两窗读到同一英语项目的第 1 版；B 只改进度，保存为第 2 版。**第一组，A 用第 1 版清空下一步，收到 `conflict`。第二组，A 没试过新写法，直接调用旧工具，收到 `denied`。** B 把项目改名后，A 再用原题目调用旧工具，仍被拒绝。

这只验证[模拟服务](service.py)的工具分发和[临时 SQLite 存储](../schema/project_store.py)。没有连真实 ChatUI、QQ、AstrBot 或生产库，没有运行、修改或停用原插件的旧写入函数。

## 复跑

在仓库根目录执行。只用 Python 标准库，作者验证环境为 Python 3.12.16、SQLite 3.55.0。演练不接收现有数据库路径，退出自动清理。

```sh
python3 -B -S -m experiments.project_memory_plan.writeback
python3 -B -S -m unittest discover -s experiments/project_memory_plan/writeback -v
python3 -B -S -m unittest discover -s experiments/project_memory_plan/schema -v
```

第一条命令成功只输出一行 JSON。每组的 `service_trace` 是该组服务实际记录的调用顺序，`event` 从 1 开始计数。两组分别用 B 经复核和修改工具准备第 1 版，随后新建服务开始计数；准备和重开不混入下表。

| 组别与事件 | 实际调用 | 核对点 |
| --- | --- | --- |
| 两组 1、2 | A、B 各调一次 `cyrene_review_project` | 同一项目、同一完整状态、修订均为 1，凭据各自独立 |
| 两组 3 | B 调 `cyrene_patch_project` | `updated`。只追加第 2 版，写入者是 B，原版逐列不变 |
| `versioned` 4 | A 带原凭据、原修订提交 `next_step=None` | `patch → conflict`。进入一次存储写事务检查版本，没有提交数据变更 |
| `legacy` 4 | A 直接调 `cyrene_update_task(title, summary, status)` | 在有效绑定下到达 `deny_legacy → denied`。A 此前没有提交过补丁，不能用一次先前冲突解释这次拒绝 |
| `legacy` 5 | B 先经 ChatUI 改名，A 再传原题目 | 改名只改展示名。旧请求仍进拒绝处理器，没有按旧题目另建项目、任务或历史 |

[演练](drill.py)核对三类证据：

- **调用。** 旧工具的拒绝标记由处理器内部填写。未知工具、失效窗口、未绑定或数据库出错都不能算通过。两次旧请求的 `store_write_requests` 均为 0。计数器只观察存储写事务请求，始终调用原实现。
- **持久化。** 独立只读连接逐列比较拒绝前后的全部表，包括原版、写入者和时间。用同一连接的 `PRAGMA data_version` 检查其他连接是否提交过数据改动；先确认能看到 B 的提交。临时库额外放两条同名的合成旧任务，一条活动、一条归档。初始化后只读核对，未将它们接入工具或迁移到项目。它们是防误写的对照，不能证明真实旧库已受保护。
- **重开。** 每组用 `spawn` 启动新解释器，核对进程不同。不重建项目、不重新绑定、不传旧凭据或状态。重新签发两窗句柄，经新服务读回 B 的进度和原阻塞、下一步、截止日。再对照全库：同一项目、仅有第 1 和第 2 版，旧任务仍为原来两行。

[作者测试](test_drill.py)还检查两个反例：连续改名再改回，最终行相同仍能发现提交；只在父进程改 B 的合成值，子进程必须发现回读差异。后一个可以单独复跑，**预期非零退出**，即使开启优化也不会跳过核对：

```sh
python3 -B -S -O -c 'from experiments.project_memory_plan.writeback import drill; drill.PROGRESS_B="parent-only-control"; drill.run()'
```

## 服务边界

- [01 的模拟宿主](../binding/README.md)核实身份、签发私聊句柄、建立绑定。宿主创建 `WriteService(ui, trace=events)`，新工具默认关闭；只有合成演练显式传 `enabled=True`。轨迹只记录工具名、处理器和结果，不记录标题、正文、身份、项目 ID 或凭据。
- `dispatch(handle, REVIEW, project_id=...)` 复核当前绑定和项目，原快照保留在服务端。`dispatch(handle, PATCH, project_id=..., revision=..., ticket=..., changes=...)` 使用同一窗口的原凭据。只接受进度、阻塞、下一步、日期四个字段；省略保留，显式 `None` 才清除。冲突后停下，重新复核再由主人决定，不自动换版本重试。
- 即使新工具关闭，绑定有效的旧工具调用也只走拒绝处理器。开关只控制此模拟服务，不能隔离其他进程、原插件、脚本或直连数据库的写入者。这里没有验证真实工具注册、登录、网络传输、原始 JSON 解码、生产重启或旧库切换。
