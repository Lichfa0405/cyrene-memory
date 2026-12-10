"""第三层 · 历史回填：把已有 event_stream 的对话重新抽一遍进 auto_facts。

三道保险：
  · 干跑：--dry-run 只统计，不写库
  · 幂等：处理过的事件记在 fact_backfill_seen 里，重跑不会再把 hits 加一遍
  · 中断安全：每 --batch-size 条提交一次，中断后重跑从断点继续
"""
import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from extractor import extract

DB = os.environ.get(
    "CYRENE_DB",
    "/root/astrbot-data/data/plugin_data/astrbot_plugin_cyrene_memory/cyrene_memory.db",
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--batch-size", type=int, default=200)
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS fact_backfill_seen ("
        " event_id INTEGER PRIMARY KEY, ts REAL)"
    )
    seen = {r[0] for r in conn.execute("SELECT event_id FROM fact_backfill_seen")}
    if not seen:
        # 老版本没记账就跑过：把 auto_facts 里已有的事件当作「已处理」，
        # 避免第一次升级重跑时把历史事件的 hits 再加一遍。
        legacy = {r[0] for r in conn.execute(
            "SELECT DISTINCT event_id FROM auto_facts WHERE event_id IS NOT NULL")}
        conn.executemany(
            "INSERT OR IGNORE INTO fact_backfill_seen (event_id, ts) VALUES (?, ?)",
            [(e, time.time()) for e in legacy])
        conn.commit()
        seen = {r[0] for r in conn.execute("SELECT event_id FROM fact_backfill_seen")}
        print(f"首次运行：把 auto_facts 里已有 {len(seen)} 个事件登记为已处理")
    rows = conn.execute(
        "SELECT id, session, user_id, role, content, created_at FROM event_stream "
        "WHERE kind='chat' ORDER BY id"
    ).fetchall()

    todo = [r for r in rows if r[0] not in seen]
    print(f"chat 事件 {len(rows)} 条，已处理过 {len(seen)} 条，本次待处理 {len(todo)} 条")

    now = time.time()
    n_msg = n_fact = 0
    for i, (rid, session, uid, role, content, created_at) in enumerate(todo, 1):
        ts = now
        try:
            ts = float(created_at) if created_at else now
        except (TypeError, ValueError):
            pass
        facts = extract(content or "")
        if facts:
            n_msg += 1
            for kind, value, surface in facts:
                n_fact += 1
                if args.dry_run:
                    continue
                conn.execute(
                    "INSERT INTO auto_facts (kind, value, surface, session, user_id, role,"
                    " event_id, hits, first_seen, last_seen)"
                    " VALUES (?,?,?,?,?,?,?,1,?,?)"
                    " ON CONFLICT(kind, value) DO UPDATE SET"
                    "   hits = hits + 1, last_seen = excluded.last_seen",
                    (kind, value, surface, session or "", uid or "", role, rid, ts, ts),
                )
        if not args.dry_run:
            conn.execute(
                "INSERT OR IGNORE INTO fact_backfill_seen (event_id, ts) VALUES (?, ?)",
                (rid, now),
            )
            if i % max(1, args.batch_size) == 0:
                conn.commit()
                print(f"  …已提交 {i} 条")
    if not args.dry_run:
        conn.commit()

    if args.dry_run:
        print(f"dry-run：待扫描 {len(todo)} 条事件，其中 {n_msg} 条有命中，预计写入事实 {n_fact} 次；未写库")
    else:
        print(f"回填完成：扫描 {len(todo)} 条事件，{n_msg} 条有命中，写入事实 {n_fact} 次")
        for k, c in conn.execute(
            "SELECT kind, COUNT(*) FROM auto_facts GROUP BY kind ORDER BY 2 DESC"
        ):
            print(f"  {k}: {c}")
    conn.close()


if __name__ == "__main__":
    main()
