"""回填事件流（第二层）：把 raw_logs 现存行 + archives 里的历史 jsonl 灌进 event_stream。

用法：
  python3 backfill_events.py --db <库路径>            # 真写
  python3 backfill_events.py --db <库路径> --dry-run  # 只统计，不写

设计要点：
· 只追加，不改动 raw_logs
· 幂等：以 ref='raw:<原 raw_logs id>' 判重，重复跑不会翻倍
· 保留原始 created_at，事件流里的顺序按时间重排（id 仍是插入顺序）
"""
import argparse
import glob
import json
import os
import sqlite3
import sys
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from storage import CyreneStorage  # noqa: E402


def load_archived(archives_dir):
    """从 zip 里的 jsonl 读取历史 raw 记录。"""
    rows = []
    for z in sorted(glob.glob(os.path.join(archives_dir, "*.zip"))):
        try:
            with zipfile.ZipFile(z) as f:
                for name in f.namelist():
                    for line in f.read(name).decode("utf-8", "ignore").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            d = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not d.get("content"):
                            continue
                        rows.append({
                            "id": d.get("id"),
                            "user_id": d.get("user_id") or "",
                            "role": d.get("role") or "user",
                            "content": d["content"],
                            "created_at": d.get("created_at") or 0,
                        })
        except (zipfile.BadZipFile, OSError) as e:
            print(f"  跳过损坏包 {os.path.basename(z)}: {e}")
    return rows


def load_live(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute("SELECT id, user_id, role, content, created_at FROM raw_logs ORDER BY id")
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/root/astrbot-data/data/plugin_data/astrbot_plugin_cyrene_memory/cyrene_memory.db")
    ap.add_argument("--archives", default=None, help="默认与库同目录下的 archives/")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    archives = args.archives or os.path.join(os.path.dirname(args.db), "archives")
    archived = load_archived(archives)
    live = load_live(args.db)
    print(f"归档记录 {len(archived)} 条 / 现存 raw_logs {len(live)} 条")

    merged = {}
    for r in archived + live:
        rid = r.get("id")
        if rid is None:
            continue
        merged[rid] = r
    rows = sorted(merged.values(), key=lambda x: (x["created_at"], x["id"]))
    print(f"去重合并后 {len(rows)} 条，时间跨度 "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(rows[0]['created_at']))} → "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(rows[-1]['created_at']))}" if rows else "无数据")

    if args.dry_run:
        roles = {}
        for r in rows:
            roles[r["role"]] = roles.get(r["role"], 0) + 1
        print("角色分布:", roles)
        print("dry-run：未写入任何数据")
        return

    store = CyreneStorage(args.db)
    conn = sqlite3.connect(args.db)
    try:
        done = {r[0] for r in conn.execute("SELECT ref FROM event_stream WHERE source='backfill' AND ref IS NOT NULL")}
    finally:
        conn.close()
    print(f"已回填过 {len(done)} 条，本次跳过")

    wrote = skipped = 0
    for r in rows:
        ref = f"raw:{r['id']}"
        if ref in done:
            skipped += 1
            continue
        store.append_event(
            role=r["role"], content=r["content"], session="", user_id=r["user_id"],
            kind="chat", ref=ref, source="backfill", created_at=r["created_at"],
        )
        wrote += 1
    print(f"回填完成：新写 {wrote} 条，跳过 {skipped} 条，事件流总数 {store.count_events()}")


if __name__ == "__main__":
    main()
