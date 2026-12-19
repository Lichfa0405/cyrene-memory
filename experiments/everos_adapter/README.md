# EverOS 可关闭适配（公开评审候选）

默认关闭的只读适配层：把一组可选查询路由到 EverOS，默认不写入；未命中允许列表、未绑定路线或 EverOS 不可用时，保留原 Cyrene 路径。本目录不包含真实会话标识、聊天原文、生产配置、旧档或实机证据；验收与测试全部使用合成数据。

## 保留能力

- 来源路由：课程要求、当前进度、历史统计、共同经历、歧义更新与普通闲聊分开处理；普通闲聊不检索、不注入。
- 稳定映射与去重：按 `kind + project + 来源 ID` 存映射，文档按内容 sha256 复用；旧 doc_id 失效时先在项目内按标题/来源名重新定位（`relocated`，零写入），找不到且允许写入才重新导入（`reuploaded`）；经历写入前按会话对账，已有记录直接 `reconciled_existing` / `reused`，空记录也不重复追加。
- 精确会话与路由绑定：配置 `session_routes` 后按精确会话 ID 放行指定路由，覆盖前缀允许列表，默认拒绝；跨路由请求返回 `route_not_allowed`，零 EverOS 调用、零注入、零写入。
- 默认关闭与只读保险：`AdapterConfig.enabled=False`、`writes_enabled=False`；非 `everos-test-` 前缀（或未绑定会话）默认不进入适配。
- 停服、空结果与超时回退：EverOS 返回连接错误/5xx、返回空内容，或超过 `query_timeout_seconds`（默认 2 秒，JSON 显式配置优先，其次 `EVEROS_ADAPTER_TIMEOUT`，再默认值）时，当前请求不注入 EverOS 结果，继续走原 Cyrene 记忆链；查询在工作线程中执行并按明确上限等待，慢查询不会阻塞同一 AstrBot 进程里的其他会话。该上限约束当前请求的回复等待；已经开始的后台查询可能继续到自身超时，现阶段应保持小范围只读使用。
- 真实入口接线：`standalone_app.py` 读取本地配置中的 `everos_adapter` 并挂到插件；`main.py` 的 `on_llm_request` 在启用时注入上下文或直出澄清，空结果/超时/失败时继续原路径。JSON 中自定义的 `cyrene_db` 与 `source_map_path` 优先，缺省时才使用数据目录里的默认路径；默认配置不存在时完全不加载。

## 本地合成配置示例

在本地 standalone 配置中加入以下字段（所有值均为占位示例）：

```json
{
  "everos_adapter": {
    "enabled": false,
    "writes_enabled": false,
    "base_url": "http://127.0.0.1:18975",
    "query_timeout_seconds": 2.0,
    "allowed_prefixes": ["everos-test-"],
    "session_routes": {
      "session-course-demo": ["course_requirement"],
      "session-experience-demo": ["experience"]
    },
    "course_aliases": {
      "课程甲": {
        "course_id": "course-demo",
        "project_id": "course-req",
        "requirement_path": "samples/course_requirements.txt"
      }
    }
  }
}
```

## 公开测试

```bash
python -m pytest -q tests/test_everos_adapter_regression.py experiments/everos_adapter/test_adapter.py tests/test_everos_hook_synthetic.py tests/test_standalone_everos_config.py
```

测试使用内存/临时目录与 fake EverOS client，覆盖默认关闭、普通会话零调用、同名文件不互撞、写入关闭跳过、失效映射重定位/重导、经历对账去重、歧义澄清零写入、精确会话与路由绑定（默认拒绝、跨路由零调用）、停服回退，以及主入口的注入、澄清直出与回退。
