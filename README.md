# EXP-06 · 跨来源记忆关联与混合检索

Cyrene Mind 外围独立任务 · 第一版 · 可单独交付

请直接完成本单并提交可复核的成果。当前分支仅发布任务书，**禁止基于本分支开发或将此分支合入主线**。

## 目标

在合成语料上实现项目过滤、关键词与关联边检索，对比纯关键词基线，输出证据编号、来源、有效时间和排序理由。

## 实现要求

至少 3 个项目、100 条合成记录、30 个查询。含同名项目、主对话跨项目、旧决定被替代、重复来源、多跳关系和无答案。过滤先于检索及扩展，区分当前结论与历史回顾。向量通道允许离线替身，须注明。

## 验收

报告 Recall@5、MRR、过期结论误用、越界数、拒答表现和 P95。权限外记录不得进入候选、引用或解释。提供消融对照和失败样本，禁止直接拼接生产表。

## 工作区

- [源码基线](https://github.com/Lichfa0405/cyrene-memory/tree/dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1) 固定为 `dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1`。先阅读 thinker/retrieval.py、thinker/memory_access.py，遵循项目已有约定。参考文件只读。
- 以下命令在干净目录执行。如分支已有人领取，请使用个人后缀并告知委托人，不覆盖他人成果。

```sh
git clone https://github.com/Lichfa0405/cyrene-memory.git cyrene-memory-search
cd cyrene-memory-search
git switch -c exp/exp-06-memory-search dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1
mkdir -p experiments/exp06_memory_search
```

只在 `experiments/exp06_memory_search/` 内新增文件。独立运行，不依赖其他外围任务的开发分支。不修改根配置、共享依赖、主面板、正式数据库或 CI。仅使用自建合成数据和本地替身，禁止访问真实聊天、凭据、生产服务或付费模型。除公开资料查阅和交付所需 Git 操作外，离线完成。不调用外部 Agent，不安装常驻服务。

## 交付清单

1. 目录内 README 说明输入输出、最小运行命令、边界与移除办法。交付可运行原型、合成样例及可重复的正反例，优先使用标准库。提供一条命令或明确步骤复验。
2. 附验收记录，列环境、完整命令、预期与实际、失败样本、未验证项和建议接入点。区分实测、模拟与估算。不得用模拟结果宣称生产可用。
3. 提交前执行 `git diff --check dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1 HEAD` 和 `git diff --name-only dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1 HEAD`，核对变更范围。具备仓库权限时推送独立开发分支并向 `main` 开 Draft PR，标题以 [EXP-06] 开头，附本单链接。没有写权限时交付基于固定提交的补丁或仅含本目录的压缩包。
4. 回复委托人时给出提交 SHA、PR 或补丁、复验方法、实测结果与限制。禁止自行合并、部署、发 Release 或改动任务书分支。
