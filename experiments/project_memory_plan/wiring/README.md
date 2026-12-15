# 英语项目试点：AstrBot 接线候选（离线）

基线：Memory [#12](https://github.com/Lichfa0405/cyrene-memory/pull/12) 的 `d09603c5e50df05321a12b9efb05b4f9957f8330`。本目录没有注册生产插件、接入真实网络、改写旧库或迁移。真实 ChatUI、QQ、AstrBot 和部署中的独立服务均为 **NOT_RUN**。不能把本分支装上就当成已经接线；需要昔涟先在获批的隔离实例辨认真实入口。

- [调用路径图与实机待核对项](CALL_PATH.md)
- [隔离实机验收单、停用与回退](ACCEPTANCE.md)

## 离线复跑

从仓库根目录运行，用 Linux/POSIX 与 Python 3.12 标准库。无模型、网络、已有用户数据库。演练环境不能设 `CYRENE_DB` 等宿主数据库变量，空值也应拒绝。运行入口自己创建并清理合成库。

```sh
python3 -B -S -m experiments.project_memory_plan.wiring
python3 -B -S -O -m experiments.project_memory_plan.wiring
python3 -B -S -m unittest discover -s experiments/project_memory_plan/wiring
```

| 回执 | 验了什么 |
| --- | --- |
| `versioned` | 两个同名项目、显式选中 ID、两窗绑定、改名及冷启动。独立解释器撤销共享，另一个仍持缓存和未完成令牌，最后交付拒绝。A/B 读同一版本，B 成功，A 得到 `conflict`，无额外提交。 |
| `legacy` | 另一组全新库。B 写成功后，A 的第一条写请求直接走 `cyrene_update_task`，收到服务侧 `deny_legacy / denied`。两个库都没因该请求产生提交；没有同名新行或多余历史。重新启动仍只有 B 的进度和原有资料、字段。普通任务在单独的合成旧库内正控更新。 |
| `safety_gate` | 启动前核验已知源码、合成库根目录、独立库和白名单配置；未使用的读取器、承诺入口和宿主回退禁止。负对照在创建数据库前停止。 |

## 接线职责

`preflight.py` 检查合成根、来源和配置，不是操作系统挂载隔离。运行手册的真实进程、文件权限和路径都必须独立核对。`adapter.py` 把宿主确认的合成 Session 兑换为短期句柄；聊天正文和工具参数不能创建身份。绑定、发布确认和撤销由独立的 `owner_action` 宿主入口处理，不能从模型工具 `dispatch` 调用。项目进度以已绑定的稳定项目 ID 与整数修订为准；旧普通任务的数字 ID 与旧标题不能替代它。`legacy.py` 的许可来自服务侧已知、独立的普通任务夹具，不信任客户端声明；受管、未知或未接线直接拒绝，不走旧 upsert。真实普通任务的创建语义不由该正控证明。

QQ 的未完成令牌只有标记，最终一次判定仍在 SQLite 内同步完成。这里的交付是本机回调，不是 QQ 发送；真实适配器不得把返回值另排队后直接发送，必须在自身出口验证撤销顺序及新模型请求不读旧历史。已经交付的消息不能撤回。真实两个写入口未验证前，试点写入保持关闭。
