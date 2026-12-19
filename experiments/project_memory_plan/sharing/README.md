# 02 · 指定 QQ 私聊只读已发布进度

主人发布 A「已完成首篇阅读。」后，QQ 只能拿到 `{"progress":"已完成首篇阅读。"}`。主人把私稿改成 B，甚至打开 B 的发布预览，QQ 仍只见 A。主人另行确认，QQ 才能看到 B「已完成错题复习。」。**撤销由另一个进程提交，原进程仍持有缓存和待发请求，两条路径都不能再交付。**

## 从仓库根目录复跑

Python 3.12 标准库，无需联网、账号、插件或已有数据库。每次用一个自动清理的临时 SQLite 文件和合成身份。

```sh
python3 -B -S -m experiments.project_memory_plan.sharing
python3 -B -S -m unittest discover -s experiments/project_memory_plan/sharing -v
```

[演练](drill.py) 成功后只打印一行 JSON 回执，不打印正文、ID 或令牌。QQ 请求实际调用 [Gateway](gateway.py)，入口名称在 `entry`。没有用存储卡片拼装 QQ 返回值，也没有用策略样例或模拟返回值代替入口。任一断言不成立就非零退出，`-O` 也不会跳过核对。

| 看回执中的哪一项 | 通过条件 |
| --- | --- |
| `Gateway.read` | 未发布拒绝，之后依次为 A、A、B。核对完整字典，哪怕多一个字段也失败。改私稿不更换 A 的发布记录 |
| `denied_while_published` | A 仍有效时，另一私聊、别的账号、跨平台同号、群聊都拿不到句柄。主私聊也不能按原资料 ID、来源代号或项目 ID 查询，不能请求自动注入 |
| `warm` | 一次 `begin → finish` 和一次 `cached` 均明确读到 B。再 `begin` 一次，保留新令牌不交付 |
| `Gateway.revoke_in_peer_process` | 独立解释器重开同一库，经原主人绑定调用撤销，返回 `updated` 后才继续。它不能清空原进程的内存 |
| `after_revoke` | 原进程先查热缓存，再完成在途请求、重放已用令牌、发起新读取和新排队请求，最后重签 QQ 句柄再读，全部拒绝 |
| `restart_before_revoke`、`restart_after_revoke` | 另起两个全新解释器。两次均核对原项目 ID、私稿 B、修订、其他私有字段和资料来源。主人能继续访问，QQ 新宿主均默认拒绝 |

**如何区分重启和撤销？** 新宿主不继承进程内授权，所以单看重启后 QQ 读不到，不能证明撤销已写入。两次重启都另做[存储层](../schema/project_store.py)对照：以同一项目和收件范围取最新发布标记，再用撤销前的同一份 B 标记尝试交付。撤前标记精确匹配，回调收到 B 一次；撤后没有有效标记，回调零次。回调只在测试内计数、核对内容，不是 QQ 出口。

[演练测试](test_drill.py) 还会验证同文重新发布不让旧的未交付令牌复活。可单独复现一个**预期失败**的对照：只在父进程改资料来源版本。即使开启优化，也应退出非零并报 `ticket-02 failed: cold owner readback`。

```sh
python3 -B -S -O -c 'from experiments.project_memory_plan.sharing import drill; drill.SOURCE="fixture:reading:v2"; drill.run()'
```

## 接口和边界

- **宿主配置。** `Gateway(ui, qq_main, enabled=True)` 连接 [01 的 ChatUI](../binding/README.md) 和宿主已核实的唯一 QQ 主私聊。默认关闭。完整身份由平台、实例、工作区、机器人账号、主体、会话、代次及私聊标志组成。这里的身份映射是合成前提，不接受聊天文字作为凭证。`ui.issue` 给主人签发句柄 `h`，`gateway.issue` 给精确收件端签发句柄 `q`。关闭开关或升代会使旧句柄和本机授权失效。
- **主人发布。** `preview(h, text, ttl=300)` 预览项目 ID、私有修订、独立短句、目标和到期点；`approve(h, preview)` 只接受原预览并复核绑定、修订及发布记录。预览开始计时，到期不再交付。短句仍须主人逐字确认，格式检查不能代替语义审查。`revoke(h)` 由绑定该项目的主人执行。演练只用 `Store.patch` 准备私稿，不新增真实写入口。
- **QQ 读取。** `read(q)` 成功仅返回 `{"progress": "..."}`，拒绝为 `None`。不能据此取得项目成员权。`cached(q)` 缓存的是发布事件号而非正文；`begin(q)` 取得一次性待发令牌，`finish(q, token)` 才尝试交付。三条交付路径都必须重新核验；不能在失败时回退旧内容。
- **时序。** 同步交付的最后一次存储复核和本地结果构造位于同一个 SQLite 写事务。撤销先提交则不得交付；已交付、已复制的内容不能追回。这里没有测试网络发送、模型、真实缓存、检索、历史上下文清理、流式输出或真实 QQ / AstrBot，也未改生产库或迁移旧入口。
