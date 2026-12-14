# 任务交接：只改点名的段（离线实验）

**修订号防旧稿覆盖，不防新稿漏段。** 在 [#3 的固定版本](https://github.com/Lichfa0405/cyrene-memory/blob/b16c795cd202dc56dcfff3a245d1aceb43ce11b4/storage.py#L812-L852)，
`update_task_if_current` 接受的是完整摘要。只改状态时，省略 `summary` 或传
`None` 会保留摘要；传 `"复核完毕"` 会覆盖其他段，传 `""` 会清空全部。
[旧工具入口](https://github.com/Lichfa0405/cyrene-memory/blob/b16c795cd202dc56dcfff3a245d1aceb43ce11b4/main.py#L1749-L1770)
仍按标题调用 `upsert_task`，不核对修订号。本实验不改这两个入口或数据库。

## 合并契约

```python
from experiments.handoff_segments import merge_handoff_sections as merge

old = "旧备忘，含换行和空格  \r\n"
a = merge(old, {"进度": "已初读", "卡点": "缺样例", "下一步": "复核"})
b = merge(a, {"进展": "已补样例", "阻塞": None})
assert b == merge(old, {"进展": "已补样例", "后续": "复核"})
assert merge(b, {"进展": None, "下一步": None}) == old
```

- 示例段名为 **进展、阻塞、下一步**，别名依次为 **进度、卡点、后续**。
  未传的段不动；只有显式传入的 `None` 才清该段。空串、空白、未知名字、
  非文本值、同段不同值（含清除与赋值并存）整次报 `ValueError`，不生成部分更新。
  相同值可合并。输入若来自 JSON，调用者须在转字典前检查原始重复键。
- 旧自由文本原样保留，不靠冒号、关键词或 JSON 外观拆段。新增段写在末行
  `[cyrene-handoff/v1] ` 后的 JSON 对象里；段内容中的换行按 JSON 转义。
  实际变化才输出规范名；无变化原样返回，删完所有段恢复旧文本。
- 行首 `[cyrene-handoff/` 为保留标记。损坏、未知版本或多段尾标记一律拒绝。
  合法标记和旧文中逐字相同的示例无法只凭字符串区分；接入前须确认格式归属，
  不批量猜测或自动迁移旧数据。示例格式不是数据库契约。

## 如何与条件写配合

1. 用已授权的主体和稳定任务编号读取、复核同一份快照。只把该快照的摘要交给
   `merge`；若旧库摘要为 SQL NULL，可用空串计算，无变化就跳过摘要写入。
2. 将合并后的**完整字符串**与**该快照的原修订号**一起交给条件写。合并失败
   不写；遇到 `conflict` 重新展示差异并复核，不套用新版本号重试，不退回标题写。
3. 不能用这个纯函数证明身份、解决并发或保证旧客户端不覆盖；没有接入真实 AstrBot。

## 复现

在仓库根目录运行 `python -m unittest discover -s tests -p test_handoff_segments.py -v`。
只依赖标准库，覆盖 10 项合成回归。另用 #3 的 `b16c795` 和临时 SQLite 做了对照：
以同一快照分别生成“清阻塞”和“改进展”两稿，第一稿提交后第二稿返回
`conflict`；重开库仍保留旧备忘、进展和下一步。直接提交裸串则会覆盖整份摘要。
