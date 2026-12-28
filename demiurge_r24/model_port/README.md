# R2.4-03 · 单模型配置与调用适配器（待独立复核）

基线 22c6c22。允许路径为 components/demiurge/model_port/ 和 components/demiurge/tests/test_model_port.py。其余文件只读。仅交付独立组件和离线契约测试。禁止修改宿主、作业状态机、真实配置或自动调用外部服务。

## 使用边界

Linux Python 3.12，仅标准库。此分支独立于 R2.4-01 和 R2.4-02，未改变现有入口。根目录离线检查命令如下。

```sh
python -B -S -m components.demiurge.model_port components/demiurge/model_port/example.json
python -m pytest -q -o addopts= components/demiurge/tests/test_model_port.py
```

CLI 仅检查格式，即使配置 enabled 为 true 也不读取环境变量或发包。参考现有部署的接口形状，固定 DeepSeek、deepseek-flash 和 HTTPS 目标，不接受自定义地址、代理、重定向、明文密钥配置、备用模型或工具。真实可用性及费用未验证。设置文件只来自管理员可信路径。升级模型目录需要修改并重新评审允许列表。

- load(path) 返回不可变 Profile。bind(profile, secrets, allow_network=True) 同时要求配置开启及受信宿主显式许可。secrets 是宿主提供的映射，只取固定变量。不要记录客户端对象、参数、异常栈局部变量或密钥。这两个开关仅控制模型可用性，**不构成任何记忆外发许可**。本版无生产调用入口，不得用合成目录承载真实数据。
- 返回配置片段和单客户端映射，供既有 thinker.build 使用。授权范围、派发前检查、总截止、用量费率及作业租约继续由宿主或 Thinker 管理。禁止合入其他备用配置或由用户消息指定调用目标。接线前必须另行复核材料及供应商授权、撤权语义、实机超时和计费。
- 仅文本非流式调用。请求和响应体各限 1 MiB。成功返回 content，诊断只留状态码、结束原因和白名单 token 计数。length、content_filter 交现有 Thinker 判失败。未提供或不自洽的用量不强行补零。费用为可选估算，未带入线上价格。现有 Thinker 的费用算法与 EXP-02 仍独立。
- 不自动重试。发送开始后的传输失败和无法确认的响应标记 outcome_unknown。等待超时按未知保守处理，取消、超时会阻止尚未通过最后检查的请求，但不能保证中止已开始的底层线程、DNS 或供应方处理。返回迟到不会采纳，不能据此推断未扣费。此标记属于尝试诊断，不改变已有作业状态机。
- 退回时撤下该独立模块及测试即可，无安装、迁移、宿主配置或用户数据变更。

## 开发侧验证记录

Python 3.12.16。执行 python -m pytest -q -o addopts= tests components/demiurge/tests，1137 passed，其中新增 58 项。ruff check components 通过。HTTPResponse 从内存字节解析，替换 HTTPSConnection，未建立实际连接。包含禁用双开关、缺密钥、错误配置、重定向、限流、协议异常、取消、超时、截断、用量缺失、工具拒绝、档案脱敏与派发拒绝。使用合成 SQLite 的实际 Thinker 手动路径验证正常完成和非 stop 失败。

一次性副本叠加 #17 的 3f7ec1c，两个测试文件合计 69 passed。另在该副本用 #17 合成目录先入队旧模型作业，换入本模块和内存 HTTP 替身再提交新作业。旧作业 failed，新作业 completed，替身仅收到一次调用，合成材料库字节不变。未启用 #17 CLI 的真实模型模式。

独立对照 #14 的 3e1dca6 和 #15 的 c38290d，未引入分支依赖。合成敏感任务无供应商许可、只有供应商许可、同时有敏感授权三种计划候选数为 0、0、1。虚构 CNY 每百万命中、未命中、输出费率依次为 1、2、3；i 从 0 到 99，用量依次 i、2i、i+1，将每条重复一次交 EXP-02，100 组去重结果与现有 Thinker 估算相符。此对照未覆盖极值精度、真实价格或在线路由。
