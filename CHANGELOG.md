# 变更记录

规则：每次改动插件代码都递增 metadata.yaml 的 version，并在本文件顶部追加一条。
任何 CREATE / ALTER / 索引变更还要同步递增 storage.py 的 SCHEMA_VERSION。

## v2.1.3 — 2026-12-19
插件市场审核修复：
1. data_reader.py、storage.py、commitment_entry.py 统一仅从 astrbot.api 导入 logger，移除 logging.getLogger 与 logging.basicConfig 回退。
2. 验证：公开主线相关回归通过；AstrBot 加载、记忆读写与承诺入口初始化通过。

## v2.1.2 — 2026-11-30
recall.py 补跨用户隔离（不改变排序行为，实测十题逐题一致）：
1. auto_facts 专名路 A / A2 补 user_id 过滤
2. event_stream 专名路 B、关键词路、稀有词 df 统计补 user_id 过滤（df 不按用户算会让 IDF 权重失真）
3. embeddings 向量路改 JOIN event_stream 过滤，因 embeddings 表本身无 user_id
验证：注入块级十题 A/B 对照 4/4 完全一致；面板重载成功。

## v2.1.1 — 2026-11-29
正确性修复九项（不改变注入行为）：
1. L2 向量召回补 user_id 过滤，堵住跨用户候选泄漏
2. 删除 __init__ 末尾无条件 page_api = None，页面 API 首次成功注册
3. 归档 SQL 改按用户的相关子查询，「最近 50 条」只在本人范围内比较
4. 删除 L1 时同步清理对应 embeddings，治孤儿向量
5. storage._conn 加 busy_timeout=10s 与 journal_mode=WAL；main.py 内 9 处裸连接统一走它
6. inject_l1 真正读配置，并补进 _conf_schema.json
7. _current_query 实例属性移除，改为 _build_memory_block(user_id, query) 显式传参
8. 删除无调用点的死代码 _rank_l0
9. 注入块超限改为按行切，不再切半行

结构变更：新增 meta 表存 schema_version，SCHEMA_VERSION 由 1 起算为 2。

## v2.1.0 — 2026-11-29 之前
P3 渐淡、双路召回、使用痕迹字段、归档打包等既有功能。
