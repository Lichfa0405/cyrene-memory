# 独立服务模式 · 安装与恢复手册

适用提交：`5dbe712`（`fix/page-api-remote` 分支 tip，含面板注册修复）
验证日期：2026-12-12

---

## 一 · 组成

| 部分 | 位置 | 说明 |
| --- | --- | --- |
| 插件（客户端） | `AstrBot/data/plugins/astrbot_plugin_cyrene_memory` | remote 模式下不计本地库 |
| 独立程序 | `<CYRENE_HOME>/app` | `standalone.py`，监听 `127.0.0.1:8765` |
| 数据目录 | `<CYRENE_HOME>/data` | 内含 `cyrene_memory.db`、`core.db` 的 bind mount |
| 服务 | `cyrene-standalone.service` | `Restart=always` |
| 令牌 | `/root/.cyrene_bridge_token` | 由 systemd 与环境变量注入，不入库不入仓 |

## 二 · 安装步骤

1. 建目录与挂载（**不能使用软链接**，程序启动即拒绝）

```
mkdir -p <CYRENE_HOME>/data
touch <CYRENE_HOME>/data/cyrene_memory.db <CYRENE_HOME>/data/core.db
mount --bind <生产库>/cyrene_memory.db <CYRENE_HOME>/data/cyrene_memory.db
mount --bind <生产库>/core.db        <CYRENE_HOME>/data/core.db
# 写入 /etc/fstab 才能重启后仍成立：
# <源> <目标> none bind 0 0
```

2. 配置 `cyrene.prod.json`

```json
{"owner_user_id":"<QQ>",
 "astrbot_bridge":{"enabled":true,"platform_id":"093",
                   "platform_ids":["093","webchat"],
                   "sender_id":"<QQ>","sender_ids":["<QQ>","astrbot"]}}
```

3. systemd 单元（`Environment=` 里放令牌，文件权限 600）

4. 插件配置 `data/config/astrbot_plugin_cyrene_memory_config.json`

```json
"remote_memory": {"enabled": true, "endpoint": "http://127.0.0.1:8765",
                  "platform_id": "093", "platform_ids": ["093","webchat"],
                  "sender_id": "<QQ>", "sender_ids": ["<QQ>","astrbot"]}
"owner_user_id": "<QQ>"
```

   注意 `sender_ids` 必须写，缺了它新建 ChatUI 会话会被判「这个入口没有授权使用记忆服务」；
   `astrbot` 这个别名只在 `webchat` 入口生效，其它平台用它会照样被拒。

5. 令牌注入：生产 AstrBot 由守护脚本用 `screen` + `bash -l` 拉起，
   `.bashrc` 对非交互 shell 会 `return`，因此**写 `/root/.profile`**。

## 三 · 验证清单

- `systemctl is-active cyrene-standalone` → active；`ss -ltn | grep 8765`
- 桥接鉴权：授权平台 200、非白名单平台 403
- `/cyrene_profile` 读回、`/cyrene_commit` + `/cyrene_confirm` 写入
  `core.db.memories`（`idempotency_key` 以 `commitment-confirm:` 开头）
- 面板：AstrBot 页面接口 `/{PLUGIN}/page/l1` 200；`raw_logs` 随对话增长
- 页面改写：改 L0 后 `updated_at` 变化，QQ 读回新值

## 四 · 回滚

1. 插件配置把 `remote_memory.enabled` 置 `false`，重载插件
2. 插件立即回本地模式，读的是同一份库文件，**切换后新增记录全部保留**
3. 独立程序可 `systemctl stop cyrene-standalone && systemctl disable cyrene-standalone`

## 五 · 已知坑位

1. **schema 未声明的配置键会被清掉**：`owner_user_id`、`platform_ids` 都踩过。
   新增配置必须先加 `_conf_schema.json`。
2. **remote 分支曾漏注册页面 API**：`__init__` 提前 return 会跳过注册，
   面板会停在切换那一刻。已在 `5dbe712` 修正。
3. **部署覆盖手改**：整体 `tar` 覆盖插件目录会把补丁冲掉，
   以分支为唯一源码源，不手改生产文件。
4. **身份是三要素，不是两要素**：平台（`platform_ids`）、
   发送者（`sender_ids`）、会话。ChatUI 新建会话的发送者会变成 `astrbot`，
   只认 QQ 号就会被拒为「这个入口没有授权使用记忆服务」。
   注意：发往独立程序时仍用规范账号，避免记忆主体分裂。
5. **写入落点**：承诺与事件在 `core.db`（`memories` / `events`）；
   对话原料在 `cyrene_memory.db.raw_logs`。插件 `l0/l1/l2` 三表在 remote 模式下不参与业务。

## 六 · 恢复演练记录（2026-12-12 19:20）

- `umount` 两库后 `mount -a`，fstab 生效，挂载数 2
- 重启 `cyrene-standalone` → active，桥接 200
- 数据未丢：`raw_logs` max 3942、L0 改写值保留、`core.db.memories` 268 条
