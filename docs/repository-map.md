# Cyrene Memory 开发导航

[Cyrene Mind 主项目](https://github.com/Lichfa0405/cyrene-mind) · [双仓职责](https://github.com/Lichfa0405/cyrene-mind/blob/b81f5e5a1b92460296dd6e70bb33565527060242/docs/decisions/ADR-0003-repository-ownership.md) · [并行实验](https://github.com/Lichfa0405/cyrene-mind/tree/brief/index)

## 在这里开发

| 模块 | 源码与说明 |
|---|---|
| AstrBot 入口、消息与注入 | [main.py](../main.py)、[remote_memory.py](../remote_memory.py)、[remote_page.py](../remote_page.py) |
| 业务库、召回与原料账本 | [storage.py](../storage.py)、[recall.py](../recall.py)、[reflection_authority.py](../reflection_authority.py)、[统一反思](R2.2-02-unified-reflection.md) |
| 独立宿主、模型客户端与现有管理页 | [运行说明](../STANDALONE.md)、[HTTP](../standalone.py)、[装配](../standalone_app.py)、[模型](../standalone_model.py)、[面板](../standalone_dashboard.js) |
| 工具回执、补送和本地容灾试验 | [协议](R2.3-tool-receipts.md)、[Outbox](R2.3-02-durable-outbox.md)、[容灾原型](R2.3-02-local-failover.md) |
| 适配与历史实验 | [EverOS](../experiments/everos_adapter/)、[项目记忆](../experiments/project_memory_plan/)、[账本](../experiments/r2200_memory_ledger/)、[离线原型](../experiments/r2302_local_failover/) |

原料保留与归档保护仍由本仓处理。未来的模型编排、候选治理规则、任务调度和通用前端原型向 Mind 提交。宿主处理真实身份校验、数据库提交、HTTP 和界面接线。历史分支、测试夹具及证据留在相应版本。

## 德谬歌组件如何更新

[研发源](https://github.com/Lichfa0405/cyrene-mind/tree/b81f5e5a1b92460296dd6e70bb33565527060242/components/demiurge) · [来源清单](thinker-snapshot.json)

本仓 thinker/ 为 dc021ba 随附的兼容快照。当前仍由 standalone_app 和 standalone_model 相对导入，隔离证明也直接挂载它。普通安装不需要获取新的 Mind 分支。避免同时修改两个实现，新增功能先在主仓开发。

在本仓根目录运行 `python tools/check_thinker_snapshot.py`，附加 `--mind ../cyrene-mind` 可分别核验两边固定版本的源文件。检查器只读本地文件，对照各自锁定值，不能证明两个版本行为等价。首轮有六处文件级差异，涉及导入、UTC 别名、再导出和异常链。不要用改写清单替代差异分析。

同步时先在一次性工作树演练，再提交明确固定版本的宿主升级 PR。需运行 Mind 组件测试、Memory 宿主测试和只读证明，核对旧档案兼容及开关。更新清单时保留来源、许可和回退版本。当前整理未替换运行时副本，不会启动服务、联网取代码或修改数据库。

R2.5-00 独立草稿候选：[`demiurge_r24/`](../demiurge_r24/) 以 Mind `1ae4bffdea82de55d88e021aefac9c325267ca09` 固定来源，不覆写旧 thinker；[同步校验](R2.5-00-component-sync.md) · [隔离宿主接线](R2.5-00-host-preparation.md)，默认关闭。

## 原版本证据

[R2.0 独立思考](R2.0-03-merge-final.md) · [R2.1 后台作业](R2.1-merge-final.md) · [R2.2 反思](R2.2-merge-final.md) · [R2.3 桥接可靠性](R2.3-merge-final.md)。历史回执只说明相应版本的测试范围。
