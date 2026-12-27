# R2.3-02 独立冻结基线（业务整改前）

冻结提交 `4770242ad186d1e8aa9bebe405ed5ddd2b3ed9e0`，tree `0395feb0c61c1b5ed2f79d4f4c68fa2cdcfef76d`。从独立干净检出运行，不读取个人真实记录、生产实例或外部模型。

## 源码路径与边界

- `main.py:60–75`：通过 config.remote_memory.enabled 选择远程模式，远程模式不初始化本地正式 memory storage；本地分支独立创建 CyreneStorage 和 ReflectionAuthority。远程 `on_llm_request`、`on_llm_response` 通过 bridge；`on_tool_respond`（1424–1452）在可信 private identity 且非 cron 情况下，仅传递工具已执行后的名称/参数/输出，调用 `queue_receipt` 后返回。没有远程不可达时自动开启本地正式库的路径。插件终止（581–583）调用 close_receipts。
- `remote_memory.py:70–127`：回执开关仅显式 true，内存 task set 最多 32，Semaphore(2) 限并发；每个回调生成 uuid4，新实例没有 recovery API、SQLite 或 pending 数据。尝试 0、1、2、4、8、16 秒退避，截止 60 秒；关闭时取消并清空任务。仅严格匹配 ok、receipt_id、正 event_id、bool duplicate 才算确认。队列关闭或已满时只日志、返回 None。HTTP 408/429/500/502/503/504 与网络/格式错误可尝试；其他 HTTP 响应拒绝。本地身份配置检查发生在初次事件入口；`call` 未再次检查当前本地 allowlist，服务每次鉴权；未来恢复不能复用未验证旧身份。
- `standalone_app.py:375–405`：服务端当前桥接平台和 canonical owner 检查，session 不能为空；tool_receipt 显式开关，在线程中调用 record，不占普通 chat lock；原文清理失败不会否认已提交事件。无生产配置读写。
- `tool_receipts.py`：BEGIN IMMEDIATE 内写 event_stream + tool_bridge_receipts，验证严格 receipt_id、私聊、非 cron、当前 inject_enabled；绑定摘要含 owner/platform/session/name/arguments/output；重复只返回既有匹配事件；输出原文文件独立介质 0600 O_EXCL 和 fsync，但非跨介质原子提交；event_stream 摘要含输出首行/参数，并不证明秘密已脱敏。重复回执不验证原文文件持续存在。正式数据库由服务持有，客户端不能生成服务确认。
- `storage.py:236–411` 创建正式库、表、连接；`docs/R2.3-tool-receipts.md` 已明确内存暂存、关闭或崩溃不保证送达、事件入库时间为送达时间、SQLite 锁和证据目录回退局限。当前没有专用 Outbox 文件可损坏、填满或恢复。
- QQ/ChatUI identity 由 remote_memory.identity 校验私聊、平台/账号及 UMO 路由，返回 canonical owner + platform + session。生产绑定状态和项目权限未验证，不能推出本地应急同步权限。

## 冻结反例（独立进程、合成 SQLite、回环 HTTP）

`frozen_baseline.py` SHA256 固定见 `FROZEN.sha256`，先生成冻结文件再通知开发组；执行时保留 `baseline-observations.json`、`baseline-stderr.log` 和 `baseline.exit`。观察脚本退出 0 代表反例确实复现，不代表这些业务要求已通过。JSON 的 `actual_executions` 是模拟已执行工具回调数，不是实际执行工具；本轮真实外部工具执行 0。传输计数和正式 event/receipt 数直接采样。完全没有新增正式运行代码。

| 用例 | 基线实测/状态 | 明确边界 |
|---|---|---|
| D01 | FAIL：保留端口不监听，1 个回调已接受、真实连接尝试 ≥1 后 SIGKILL(-9)，新进程没有 pending/HTTP | 已接受的合成事件丢失，未获服务确认 |
| D02 | FAIL：实际 LocalChat+LocalHTTPServer 写入 1 event + 对应 receipt_id；子进程收到真实服务端响应但故意暂停消费回执，SIGKILL 后新进程没有 pending/HTTP | 已提交但无法客户端对账，不重复执行工具 |
| D03 | MISSING：1 个断线记录的生产者被杀；两独立 OS 恢复进程均无 pending、无 HTTP | 不存在持久领取能力；不能宣称双进程领取互斥已通过 |
| D04 | FAIL：32 条接受、33rd 拒绝且有日志、HTTP 尝试 32；杀死后 32 条在新进程都不可恢复 | 内存容量已有限，持久容量/字节数/过期策略尚无 |
| D05 | PASS control：真实 tool_receipts.record 原 ID + 同载荷 duplicate，修改 output 同 ID 报 conflict，event=receipt=1 | 服务端正控，不等同本地队列冲突验证 |
| D06 | MISSING local store | 客户端无本地 SQLite 写入，不可用未发生的 ENOSPC 伪造基线失败；候选需实测故障注入 |
| D07 | N/A local persistence：无本地持久 payload；服务协议按已有设计持有输出原文和摘要 | 新增持久风险由候选验证，不宣称已具秘密过滤或真实凭据防护 |
| D08 | PASS existing control：旧测试真实 HTTP offline → commit 响应丢失 → 重发同 ID 只一个 event；另回环短时服务不可监听再恢复 | 超时窗口后及退出恢复缺失，二次断线跨重启需候选复验 |
| D09 | PASS existing server control：原 HTTP 测试拒绝错 owner/session binding/platform 等，原 allowlist 测试通过 | 不能证明撤销后本地恢复拒绝；基线无恢复 |
| D10 | MISSING local store | 无专用 SQLite，不可声称损坏处理通过；候选必须 fail closed |

原基线 shipped controls：`python -B -m pytest -q tests/test_tool_receipts.py tests/test_remote_memory_allowlist.py --disable-warnings` → 13 passed, 4 warnings, exit 0。完整原日志保留。真实 20/60 秒以上、独立双进程恢复互斥、敏感输出禁落盘、空间耗尽和损坏是候选专门验收，不将旧毫秒替身伪称实际长时运行证据。

## Reproduction

在项目冻结资料目录，准备干净的上述基线源码与相同测试环境（Python 3.12 + pytest + 既有依赖）：

```sh
git -C baseline rev-parse HEAD HEAD^{tree}
sha256sum -c FROZEN.sha256
PYTHONPATH="$PWD/baseline" python -B frozen_baseline.py > new-observations.json 2> new-stderr.log
cd baseline
python -B -m pytest -q tests/test_tool_receipts.py tests/test_remote_memory_allowlist.py --disable-warnings
```

重新运行应写新文件，不覆盖冻结证据；随机 UUID、调度次数/耗时会变化。没有真实工具执行、真实凭据、生产数据库或付费 API。仅用本机回环 HTTP 和临时合成 DB。
