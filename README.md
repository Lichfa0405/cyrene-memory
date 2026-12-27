# EXP-10 · 开源记忆组件复用调查

Cyrene Mind 外围独立任务 · 第一版 · 可单独交付

请直接完成本单并提交可复核的成果。当前分支仅发布任务书，**禁止基于本分支开发或将此分支合入主线**。

## 目标

筛选 3–5 个公开项目，逐项说明可复用的检索、关联、反思或评测模块，以及相对自研能省下的工作。

## 实现要求

优先查上游官方仓库、固定提交、组件目录与对应 LICENSE。分开源码、依赖、权重与数据集的许可，列修改、分发、署名及服务化限制。用可追溯事实比较体量、维护状态、数据外发与退出成本。

## 验收

每个候选给原始链接、查阅日期及证据位置。给直接复用、适配、仅借鉴或暂缓建议，明确不确定项。写最小验证计划与机器可读清单。仅查公开资料，不复制上游代码、不安装或执行第三方项目；离线时保留待核验项。

## 工作区

- [源码基线](https://github.com/Lichfa0405/cyrene-memory/tree/dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1) 固定为 `dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1`。先阅读 README.md、thinker/retrieval.py、thinker/reflection.py，遵循项目已有约定。参考文件只读。
- 以下命令在干净目录执行。如分支已有人领取，请使用个人后缀并告知委托人，不覆盖他人成果。

```sh
git clone https://github.com/Lichfa0405/cyrene-memory.git cyrene-reuse-audit
cd cyrene-reuse-audit
git switch -c exp/exp-10-reuse-audit dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1
mkdir -p experiments/exp10_reuse_audit
```

只在 `experiments/exp10_reuse_audit/` 内新增文件。独立运行，不依赖其他外围任务的开发分支。不修改根配置、共享依赖、主面板、正式数据库或 CI。仅使用自建合成数据和本地替身，禁止访问真实聊天、凭据、生产服务或付费模型。除公开资料查阅和交付所需 Git 操作外，离线完成。不调用外部 Agent，不安装常驻服务。

## 交付清单

1. 目录内 README 说明输入输出、最小运行命令、边界与移除办法。提交调研报告、结构化清单和链接核对记录。
2. 附验收记录，列环境、完整命令、预期与实际、失败样本、未验证项和建议接入点。区分实测、模拟与估算。不得用模拟结果宣称生产可用。
3. 提交前执行 `git diff --check dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1 HEAD` 和 `git diff --name-only dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1 HEAD`，核对变更范围。具备仓库权限时推送独立开发分支并向 `main` 开 Draft PR，标题以 [EXP-10] 开头，附本单链接。没有写权限时交付基于固定提交的补丁或仅含本目录的压缩包。
4. 回复委托人时给出提交 SHA、PR 或补丁、复验方法、实测结果与限制。禁止自行合并、部署、发 Release 或改动任务书分支。
