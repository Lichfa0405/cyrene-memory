# EXP-04 · 独立备份与恢复演练

Cyrene Mind 外围独立任务 · 第一版 · 可单独交付

请直接完成本单并提交可复核的成果。当前分支仅发布任务书，**禁止基于本分支开发或将此分支合入主线**。

## 目标

用临时目录自建两份有 WAL 的合成 SQLite 库，输出带清单的一致性备份，恢复到全新目录并核对内容。

## 实现要求

用 SQLite backup API，记录库版本、逻辑行数、文件摘要、创建时间及校验结果。写入期间分别取快照，标明跨库是否同一时点。工具只允许操作本次演练生成的目录，拒绝覆盖已有目标。

## 验收

验证写入中备份、损坏副本、缺文件、磁盘异常注入、中断恢复、版本不兼容、跨库序号不一致和二次恢复。以完整性检查和逻辑内容为准，测量耗时与空间。禁止连接任何现有数据库。

## 工作区

- [源码基线](https://github.com/Lichfa0405/cyrene-memory/tree/dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1) 固定为 `dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1`。先阅读 storage.py、thinker/archive.py，遵循项目已有约定。参考文件只读。
- 以下命令在干净目录执行。如分支已有人领取，请使用个人后缀并告知委托人，不覆盖他人成果。

```sh
git clone https://github.com/Lichfa0405/cyrene-memory.git cyrene-restore-drill
cd cyrene-restore-drill
git switch -c exp/exp-04-restore-drill dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1
mkdir -p experiments/exp04_restore_drill
```

只在 `experiments/exp04_restore_drill/` 内新增文件。独立运行，不依赖其他外围任务的开发分支。不修改根配置、共享依赖、主面板、正式数据库或 CI。仅使用自建合成数据和本地替身，禁止访问真实聊天、凭据、生产服务或付费模型。除公开资料查阅和交付所需 Git 操作外，离线完成。不调用外部 Agent，不安装常驻服务。

## 交付清单

1. 目录内 README 说明输入输出、最小运行命令、边界与移除办法。交付可运行原型、合成样例及可重复的正反例，优先使用标准库。提供一条命令或明确步骤复验。
2. 附验收记录，列环境、完整命令、预期与实际、失败样本、未验证项和建议接入点。区分实测、模拟与估算。不得用模拟结果宣称生产可用。
3. 提交前执行 `git diff --check dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1 HEAD` 和 `git diff --name-only dc021bad95d6f5da1ff6a46ba5923aaebf1feaf1 HEAD`，核对变更范围。具备仓库权限时推送独立开发分支并向 `main` 开 Draft PR，标题以 [EXP-04] 开头，附本单链接。没有写权限时交付基于固定提交的补丁或仅含本目录的压缩包。
4. 回复委托人时给出提交 SHA、PR 或补丁、复验方法、实测结果与限制。禁止自行合并、部署、发 Release 或改动任务书分支。
