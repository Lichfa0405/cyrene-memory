# 德谬歌 · 独立思考与作业组件

这里维护可离线运行的应用逻辑。它位于纯 Python Core 包之外。模型客户端、业务库路径、反思原料授权由调用宿主传入。组件自身不启动 Web 服务，也不向 AstrBot 注册插件。

## 在干净的 Mind 检出中验证

从仓库根目录使用 Python 3.12 和 pytest，运行 `python -m pytest -q -o addopts= components/demiurge/tests`。不需要 Memory 检出、AstrBot、密钥或模型连接。测试使用临时数据库与合成模型。

| 模块 | 维护内容 |
|---|---|
| [入口](thinker/__init__.py)、[档案](thinker/archive.py) | 构造、生命周期、手动思考、独立运行记录 |
| [推理](thinker/inference.py)、[用量](thinker/metrics.py)、[输出](thinker/response.py) | 模型选择、用量、响应协议 |
| [检索](thinker/retrieval.py)、[读取](thinker/memory_access.py)、[证据](thinker/evidence.py)、[过滤](thinker/privacy.py) | 只读范围、追加查询、引文与脱敏 |
| [作业](thinker/jobs.py)、[队列](thinker/job_store.py)、[计划](thinker/plans.py)、[唤醒](thinker/wake_evidence.py) | 并发、租约、恢复、定时与材料变化 |
| [批次](thinker/reflection.py)、[原料](thinker/reflection_input.py)、[候选](thinker/reflection_claims.py)、[复核](thinker/reflection_review.py) | 生成候选与风险提示。模型没有正式采纳权 |

## 来源与发布

初始源与组件用例来自 [Cyrene Memory dc021ba](https://github.com/Lichfa0405/cyrene-memory/tree/dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1)，保留原 [MIT 许可](LICENSE)。整理了导入、UTC 写法、异常链和测试闭包。检索模块保留旧名称再导出。执行测试中的 LocalChat 宿主场景留在 Memory。两边分别验收应用逻辑与宿主集成。

本目录不随根目录 Core wheel 安装。当前 Memory 仍使用本身携带的固定副本。不要把两个 thinker 同时加进进程搜索路径。后续同步须固定 Mind 提交，在一次性 Memory 检出中对照 17 个源文件、复跑宿主测试、更新来源清单，单独评审后才可升级。当前读取适配仍认识 Memory 的 SQLite 表，尚未实现任意后端互换。

## R2.4-01 隔离进程入口

[独立 worker 与命令行](runtime/README.md) 可用合成数据验证脱离宿主的作业生命周期。只在显式启动时运行，不改变现有 Memory 部署。
