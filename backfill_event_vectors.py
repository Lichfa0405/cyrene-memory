"""给 event_stream 原文补向量（record_type='event'）。

为什么：第四层召回里，题四（插件副本路径）和题十（日报时间）救不回来，
根因是答案只在原文里出现一两次、问句又没有专名线索，纯关键词撞不上，
而原文从来没做过向量——摘要侧（L1/L2）有向量，原文没有，这就是缺口。

写法照抄 backfill_vectors.py：分批、断点续跑、已回过的直接跳过。
"""
import json
import sqlite3
import struct
import sys
import time
import urllib.request

DB = "/root/astrbot-data/data/plugin_data/astrbot_plugin_cyrene_memory/cyrene_memory.db"
API = "http://127.0.0.1:11434/api/embed"
MODEL = "qwen3-embedding:0.6b"
BATCH = 16


def embed(texts):
    payload = json.dumps({"model": MODEL, "input": texts}).encode("utf-8")
    req = urllib.request.Request(API, data=payload, headers={"Content-Type": "application/json"})
    resp = json.loads(urllib.request.urlopen(req, timeout=120).read().decode("utf-8"))
    return resp["embeddings"]


def to_blob(vec):
    return struct.pack(f"{len(vec)}f", *vec)


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    done = {r[0] for r in conn.execute(
        "SELECT record_id FROM embeddings WHERE record_type='event'")}
    rows = conn.execute(
        "SELECT id, role, content FROM event_stream WHERE kind='chat' ORDER BY id").fetchall()
    todo = [r for r in rows if r["id"] not in done]
    total = len(todo)
    print(f"event_stream 共 {len(rows)} 条，已回过 {len(done)} 条，本次要跑 {total} 条", flush=True)
    if not total:
        print("没有待处理项，收工", flush=True)
        return

    t0 = time.time()
    ok = fail = 0
    for i in range(0, total, BATCH):
        chunk = todo[i:i + BATCH]
        # 角色前缀让向量带一点说话人信息，比裸文本略准
        texts = [f"{r['role']}: {(r['content'] or '')[:1500]}" for r in chunk]
        try:
            vecs = embed(texts)
        except Exception as e:
            fail += len(chunk)
            print(f"[{i}/{total}] 批次失败：{e}", flush=True)
            time.sleep(3)
            continue
        for r, v in zip(chunk, vecs):
            conn.execute(
                "INSERT OR REPLACE INTO embeddings (record_id, record_type, vector, updated_at)"
                " VALUES (?, 'event', ?, ?)", (r["id"], to_blob(v), time.time()))
            ok += 1
        conn.commit()
        used = time.time() - t0
        speed = ok / used if used else 0
        eta = (total - ok) / speed if speed else 0
        print(f"[{min(i + BATCH, total)}/{total}] 成功 {ok} 失败 {fail} · "
              f"{speed:.1f} 条/秒 · 预计还要 {eta / 60:.1f} 分钟", flush=True)

    print(f"完成：成功 {ok} 条，失败 {fail} 条，用时 {(time.time() - t0) / 60:.1f} 分钟", flush=True)


if __name__ == "__main__":
    main()
