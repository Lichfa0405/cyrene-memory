# R2.0-03 · 德谬歌只读记忆接入

基线：公开 Memory PR #20 `63cf48b592208a9488b4fd08670b1f78b6efe50c`；不迁移、合并或改写业务记忆库。延续 R2.0-02 的独立模型、显式备用模型、独立思考档案和默认关闭机制。这是隔离候选，不代表真实用户记忆已验收。

## 启用范围由服务端配置，不由模型决定

最小合成示例（默认关闭）：

```json
{
  "thinker": {
    "enabled": false,
    "model": "default",
    "timeout_seconds": 30,
    "retrieval": {"max_rounds": 3, "max_items": 30, "max_chars": 12000},
    "scopes": {
      "demo-scope": {
        "sources": ["event", "l0", "l1", "l2", "task", "relationship"],
        "since": 0,
        "until": 4102444800,
        "projects": {
          "fixture-project": ["event:1", "l0:1", "l1:1", "l2:1", "task:1", "relationship:self"]
        },
        "links": {"l2:1": ["event:1"]}
      }
    }
  }
}
```

上例仅用于合成库，不能直接复制到真实记忆。原始事件使用 `event_stream`；L0、L1、L2、任务、关系分别来自现有业务表。关系的引用 `relationship:self` 始终绑定服务端当前属主。原表缺少完备的稳定项目 ID 和 L2 → 原事件外键，故使用由服务端验证的明确项目 ID / 来源引用映射作为授权范围；另行核验 L2 与原文的关联再放入 `links`，没有关联不能臆造。查询不接受根据标题或同名项目推断授权，未批准来源或其他主体不返回。旧显式 event_ids/task_ids/since/until 范围保留。EverOS 尚未接入自主查询，后续通过单独只读适配器及授权表扩展，不套用虚构来源。

面板可在授权范围内缩小来源、项目和时间，模型只收到本次实际提供的证据和已允许的查询条件。追加检索最多三轮（首批材料另算），默认每次最多三十条材料、一万二千证据字符；无新增材料或重复查询时停止。不得执行 SQL、读取文件路径、调用外部执行器或自动更改记忆、任务或人格。模型输出的引用需与当次已经发送的材料逐一匹配；已存在的总结不等于原始事实，模型推断与未验证假设需要单独呈现。敏感字段过滤发生于发送前，规则过滤不能证明覆盖全部未知秘密；真实数据前仍须管理员审核和单独许可。

## 接口

所有接口仅限独立面板原有本地认证路由 `/astrbot_plugin_cyrene_memory/page/thinker_*`；桥接或模型工具不能直接调用。

- `GET thinker_status`：当前可用范围及 `scope_options`（只含可选来源/项目、时间范围），`limits` 提示预算。
- `POST thinker_submit`：`{request_id, scope_id, question, system_prompt?, filters?}`；可选 `filters` 中 `sources`、`project`、`since`、`until` 仅可缩小 server scope，不扩权。
- `GET thinker_runs?page=1` / `GET thinker_result?run_id=...`：历史与本次实际检索、证据引用、尚未确认的内容、模型与各次用量、费用；未知用量或费用保留未知，不当作零值。
- `POST thinker_cancel`：`{run_id}`；已结束的作业不可被迟到响应覆盖。取消不能证明已发往模型端的 HTTP 请求已经终止，也不能免除已经发生的费用。重启保留历史，未完成作业标记中断，不自动重发。
- `POST thinker_probe`：沿用 R2.0-02，仅请求固定连接探测短句、不读记忆；真实端点探测可能付费。

模型自主追加检索使用结构化回复而非外部工具：`{"action":"query","query":{"keyword":"...","from_ref":"l2:1"}}`（条件可选，受 scope 约束）。最终回复 `{"action":"final","reason":"依据","conclusion":"结论","unknown":"待核查","refs":["event:1"]}`，另可附冲突、建议和假设；编号由程序核验。检索动作与引用核验的详细限制以实现和测试为准。

## 隔离复跑

使用全新临时目录和验证过的 Core `e053e330fcfae5580cab304b16649bc54560533d`。全程合成资料、模型替身，不输入生产路径或密钥。Python 3.12。

```sh
python -m pip install pytest==9.0.2 'cyrene-mind @ git+https://github.com/Lichfa0405/cyrene-mind.git@e053e330fcfae5580cab304b16649bc54560533d'
python -m pytest -q tests/test_thinker*.py tests/test_r203*.py
python -m compileall -q thinker standalone_app.py
node --check standalone_dashboard.js
python tests/thinker_r203_demo.py
python tests/r203_regression_compare.py /path/to/clean-pinned-baseline --output-dir /tmp/r203-regression
python -m pip install playwright
python -m playwright install chromium
python tests/thinker_r203_demo.py --screenshots --output-dir /tmp/r203-screenshots
```

如环境自带 Chrome/Chromium，可通过 `--chromium /path/to/chromium` 指定实际二进制；不要用未知远程浏览器或生产面板。截图从同一个真实合成服务生成，不能证明真实模型的推理能力。后续验收须另行批准真实数据范围和模型调用。关闭 `thinker.enabled` 并重启独立服务即可停用此候选的思考入口，记忆库无需迁移。不要自动删除既有 `thinker.db`。

实际开发与复跑证据见 [隔离验收回执](R2-thinker-memory-access-receipt.md)。
