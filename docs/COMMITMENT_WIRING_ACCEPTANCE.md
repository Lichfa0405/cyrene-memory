# 承诺录入接线 · 逐步验收记录

日期：2026-12-10
分支：`agent/cyrene/commitment-wiring`
Core 基线：`cyrene-mind` 公开仓 `e053e330`（承诺录入用例已合入）

## 这一单做了什么

把 Core 的 `CommitmentIntake` 接到 AstrBot 消息入口上，只做接线，不改 Core 业务规则：

| 层 | 文件 | 内容 |
| --- | --- | --- |
| 入口封装 | `commitment_entry.py` | `record` / `confirm` / `find` 三个方法，身份走 `core_shadow_subject_map` 授权映射 |
| 命令 | `main.py` | `/cyrene_commit`、`/cyrene_confirm`、`/cyrene_commitments` |
| 测试 | `tests/test_commitment_wiring.py` | 合成对话 + 临时库，跑完整七步 |

设计约束（与 Core 那单保持一致）：

1. 承诺正文就是用户原话，不做自然语言泛化；
2. 候选只存在进程内，确认前库里没有任何承诺；
3. 候选归属在登记时记在插件进程内，确认时按调用者自己的 subject 比对，越权确认直接拒绝；
4. 未命中授权映射的身份，三个入口一律不响应。

## 验收步骤与结果

隔离方式：临时 SQLite 库（每个用例一个新文件）+ 合成事件（`tests/acceptance/stage3_acceptance.FakeEvent`），不触碰生产实例与真实记忆库。

| 步骤 | 动作 | 期望 | 结果 |
| --- | --- | --- | --- |
| 1 | 会话 A `/cyrene_commit 我计划周六把志愿时长证明交了` | 返回待确认候选 ID | 通过 |
| 2 | 会话 A `/cyrene_commitments 志愿` | 查不到（确认前为零） | 通过 |
| 3 | 身份 B `/cyrene_confirm <候选>` | 拒绝确认（候选不属于该身份） | 通过 |
| 4 | 会话 A `/cyrene_confirm <候选>` | 写入承诺 | 通过 |
| 5 | 关闭入口并重建（模拟重开进程） | 候选表清空、库内承诺保留 | 通过 |
| 6 | 同一身份会话 B `/cyrene_commitments 志愿` | 找回承诺，出处指回会话 A 的原话 | 通过 |
| 7 | 身份 B `/cyrene_commitments 志愿` | 查不到该承诺 | 通过 |

全部 7 步通过。测试命令：

```bash
PYTHONPATH=<cyrene-mind>/src python -m pytest tests/test_commitment_wiring.py -q
```

## 已知限制 / 缺口

1. **未在完整 AstrBot 进程内跑**：本次用插件测试侧的合成事件驱动，等价于「消息入口 → 处理器」这一段；真机启动 AstrBot 需要平台适配器与模型调用，留给 dsh 复跑。
2. **插件仓其余测试有环境依赖**：`tests/test_provenance_unreadable.py` 的 12 条用例要求 `cyrene-mind` 以已安装包形式存在（`PackageNotFoundError`），本次用 `PYTHONPATH` 引入源码，故这些用例报错，与本次改动无关。
3. **命令式入口，不做被动识别**：承诺必须由用户显式发命令登记，插件不会从普通聊天里自动抽承诺。若要被动识别，属于另一单（需要 Core 的提取器与确认流程重组）。

## 复跑方法

1. 装好 `cyrene-mind`（`uv pip install -e <cyrene-mind>`）；
2. 起一个独立 AstrBot 实例，数据目录与目录库都指向临时路径；
3. 配置 `core_shadow_db` 指向临时 Core 库、`core_shadow_subject_map` 填两条测试身份；
4. 按上表 1–7 顺序发命令，逐步核对。

## 两条守门规则（公开分支补入）

1. **只认授权私聊。** `_commit_identity` 先判会话类型，群聊直接返回 `None`，三个命令统一回「这里不方便谈这类事，私聊找我吧」，不查库、不吐正文。
2. **卸载即关闭。** `terminate()` 会 `close()` 承诺入口并置 `None`，不把 Core runtime 句柄留在内存里。

对应的自动化用例在 `tests/test_commitment_guards.py`：群聊拒绝、私聊放行、卸载关闭，三条。

配置项（`_conf_schema.json` 未改动时也可用）：
- `commitment_db`：Core 库路径（兼容旧名 `core_shadow_db`）
- `commitment_subject_map`：`{namespace: {actor: subject}}`，也接受 JSON 字符串（兼容旧名 `core_shadow_subject_map`）

## 候选归属绑定到账号（公开分支补入）

候选不只是「属于某个主体」，还记下**发起它的账号**：

- 同一账号换会话 → 可以确认（这正是「换会话找回」要验的）
- 同一主体但另一个账号 → 拒绝：「候选由其他账号登记，拒绝代确认」
- 主体不同 → 拒绝：「候选不属于当前身份，拒绝确认」

回归用例在 `tests/test_commitment_actor_binding.py`，两条：他账号代确认被拒且确认前库为空、本账号换会话确认成功并能找回。

## 配置入口

`_conf_schema.json` 已声明两项，面板里可直接填：

- `commitment_db`：Core 库路径（留空则承诺入口关闭）
- `commitment_subject_map`：JSON 文本 `{platform_id: {sender_id: subject_id}}`（留空则三个命令都不响应）

代码同时兼容旧名 `core_shadow_db` / `core_shadow_subject_map`，方便从私有分支迁移配置。

已知未验：面板保存后重启是否按新配置生效，留给 dsh 的独立实例验收。

### 再补一层：跨平台边界

候选归属最终记成 `(主体, 平台, 账号)` 三元组，判定顺序：

1. 主体不同 → 拒绝「候选不属于当前身份」
2. 账号不同 → 拒绝「候选由其他账号登记，拒绝代确认」
3. 平台不同 → 拒绝「候选在其他平台登记，拒绝跨平台代确认」

之所以要绑平台：不同平台的发送者数字 ID 可能撞号，只比 ID 会让他平台的同号账号代确认成功。同平台同账号换会话仍然可以确认。

对应用例 `tests/test_commitment_actor_binding.py::CrossPlatformConfirmTest`。
