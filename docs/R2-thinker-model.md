# R2.0-02 独立模型接入与隔离验收

基线 34575b3。沿用 [手动思考](R2-thinker.md) 的只读快照、独立 thinker.db、单一在途作业和本机面板认证。默认关闭，不新增调度、自动写回、外发工具或生产迁移。

## 隔离接入

保留准备区原始配置与合成库，另建候选工作树和隔离配置副本。先运行替身测试。以下为合成示例，默认关闭。启用前保留准备区真实的五组 scope 清单、合成主体和时间范围，勿把示例 ID 用到其他库。

```json
{
  "thinker": {
    "enabled": false,
    "model": "review-primary",
    "models": {
      "review-primary": {
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com/v1",
        "api_key_env": "CYRENE_MODEL_DEEPSEEK_KEY"
      }
    },
    "timeout_seconds": 45,
    "request_timeout_seconds": 35,
    "system_prompt": "依据原文区分当时的要求、后来的改变与实际执行结果。缺少回执时说明未知。",
    "scopes": {
      "demo": {"event_ids": [1,2], "task_ids": [], "since": 0, "until": 4102444800}
    }
  }
}
```

也可将 thinker.model 设为已有 models 中的别名并省略 thinker.models。使用配置副本，普通聊天客户端不改变。独立别名不能与现有别名重名。只允许服务端设置端点与环境变量名。密钥经受保护的进程环境注入，不接收页面传入的令牌。远程缺密钥时不发送请求。不要将生产环境文件整体拷入试验区。

本机面板「调整思考提示词」用于临时修改本页后续请求，刷新恢复配置。每次归档仅保留提示词摘要，原文不写入档案。请求编号相同而问题、范围或提示词不同会拒绝。模型只收到本轮指令、问题和匹配片段，回复须满足原有 JSON 与引用约束。没有工具能力。

## 探测与降级

POST page/thinker_probe 只接受 request_id。手动确认后真实发送固定短句，不附加记忆和提示词，不走备用。成功要求主模型回复 OK。该操作会消耗调用额度。失败不代表网络一定不通，模型偏离格式也会失败。不得在未授权时点测外部端点。

可选 thinker.fallback_model 指向已获准处理同一材料的另一别名。省略则不转发。主模型返回 HTTP 429、500、502、503、504 且在总等待期限内时最多尝试一次备用。两个端点可能收到相同材料，需先核对信任范围。无网络响应、密钥错误、截断、无效引用或超时不自动重发。降级状态在本机作业详情显示，未接 QQ 通知。已发出的 HTTP 请求可能稍后结束，期间保留作业占位。

归档中的 model 为配置主模型，actual_model 为末次尝试返回的型号或配置值，attempts 记录各次尝试的可用字段。每次可记录 HTTP 状态、整数秒 Retry-After、请求和响应编号、finish_reason、耗时与 token 计数。未将原始错误正文写入档案。顶层 usage 只对应末次尝试。超时后迟到的用量不补写，费用以服务商账单为准。

可在 thinker.rates_per_million 下按别名设置每百万 token 的费率。每项必须有三字母 currency 和数字 output，输入部分选择 input，或同时设置 hit 与 miss。后者需要服务商返回 prompt_cache_hit_tokens 和 prompt_cache_miss_tokens。没有完整费率或计数就不估算，不将未知视为零。

## 复验与交付

在隔离实例、项目根目录、已安装匹配 Core 的环境中执行。

```sh
python -m pytest -q tests/test_thinker.py tests/test_thinker_http.py tests/test_thinker_provider.py
python -m compileall -q thinker standalone_model.py standalone_app.py
node --check standalone_dashboard.js
python tests/thinker_demo.py --screenshots
python -m pytest -q tests
```

1. 先跑固定答复演示，检查本机探测、提示词、引用和历史。替身结果只证明接线。使用同一环境与基线比较全量失败集合。
2. 经使用者授权调用后，先测试主模型连接，再用五组材料各跑一次。逐项记录状态、原文依据、未知项、误召回、主体与时间隔离、耗时、用量和可用费用。确保异常处理测试只在替身上模拟。
3. 检查业务库前后内容、模型等待期间的桥接与普通聊天、关闭开关和历史恢复。仅提交脱敏回执。不得公开带令牌链接、密钥或个人记忆。
4. 本轮不接生产。关闭 thinker.enabled 并重启隔离实例可停用。未确认前不进入真实记忆验证。
