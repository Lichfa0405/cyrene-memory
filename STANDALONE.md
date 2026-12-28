# Cyrene Memory 本地独立试用

> 宿主安装与接口留在此仓。修改德谬歌逻辑前请阅读[开发导航](docs/repository-map.md)。

独立程序沿用私有插件生产基线 `170a2ec` 的记忆处理器和数据格式，使用 Cyrene Mind Core `e053e330`。浏览器连接本机程序。单个安装只对应一个用户，两个窗口各有自己的会话，并使用同一份长期记忆、项目进度和承诺。

## 启动

用 Python 3.12 建一个专用环境。下面假设 `cyrene-mind` 位于插件检出的同级目录，并已检出 `e053e330`。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install ../cyrene-mind
.venv/bin/python standalone.py --config cyrene.local.json
```

打开终端显示的完整链接。每次启动都会生成新链接，原窗口可用新链接重新打开同一会话。程序只监听 `127.0.0.1`。进程用 Ctrl+C 停止。

`cyrene.local.json` 示例，把地址和型号改成自己的。API Key 放在环境变量 `CYRENE_MODEL_API_KEY` 中。

```json
{
  "models": {
    "default": {
      "model": "你的模型名称",
      "base_url": "https://你的模型服务地址/v1",
      "system_prompt": "你的常用对话设定"
    }
  }
}
```

如果只验记忆面板和承诺，可以省略 `--config`。可用命令见 `/help`。普通聊天需要模型，会把相关记忆和最近的会话内容送到配置的模型服务。

## 用旧数据副本复核

用单独目录放 SQLite 一致性备份，通过 `--data-dir` 选中它。目录中的 `cyrene_memory.db` 存放插件记忆，`core.db` 存放 Core 记忆及承诺。可选的 `livingmemory.db` 用于只读兼容。需要导入旧归档时，把该用户的 `archives/` 放在同一目录。程序会写入这份副本，日常试用请选属于自己的数据备份。

配置中的 `owner_user_id` 设为插件记忆库中的原用户 ID。导入 Core 旧库时，将 `subject_id` 设为原授权映射里的主体 ID。旧归档如需原有过滤规则，可以在配置的 `memory.livingmemory_compat` 里填回原有映射与别名。无备份时程序会创建空库。

向量和反思默认关闭，可分别在 `memory.embedding`、`memory.reflection` 按原插件配置启用。反思主备模型 ID 对应 `models` 中的键。授权私聊回忆与 Core 影子可用 `memory.core_recall_pilot_enable` 和 `memory.core_shadow_enable` 启用。所有本地访问都使用独立版自己的私聊身份映射。

## 验收

1. 在一个窗口用 `/cyrene_remember preference|样品名|木棉` 记一条。打开第二窗口，用 `/cyrene_profile` 查，再在普通对话中问样品名。
2. 用 `/cyrene_commit 我计划周六核对样品清单` 登记。确认前用 `/cyrene_commitments 样品` 查空，再用 `/cyrene_confirm <候选ID>` 确认。
3. 在记忆管理页改一条画像，重启。打开新启动链接，核对画像更新和已确认承诺仍在，并核对承诺带有原登记会话的出处。
4. 在窗口 A 对话中创建项目进展，再去窗口 B 更新。管理页中应只有这项任务的一条最新记录。模型需要支持工具调用。

自动化用例以真实本机 HTTP、临时数据库和本地模型替身验证。插件回归可用 `.venv/bin/python -m pytest -q tests` 运行。

## 项目交接试用

为每个项目使用一个能区分的任务标题。交接时使用原有标题更新任务，记下下一步、当前进度、卡点、目标和已确认的资料绝对路径。新会话可主动调用 `cyrene_search`，用 `scope=tasks` 只查项目交接。试用可从网页写入「C 语言复习」的下一步，回 QQ 问「明天 C 复习下一步」，再用 C++ 或英语项目检查是否串项。

同一安装的授权用户共享任务表。任务标题用于定位交接记录，项目文件和完整对话由原工作区及会话管理。

项目标题明确时，默认检索会优先返回对应的当前交接，例如「明天 C 复习下一步 1/5」。需要回看旧内容时，可以用 `scope=l1` 或 `scope=l2`。找资料可以在问题里放文件名、交接记录里的完整路径，或问「备考计划在哪」。有多份同名资料时，用目录或项目标题指定其中一份。

## 让 AstrBot 使用同一套记忆

此版本可以在同一台 Linux 主机运行两份代码。独立程序负责记忆和数据库，AstrBot 在 QQ 私聊里通过接口查询、注入和保存记忆。QQ 的回复模型及其他插件继续由 AstrBot 管理。

1. 给独立程序和隔离 AstrBot 配置同一个环境变量 `CYRENE_ASTRBOT_BRIDGE_TOKEN`。用 `python3 -c 'import secrets; print(secrets.token_hex(32))'` 生成一次，将值存入本机两边的服务环境。浏览器启动链接里的临时凭据用途不同。
2. 在独立程序的本地配置中，设置 `owner_user_id` 为原记忆库的 QQ 用户 ID，并加入以下配置。这里的 `platform_id` 是 AstrBot 的平台实例 ID。

   ```json
   {
     "owner_user_id": "QQ账号ID",
     "astrbot_bridge": {
       "enabled": true,
       "platform_id": "QQ平台实例ID",
       "sender_id": "QQ账号ID"
     }
   }
   ```

3. 在隔离 AstrBot 使用此提交的插件代码，开启插件配置中的 `remote_memory`，填写相同的平台实例 ID 和私聊账号 ID。地址默认 `http://127.0.0.1:8765`。每个 AstrBot 实例只启用一份 Cyrene Memory 插件。两边如果用了不同容器，先用同一网络命名空间的隔离环境试用，本版本的接口只绑定本机回环地址。
4. 在 QQ 创建一条项目进度，网页打开「记忆管理 → 任务」核对。在网页对话中更新该项目，重启独立程序后回 QQ 查询。再验证未授权账号与群聊拿不到私聊记忆。独立程序停机时，QQ 保留普通聊天，记忆命令应提示暂时不可用。

转接开启后，AstrBot 插件由独立程序提供记忆注入、对话与工具记录、记忆工具和承诺命令。管理页直接使用独立程序的浏览器入口。授权私聊的 Core 策略直出仍限于单个入口，开启桥接时该策略分配给授权 QQ 私聊。浏览器和 QQ 可以查到同一份已确认承诺，待确认候选仍须由原入口确认。使用独立程序的数据副本完成试用后，再由项目所有者决定是否切换生产。

### R2.5-00 隔离德谬歌宿主候选（默认关闭）

`demiurge_r24` 是独立隔离试点配置，默认关闭。普通聊天、原 `thinker` 配置与原档案不变。试点只能在负责人另行授权的独立宿主中，显式绑定冻结的只读 DELETE SQLite 快照和新私有档案目录。本阶段拒绝直接读取 WAL 源，拒绝旧/新 thinker 同时运行、自动反思、自动计划和隐式模型联网。详见 [隔离宿主接入与验收](docs/R2.5-00-host-preparation.md)、[默认关闭的配置实例](docs/r2500-standalone.example.json) 和 [组件同步来源清单](docs/R2.5-00-component-sync.md)。不要把试点配置直接应用于生产实例。
