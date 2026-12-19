# QQ 私聊试点闸门（脱敏公开副本）

本分支保留 QQ 私聊试点所需的桥接与最终发送前闸门模块：

- `pilot_bridge.py`：隔离项目库桥接与共享进度一次性票据；
- `pilot_gate.py`：共享正文发送前过滤；
- `remote_memory.py`：AstrBot 到独立记忆服务的本地桥接传输；
- `experiments/project_memory_plan/`：项目记忆原语与演练。

脱敏说明：分支不包含个人 QQ 号、平台标识、私有配置与实机回执；桥接默认身份均为占位值，部署时由 `PILOT_*` 环境变量显式注入。该分支尚未接线到公开主线插件入口。
