"""第四层 · 基线测量：用现系统的真实路径跑十条固定测试题。

现系统的真实路径（main.py _recall_l2 / _recall_l1）：
  1. 先做向量检索（余弦 > 0.4，取前 8）
  2. 向量有命中 → 只返回向量结果
  3. 向量没命中 → 才退回关键词 LIKE

本脚本照这个顺序复现一遍，不发明新逻辑，因此量出来的数字就是线上真实水平。

用法：python3 baseline_recall.py
产出：每条题的命中档位（命中/沾边/未命中）+ 命中原因，末尾给总数。
"""
import asyncio
import json
import os
import sqlite3
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from embedding_engine import EmbeddingEngine, blob_to_vector, cosine_similarity  # noqa: E402

DB = os.environ.get("CYRENE_DB", "/root/astrbot-data/data/plugin_data/astrbot_plugin_cyrene_memory/cyrene_memory.db")
CFG = "/root/astrbot-data/data/config/astrbot_plugin_cyrene_memory_config.json"
USER_ID = "100000000"

# 十条题：问句 + 判定标记（答案里必须出现的字符串，任一出现算该题可判定）
QUESTIONS = [
    ("openlist 从哪个地址进、什么端口？", ["5244"]),
    ("dsh web 的端口和代理怎么配？", ["3080", "7890"]),
    ("端口 6185 是干什么的？", ["6185"]),
    ("记忆插件的线上运行副本在哪，改完怎么才算生效？", ["astrbot_plugin_cyrene_memory"]),
    ("上一次 HTTP 401 是为什么出现的？", ["401"]),
    ("反思一次都没跑那次，卡在哪一步？", ["15 条", "15条", "门槛"]),
    ("我的行政班和学号是什么？", ["DL000000", "2026000000"]),
    ("服务器升级策略是怎么定的？", ["测试版"]),
    ("能少写就少写具体指什么？", ["复用现成", "照抄"]),
    ("昔涟日报几点推送、几点自检，DSH 观察台数据从哪儿读？", ["06:30", "6:30", "04:01", "dsh-home"]),
]


def tokens(q):
    import re
    out = re.findall(r"[A-Za-z0-9_\.\-]{2,}", q)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", q):
        out.append(seg)
    return [t for t in out if t not in ("什么", "怎么", "哪一步", "我吗")][:6]


async def main():
    cfg = json.load(open(CFG, encoding="utf-8-sig"))
    eng = EmbeddingEngine(cfg.get("embedding", {}))
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    embs = {}
    for rt in ("l1", "l2"):
        embs[rt] = {r["record_id"]: blob_to_vector(r["vector"]) for r in
                    conn.execute("SELECT record_id, vector FROM embeddings WHERE record_type=?", (rt,))}

    rows = []
    for q, marks in QUESTIONS:
        vec_hit = []
        qv = await eng.get_embedding(q)
        if qv:
            scored = []
            for rt in ("l2", "l1"):
                for rid, blob in embs[rt].items():
                    sim = cosine_similarity(qv, blob)
                    if sim > 0.4:
                        scored.append((rt, rid, sim))
            scored.sort(key=lambda x: x[2], reverse=True)
            vec_hit = scored[:8]

        texts = []
        path_used = "向量"
        for rt, rid, sim in vec_hit:
            table = "l2_events" if rt == "l2" else "l1_working"
            r = conn.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()
            if r:
                if rt == "l2":
                    texts.append((r["content"] or "") + " " + (r["tags"] or ""))
                else:
                    texts.append((r["key"] or "") + ": " + (r["value"] or ""))
        if not texts:
            path_used = "关键词兜底"
            tk = tokens(q)
            if tk:
                where = " OR ".join(["(content LIKE ? OR tags LIKE ?)"] * len(tk))
                params = []
                for t in tk:
                    params.extend([f"%{t}%", f"%{t}%"])
                for r in conn.execute(f"SELECT content, tags FROM l2_events WHERE ({where}) LIMIT 20", params):
                    texts.append((r["content"] or "") + " " + (r["tags"] or ""))

        blob = " ".join(texts)
        grade = "未命中"
        if any(m in blob for m in marks):
            grade = "命中"
        elif texts:
            grade = "沾边"
        rows.append((q, path_used, len(texts), grade))

    print(f"{'题':<44}{'路径':<10}{'取回条数':<8}档位")
    for q, p, n, g in rows:
        print(f"{q[:40]:<44}{p:<10}{n:<8}{g}")
    hit = sum(1 for r in rows if r[3] == "命中")
    near = sum(1 for r in rows if r[3] == "沾边")
    print(f"\n合计：命中 {hit}/10 · 沾边 {near}/10 · 未命中 {10-hit-near}/10")


if __name__ == "__main__":
    asyncio.run(main())
