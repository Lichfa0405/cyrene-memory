"""事实回填的幂等护栏。

锁三件事：
1. 干跑不写库
2. 连续跑两遍，hits 不会翻倍
3. 中断后重跑只处理剩下的
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(PLUGIN, "backfill_facts.py")

SCHEMA = [
    "CREATE TABLE event_stream (id INTEGER PRIMARY KEY, session TEXT, user_id TEXT,"
    " role TEXT, content TEXT, kind TEXT, created_at REAL)",
    "CREATE TABLE auto_facts (id INTEGER PRIMARY KEY, kind TEXT, value TEXT, surface TEXT,"
    " session TEXT, user_id TEXT, role TEXT, event_id INTEGER, hits INTEGER,"
    " first_seen REAL, last_seen REAL, UNIQUE(kind, value))",
]

EVENTS = [
    "我的端口是 6185",
    "重启之后服务就正常了，日志在 /var/log/astrbot/astrbot.log",
    "今天天气不错",
]


def build_db(path):
    conn = sqlite3.connect(path)
    for sql in SCHEMA:
        conn.execute(sql)
    for i, text in enumerate(EVENTS, start=1):
        conn.execute(
            "INSERT INTO event_stream (id, session, user_id, role, content, kind, created_at)"
            " VALUES (?,?,?,?,?, 'chat', ?)",
            (i, "s", "u", "user", text, 1700000000 + i),
        )
    conn.commit()
    conn.close()


def run(args):
    env = dict(os.environ, CYRENE_DB="")
    return subprocess.run(
        [sys.executable, SCRIPT, "--db", DB_PATH, "--batch-size", "2"] + args,
        capture_output=True, text=True, cwd=PLUGIN, env=env,
    )


def snapshot():
    conn = sqlite3.connect(DB_PATH)
    facts = conn.execute("SELECT COUNT(*), COALESCE(SUM(hits),0) FROM auto_facts").fetchone()
    try:
        seen = conn.execute("SELECT COUNT(*) FROM fact_backfill_seen").fetchone()[0]
    except sqlite3.OperationalError:
        seen = 0
    conn.close()
    return facts, seen


class BackfillIdempotentTest(unittest.TestCase):
    def setUp(self):
        global DB_PATH
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        DB_PATH = tmp.name
        build_db(DB_PATH)

    def tearDown(self):
        os.unlink(DB_PATH)

    def test_dry_run_writes_nothing(self):
        before = snapshot()
        r = run(["--dry-run"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry-run", r.stdout)
        self.assertEqual(snapshot(), before, "干跑不应该写库")

    def test_second_run_does_not_inflate_hits(self):
        r1 = run([])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        first = snapshot()
        r2 = run([])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(snapshot(), first, "第二遍不该再涨 hits")
        self.assertIn("待处理 0 条", r2.stdout)

    def test_resume_after_interrupt(self):
        """模拟写到一半断掉：只登记一部分事件，重跑应补齐其余的。"""
        conn = sqlite3.connect(DB_PATH)
        conn.execute("CREATE TABLE IF NOT EXISTS fact_backfill_seen (event_id INTEGER PRIMARY KEY, ts REAL)")
        conn.execute("INSERT INTO fact_backfill_seen (event_id, ts) VALUES (1, 0)")
        conn.commit()
        conn.close()
        r = run([])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("已处理过 1 条", r.stdout)
        _, seen = snapshot()
        self.assertEqual(seen, len(EVENTS), "重跑后应全部登记")


if __name__ == "__main__":
    unittest.main()
