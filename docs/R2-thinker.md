# R2.0-01 · 德谬歌手动思考候选

[设计任务](https://github.com/Lichfa0405/cyrene-mind/blob/988d625a5b908def27c88b6fbaf093e3a5a3a66a/docs/engineering/r2-project.md) · 基线 acd3869 · 仅限独立服务隔离试验

## 先看演示

使用独立虚拟环境，Python 3.12，安装与基线匹配的 Core。以下命令在本分支根目录运行。若已有同提交的本地 wheel 可直接安装该 wheel。

```sh
python -m pip install pytest "cyrene-mind @ git+https://github.com/Lichfa0405/cyrene-mind.git@e053e330fcfae5580cab304b16649bc54560533d"
python tests/thinker_demo.py
```

打开终端打印的本机 dashboard 链接，选择「德谬歌」，输入“为什么上次改了方案，后来上线了吗？”。脚本使用临时目录与两条合成事件。回答固定为按需加载和上线情况未知，目的是展示界面和核对引用流程。关闭进程后临时数据清空。勿分享带令牌的地址。

## 运行方式

真实入口沿用 standalone.py。默认无 thinker 配置。只有 enabled 为 JSON 布尔值 true、模型别名存在、范围有效且档案可以初始化时才装配。以下为独立测试实例中的局部配置示例，default 指向该实例本地协议替身。切勿直接套到真实资料目录或生产端点。

```json
{
  "thinker": {
    "enabled": true,
    "model": "default",
    "timeout_seconds": 30,
    "scopes": {
      "demo": {
        "event_ids": [1, 2],
        "task_ids": [],
        "since": 0,
        "until": 4102444800
      }
    }
  }
}
```

范围以服务端清单、owner_user_id 和闭区间 Unix 秒共同过滤，任务使用 updated_at。每个范围最多 20 条，单条引文最多 2000 字符，序列化请求正文上限 16000 字符。问题限 1000 字符。超出证据容量会失败，缺少全部材料返回依据不足。仅有部分项目匹配时，只能依据返回的片段作答。模型调用会向配置端点发送问题及匹配节选，演示和测试均用替身。

仅独立面板可访问 page/thinker_status、thinker_submit、thinker_runs、thinker_result。用户问题和确认引用的节选会随结果保存在本机私有目录的 thinker.db，按主体隔离。未提供 token 用量时为未知。业务库使用只读连接。档案不自动回写、反思、同步或派单。引用核验只验证编号存在，需人工检查论断是否受原文支持。

同一数据目录只运行一个独立服务。重复 request_id 与同样问题、范围复用编号。只允许一项推理在途，超时后不接收迟到答案，底层调用结束前继续占位。重启将未完作业标为 interrupted，不自动重试。停用时将 enabled 设为 false 并重启该隔离实例，档案保留。停用不能撤回已发出的网络请求。

## 验收与交接

```sh
node --check standalone_dashboard.js
python -m compileall -q thinker standalone_app.py
python -m pytest -q tests/test_thinker.py tests/test_thinker_http.py
python -m pytest -q tests
python -m pip install playwright
python -m playwright install chromium
python tests/thinker_demo.py --screenshots
```

- 单测检查默认关闭、库文件别名、范围越界、只读连接、重复提交、无效引用、工具请求、重启回看和迟到结果。
- HTTP 测试使用真实回环服务器，先证实桥接 stats 成功，验证 bridge page 不可访问思考接口。模型替身停在屏障时，prepare 与 stats 必须先完成。
- 截图命令使用真实本机页面与固定答复，预期生成 thinker-desktop.png 和 thinker-mobile.png。仅供隔离验收，勿提交个人数据或令牌。
- 记录实际版本、测试退出码、耗时、截图、与原基线差异后再判定是否进入下一阶段。工作流仅面向本候选分支。未验证的运行结果不得当作已通过。

本阶段没有生产迁移、远程窗口唤醒、定时任务或自动执行。进入真实环境前仍需评审资料可见期限、模型端点与档案留存。
