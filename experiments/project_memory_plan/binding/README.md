# 01 · 英语项目绑定与换窗接续

两个项目都叫“英语项目”，资料代号也都叫 `notes`。A 选阅读项目，B 换窗后按原 ID 显式选中，再从 B 改名。**新进程重开同一临时库，A、B 仍读到原项目的第一篇阅读和原资料；对照窗口仍是第二段听力。** 这是模拟 ChatUI 的离线验证，未连接真实宿主。

## 从仓库根目录复跑

Python 3.12 标准库，无需网络、插件或环境变量。演练只在新临时目录创建 [#9 原型库](../schema/README.md)，退出即清理。

```sh
python3 -B -S -m experiments.project_memory_plan.binding
python3 -B -S -m unittest discover -s experiments/project_memory_plan/binding -v
python3 -B -S -m unittest discover -s experiments/project_memory_plan/schema -q
```

[演练](drill.py)用 `spawn` 启动独立解释器，检查进程号不同。子进程只接收临时库路径和用于模拟来源授权的两个项目 ID，不接收进度或窗口绑定，不重建项目、不重新绑定、不补写资料。父进程逐项比较三扇窗口的 ID、名称、状态、修订、资料代号和实际来源代号。任一不符则非零退出；成功只输出合成结果摘要。

| 设计方实跑（Python 3.12.16，SQLite 3.55.0） | 观察结果 |
| --- | --- |
| 同名、换窗、改名、重开 | 两个 ID 不同；`fresh_process=true`，恢复 3 个窗口，阅读仍为修订 1，对照项未变 |
| 新窗口按标题选、错账号、同号跨工作区 | 绑定拒绝，进度和资料均不可读 |
| 重启后尚未重新核准来源 | 主人仍有项目进度；资料列表为空，按代号也取不到。重新核准原版本才可回查 |
| [新增测试](test_binding.py)及原存储回归 | 10 + 20 项通过。含另一连接在来源检查后换项目、原项目重新绑定两例，登记均返回 `conflict`，两项目都没有误写 |
| 故意让两进程的来源版本不同 | 以下反例实测退出 1，报 `ticket-01 failed: cold restart exact readback`，未误报通过 |

可选反例：只在父进程内把合成资料切到 v2，子进程仍只核准 v1。**预期失败**，不要串入正常通过命令。

```sh
python3 -B -S -c 'from experiments.project_memory_plan.binding import drill; drill.SOURCE="fixture:changed:v2"; drill.run()'
```

## 接口与信任边界

[ChatUI(Store(path), owner)](adapter.py) 模拟一位经宿主核验的主人。`Actor.namespace` 代表平台、实例、工作区及机器人账号，`Actor.account` 是该范围内的主体。只有宿主能调用以下两个控制接口：

- `issue(session)`：仅当前主人的私聊可获进程内句柄 `h`，否则返回 `None`。同窗重发使前一个句柄失效；升代不继承原绑定，运行中拒绝低代重放。换窗不按标题、账号或相似内容自动选项目。
- `set_source(project_id, source_ref, allowed=True)`：模拟原来源对当前主人、确切项目及版本代号的授权。默认拒绝，传 `False` 撤回。权限不写进项目库，重启后必须重新核验。

| 模拟请求 | 结果 |
| --- | --- |
| `create(h, label)` | 生成随机项目 ID，失败返回 `None`；创建不绑定 |
| `bind(h, project_id)`、`unbind(h)` | 只按主人和精确 ID 选择或解除绑定。选择失败不改原绑定，调用端应停下，不能回退读取原项目 |
| `rename(h, label)` | 仅修改当前项目的展示名 |
| `register_ref(h, ref_id, source_ref)` | 须有项目绑定及来源授权。写事务复核原绑定，重绑后拒绝旧登记 |
| `read(h)` | 返回 `OwnerView`：项目 ID、展示名、修订、进度、阻塞、下一步、截止日、获准的资料代号；未绑定或越权返回 `None` |
| `resolve(h, ref_id)` | 复核绑定和来源权限，只返回不透明合成来源代号，拒绝返回 `None`；不打开链接或文件 |

绑定、解绑、改名和登记沿用存储状态码：`updated`、`unchanged`、`not_found`、`invalid`、`conflict`。项目和资料读取共用 [Store](../schema/project_store.py) 的同一事务快照；登记新增可选 `expected_binding_id` 检查。未另建存储或修改表结构。

**尚未验证：** 句柄不能代替真实登录。宿主须在重启时独立确认当前会话代次，模拟器不持久化身份高水位，也不协调多个宿主的撤销。来源授权由合成数据指定，没验证真实文件存在、版本、内容或访问权。进度只用 #9 的 `Store.patch` 初始化。未接 QQ、真实写入工具、生产库或旧入口。
