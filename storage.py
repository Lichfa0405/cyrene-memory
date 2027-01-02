import re
import os
import time
import sqlite3
import difflib
import unicodedata
import hashlib
import json

try:
    from astrbot.api import logger
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    try:
        from .standalone_host import logger
    except ImportError:
        from standalone_host import logger


DB_PATH = "/root/astrbot-data/data/plugin_data/astrbot_plugin_cyrene_memory/cyrene_memory.db"


def resolve_db_path(db_path: str | None = None) -> str:
    """数据库位置，按优先级：

    1. 显式传入的 db_path（脚本 / 测试用）
    2. 环境变量 CYRENE_DB
    3. AstrBot 的插件数据目录（部署迁到别的机器也能对上）
    4. 最后才退回旧硬编码路径，保证已有安装的库不被搬走
    """
    if db_path:
        return db_path
    env = os.environ.get("CYRENE_DB")
    if env:
        return env
    try:
        from astrbot.core.star.star_tools import StarTools

        return str(StarTools.get_data_dir("astrbot_plugin_cyrene_memory") / "cyrene_memory.db")
    except Exception:
        return DB_PATH

# 结构版本号：任何 CREATE / ALTER / 索引变更都必须 +1，并同步写进 CHANGELOG.md。
# 启动时：建表与索引一律 IF NOT EXISTS（幂等）；列级 ALTER 只当作「向前迁移」，
# 仅在库版本低于代码版本时执行；库版本高于代码版本时一律不动结构，只告警。
# 代码永不改写已有的 meta.schema_version——升版号由迁移脚本负责。
SCHEMA_VERSION = 2


TASK_SECTION_LABELS = (
    "作业要求", "要求", "资料位置", "资料", "当前进度", "进度",
    "下一步", "卡点", "结论",
)
_TASK_SECTION_ALIASES = {
    "作业要求": "要求",
    "资料位置": "资料",
    "当前进度": "进度",
}
_SECTION_RE = re.compile(r"^\s*([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z ]{0,7})\s*[：:]\s*(.*)$")


def _split_sections(text):
    """把摘要拆成 (有序标签段 dict, 自由文本 list)。

    交接记录里常见「要求：… ；资料：…；进度：…」这种一行到底的写法，
    所以既按换行也按分号切，再按「标签：」识别段。
    """
    sections = {}
    free = []
    if not text:
        return sections, free
    for raw in re.split(r"[\n;；]+", text):
        piece = raw.strip(" 。\t")
        if not piece:
            continue
        match = _SECTION_RE.match(piece)
        if match and match.group(1).strip() in TASK_SECTION_LABELS:
            sections[match.group(1).strip()] = match.group(2).strip()
        elif match and match.group(1).strip() not in TASK_SECTION_LABELS:
            free.append(piece)
        else:
            free.append(piece)
    return sections, free


def merge_summary(old, new):
    """写回只覆盖明确提交的段，其余段落保留。

    反例：库里已有「要求 / 资料 / 进度 / 下一步」四段，模型只提交
    「听力第一套已做完；下一步：写作初稿」，整体覆盖会把要求和资料抹掉。
    """
    old = (old or "").strip()
    new = (new or "").strip()
    if not old:
        return new
    if not new:
        return old
    old_sections, old_free = _split_sections(old)
    new_sections, new_free = _split_sections(new)
    if not old_sections:
        return new
    merged = {}
    display_labels = {}
    for sections in (old_sections, new_sections):
        for label, value in sections.items():
            canonical = _TASK_SECTION_ALIASES.get(label, label)
            display_labels.setdefault(canonical, label)
            merged[canonical] = value
    joiner = "\n" if "\n" in old else "；"
    parts = []
    for label, value in merged.items():
        if value:
            parts.append(f"{display_labels[label]}：{value}")
    if new_free:
        parts.extend(new_free)
    elif old_free and not new_sections:
        parts.extend(old_free)
    return joiner.join(parts)


def has_sections(text):
    """文本里是否已经有可识别的分段标签。"""
    sections, _ = _split_sections(text or "")
    return bool(sections)


# Trusted raw/event identity is created only on the live chat write boundary.
# Existing raw IDs, event IDs, content and timestamps are never used to infer a
# relationship. The independent tables intentionally have different namespaces.
def _ensure_raw_event_links(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reflection_raw_event_links (
            raw_id INTEGER PRIMARY KEY,
            event_id INTEGER NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            raw_sha256 TEXT NOT NULL,
            event_sha256 TEXT NOT NULL
        )
    """)


def _source_sha256(row, *, raw=False):
    # Canonical fields stay stable across unrelated additive migrations.
    # Mutable consumption flag is not part of the original source identity.
    fields = (("id", "user_id", "role", "content", "created_at", "expires_at") if raw else
              ("id", "session", "user_id", "kind", "role", "content", "sha256",
               "ref", "source", "created_at"))
    data = {key: row[key] for key in fields}
    return hashlib.sha256(json.dumps(
        data, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")).hexdigest()


def resolve_reflection_raw_ids(conn, owner, event_ids):
    """Resolve only explicit live links, revalidating both original rows.

    The caller must hold a consistent read/write transaction. Missing link or
    source (including archived raw), source drift, wrong owner and duplicate
    input all fail closed; no fallback to numeric/text/time matching.
    """
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("invalid reflection owner")
    ids = list(event_ids)
    if (not ids or any(type(i) is not int or i <= 0 for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("invalid reflection event ids")
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reflection_raw_event_links'"
    ).fetchone():
        raise ValueError("unlinked reflection event")
    raw_ids = []
    for event_id in ids:
        link = conn.execute(
            "SELECT * FROM reflection_raw_event_links WHERE event_id=? AND owner=?",
            (event_id, owner),
        ).fetchone()
        if link is None:
            raise ValueError("unlinked reflection event")
        raw = conn.execute("SELECT * FROM raw_logs WHERE id=? AND user_id=?",
                           (link["raw_id"], owner)).fetchone()
        event = conn.execute("SELECT * FROM event_stream WHERE id=? AND user_id=?",
                             (event_id, owner)).fetchone()
        if (raw is None or event is None
                or _source_sha256(raw, raw=True) != link["raw_sha256"]
                or _source_sha256(event) != link["event_sha256"]
                or event["kind"] != "chat" or event["source"] != "live"
                or raw["role"] != event["role"] or raw["content"] != event["content"]
                or raw["role"] not in ("user", "assistant")):
            raise ValueError("reflection source changed or missing")
        raw_ids.append(int(link["raw_id"]))
    return raw_ids


def _unified_reflection_initialized(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reflection_source_items'"
    ).fetchone() is not None


def _guard_old_reflection_api(conn):
    if _unified_reflection_initialized(conn):
        raise RuntimeError("legacy reflection API disabled by unified reflection authority")


def _archive_raw_filter(conn):
    # Review/hold/unknown/inflight raw inputs cannot disappear underneath
    # reflection. Keep durable occupancy/link records after consumed raw is
    # archived. Before authority migration catches up, old unresolved batches
    # must still pin the raw IDs they explicitly listed.
    # Shared by selection, revalidation and DELETE. TTL only limits visibility.
    result = " AND raw_logs.is_reflected = 1"
    if _unified_reflection_initialized(conn):
        result += (" AND NOT EXISTS (SELECT 1 FROM reflection_source_items AS src "
                   "WHERE src.raw_id=raw_logs.id AND (src.state IS NOT 'consumed' "
                   "OR src.owner IS NOT raw_logs.user_id))")
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reflection_batches'"
    ).fetchone():
        for (manifest,) in conn.execute("SELECT raw_ids FROM reflection_batches"):
            # Old writers stored exact comma-separated positive integers.
            # A malformed manifest is not reconstructible. Refuse destructive
            # archival globally until an operator reconciles the ledger.
            if (not isinstance(manifest, str)
                    or not re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", manifest)):
                return " AND 0"
            ids = manifest.split(",")
            if (len(set(ids)) != len(ids)
                    or any(len(i) > 19 or int(i) > 9223372036854775807 for i in ids)):
                return " AND 0"
        result += (" AND NOT EXISTS (SELECT 1 FROM reflection_batches AS old "
                   "WHERE instr(',' || old.raw_ids || ',', ',' || raw_logs.id || ',')>0 "
                   "AND (old.state!='committed' OR old.user_id!=raw_logs.user_id "
                   "OR COALESCE(raw_logs.is_reflected,0)!=1))")
    return result


class CyreneStorage:

    def __init__(self, db_path: str | None = None):
        self.db_path = resolve_db_path(db_path)
        parent = os.path.dirname(self.db_path) or "."
        os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _init_db(self):
        conn = self._conn()
        try:
            # 先建 meta 并读出库版本，作为后面列级迁移的闸门
            conn.execute("""
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            _row0 = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            _db_ver = -1 if _row0 is None else int(_row0["value"] or -1)
            _fresh = _row0 is None
            _can_migrate = _fresh or _db_ver < SCHEMA_VERSION
            if _db_ver > SCHEMA_VERSION:
                logger.warning(
                    f"[Cyrene Memory] 库结构 v{_db_ver} 比代码 v{SCHEMA_VERSION} 新，"
                    f"本次不做任何结构改动"
                )

            # L0 画像
            conn.execute("""
                CREATE TABLE IF NOT EXISTS l0_profile (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    confidence REAL DEFAULT 0.8,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, category, key)
                )
            """)
            # L1 真正的当前工作记忆
            conn.execute("""
                CREATE TABLE IF NOT EXISTS l1_working (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at REAL
                )
            """)
            # L2 长期事件
            conn.execute("""
                CREATE TABLE IF NOT EXISTS l2_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    event_time REAL,
                    content TEXT NOT NULL,
                    entities TEXT DEFAULT '[]',
                    sentiment TEXT,
                    tags TEXT DEFAULT '[]',
                    importance REAL DEFAULT 0.5,
                    created_at REAL NOT NULL,
                    emotion_note TEXT DEFAULT ''
                )
            """)
            # Raw Logs 原始流水账
            conn.execute("""
                CREATE TABLE IF NOT EXISTS raw_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL,
                    is_reflected INTEGER DEFAULT 0
                )
            """)
            # Event Stream 事件流（第二层：证据可回溯，只追加不修改；勿与 l2_events 混淆）
            conn.execute("""
                CREATE TABLE IF NOT EXISTS event_stream (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session TEXT,
                    user_id TEXT,
                    kind TEXT DEFAULT 'chat',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    sha256 TEXT,
                    ref TEXT,
                    source TEXT DEFAULT 'live',
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_event_stream_session ON event_stream(session, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_event_stream_time ON event_stream(created_at)")

            # 第三层 · 确定性抽取产出：带符号的专名（路径/端口/网址/命令/报错…）
            conn.execute("""
                CREATE TABLE IF NOT EXISTS auto_facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    surface TEXT,
                    session TEXT,
                    user_id TEXT,
                    role TEXT,
                    event_id INTEGER,
                    hits INTEGER DEFAULT 1,
                    first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    UNIQUE(kind, value)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_auto_facts_kind ON auto_facts(kind, last_seen)")

            # Tasks 任务看板
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT DEFAULT 'active',
                    summary TEXT,
                    created_at REAL,
                    updated_at REAL
                )
            """)
            # Relationship 关系状态
            conn.execute("""
                CREATE TABLE IF NOT EXISTS relationship_state (
                    user_id TEXT PRIMARY KEY,
                    stage TEXT DEFAULT '初识',
                    recent_mood TEXT DEFAULT '平稳',
                    updated_at REAL
                )
            """)
            # Embeddings 向量索引
            conn.execute("""
                CREATE TABLE IF NOT EXISTS embeddings (
                    record_id INTEGER NOT NULL,
                    record_type TEXT NOT NULL,
                    vector BLOB NOT NULL,
                    updated_at REAL
                )
            """)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_emb_record ON embeddings(record_id, record_type)")
            # P3：久不用渐淡 —— 给 L1/L2 加"使用痕迹"字段
            # 只在库版本低于代码版本（或全新库）时执行；已存在则静默跳过
            if _can_migrate:
                for _tbl in ("l1_working", "l2_events"):
                    for _col, _ddl in (("last_used_at", "REAL"), ("use_count", "INTEGER DEFAULT 0")):
                        try:
                            conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_ddl}")
                            logger.info(f"[Cyrene Memory] P3 迁移: {_tbl}.{_col} 已新增")
                        except sqlite3.OperationalError:
                            pass
            # schema 版本：只在全新库写入一次，之后只比对不追平
            if _fresh:
                conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
                logger.info(f"[Cyrene Memory] schema 版本初始化 v{SCHEMA_VERSION}")
            elif _db_ver != SCHEMA_VERSION:
                logger.warning(
                    f"[Cyrene Memory] schema 版本不一致: 库 v{_db_ver} / 代码 v{SCHEMA_VERSION}，"
                    f"请跑迁移脚本，勿直接改 meta"
                )
            conn.commit()
            logger.info("[Cyrene Memory] 数据库表结构初始化/检查完成。")
        except Exception as e:
            logger.error(f"[Cyrene Memory] 数据库初始化失败: {e}")
        finally:
            conn.close()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.Error:
            pass
        return conn

    # ---------- L0 ----------
    def upsert_l0(self, user_id: str, category: str, key: str, value: str, confidence: float = 0.8):
        now = time.time()
        conn = self._conn()
        try:
            conn.execute("""
                INSERT INTO l0_profile (user_id, category, key, value, confidence, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, category, key) DO UPDATE SET
                    value = excluded.value,
                    confidence = excluded.confidence,
                    updated_at = excluded.updated_at
            """, (user_id, category, key, value, confidence, now, now))
            conn.commit()
            return conn.execute("SELECT id FROM l0_profile WHERE user_id=? AND category=? AND key=?", (user_id, category, key)).fetchone()["id"]
        finally:
            conn.close()

    def get_l0(self, user_id: str = None):
        conn = self._conn()
        try:
            if user_id:
                rows = conn.execute(
                    "SELECT * FROM l0_profile WHERE user_id = ? ORDER BY updated_at DESC",
                    (user_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM l0_profile ORDER BY updated_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---------- 事件流（第二层：证据可回溯） ----------
    def append_event(self, role: str, content: str, session: str = "", user_id: str = "",
                     kind: str = "chat", ref: str = None, source: str = "live",
                     created_at: float = None) -> int:
        """只追加一条事件。同一轮对话的 user / assistant 依次写入，id 即全局序号。"""
        import hashlib
        now = created_at if created_at is not None else time.time()
        digest = hashlib.sha256(content.encode("utf-8", "ignore")).hexdigest()
        conn = self._conn()
        try:
            cur = conn.execute(
                "INSERT INTO event_stream (session, user_id, kind, role, content, sha256, ref, source, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session or "", user_id or "", kind, role, content, digest, ref, source, now)
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def add_auto_fact(self, kind: str, value: str, surface: str = "", session: str = "",
                      user_id: str = "", role: str = "", event_id: int = None) -> None:
        """写入一条确定性抽取结果；同 (kind, value) 只累加次数与时间。"""
        now = time.time()
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO auto_facts (kind, value, surface, session, user_id, role, event_id,"
                " hits, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)"
                " ON CONFLICT(kind, value) DO UPDATE SET"
                " hits = hits + 1, last_seen = excluded.last_seen,"
                " surface = CASE WHEN excluded.surface != '' THEN excluded.surface ELSE surface END,"
                " session = CASE WHEN excluded.session != '' THEN excluded.session ELSE session END,"
                " event_id = CASE WHEN excluded.event_id IS NOT NULL THEN excluded.event_id ELSE event_id END",
                (kind, value, surface or "", session or "", user_id or "", role or "", event_id, now, now),
            )
            conn.commit()
        finally:
            conn.close()

    def get_auto_facts(self, kind: str = None, limit: int = 50, order_by: str = "hits"):
        """按类型取抽取结果，供注入与巡检查看。"""
        conn = self._conn()
        try:
            order = "last_seen" if order_by == "recent" else "hits"
            sql = "SELECT kind, value, surface, hits, last_seen, event_id FROM auto_facts"
            args = []
            if kind:
                sql += " WHERE kind = ?"
                args.append(kind)
            sql += f" ORDER BY {order} DESC LIMIT ?"
            args.append(limit)
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def count_auto_facts(self):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT kind, COUNT(*) c FROM auto_facts GROUP BY kind ORDER BY c DESC"
            ).fetchall()
            return {r["kind"]: r["c"] for r in rows}
        finally:
            conn.close()

    def get_events(self, session: str = None, limit: int = 50, before_id: int = None):
        """按会话倒序取事件，供复原与校验用。"""
        conn = self._conn()
        try:
            sql = "SELECT * FROM event_stream WHERE 1=1"
            args = []
            if session:
                sql += " AND session = ?"
                args.append(session)
            if before_id:
                sql += " AND id < ?"
                args.append(before_id)
            sql += " ORDER BY id DESC LIMIT ?"
            args.append(limit)
            rows = conn.execute(sql, tuple(args)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_events(self) -> int:
        conn = self._conn()
        try:
            return conn.execute("SELECT COUNT(*) FROM event_stream").fetchone()[0]
        finally:
            conn.close()

    # ---------- L1 ----------
    def append_raw_log(self, user_id: str, role: str, content: str, ttl_days: float = 7.0):
        now = time.time()
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO raw_logs (user_id, role, content, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, role, content, now, now + ttl_days * 86400)
            )
            conn.commit()
            
            # 自动归档检查
            count = conn.execute("SELECT COUNT(*) FROM raw_logs").fetchone()[0]
            if count >= 100:
                self._archive_l1_batch()
        finally:
            conn.close()

    def append_chat_turn(self, user_id: str, session: str, user_text: str,
                         assistant_text: str = "", ttl_days: float = 7.0):
        """Trusted ingress: append both original messages, events and explicit
        links together. The caller already checked chat/sender/wake eligibility.

        Return event IDs for embedding/extraction. If any insert fails, none of
        the turn is visible. Archive only after commit; don't infer old links.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("missing user identity")
        if not isinstance(user_text, str) or not user_text.strip():
            raise ValueError("missing user text")
        if not isinstance(assistant_text, str):
            raise ValueError("invalid assistant text")
        now = time.time()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_raw_event_links(conn)
            event_ids = []
            messages = [("user", user_text)]
            if assistant_text:
                messages.append(("assistant", assistant_text))
            for role, content in messages:
                raw_id = conn.execute(
                    "INSERT INTO raw_logs (user_id, role, content, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (user_id, role, content, now, now + ttl_days * 86400),
                ).lastrowid
                event_id = conn.execute(
                    "INSERT INTO event_stream"
                    " (session,user_id,kind,role,content,sha256,ref,source,created_at)"
                    " VALUES (?,?,'chat',?,?,?,NULL,'live',?)",
                    (session or "", user_id, role, content,
                     hashlib.sha256(content.encode("utf-8", "ignore")).hexdigest(), now),
                ).lastrowid
                raw = conn.execute("SELECT * FROM raw_logs WHERE id=?", (raw_id,)).fetchone()
                evt = conn.execute("SELECT * FROM event_stream WHERE id=?", (event_id,)).fetchone()
                conn.execute(
                    "INSERT INTO reflection_raw_event_links"
                    " (raw_id,event_id,owner,raw_sha256,event_sha256) VALUES(?,?,?,?,?)",
                    (raw_id, event_id, user_id, _source_sha256(raw, raw=True),
                     _source_sha256(evt)),
                )
                event_ids.append(event_id)
            conn.commit()
            count = conn.execute("SELECT COUNT(*) FROM raw_logs").fetchone()[0]
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if count >= 100:
            self._archive_l1_batch()
        return event_ids[0], event_ids[1] if len(event_ids) == 2 else None

    def resolve_reflection_raw_ids(self, owner, event_ids):
        conn = self._conn()
        try:
            conn.execute("BEGIN")
            return resolve_reflection_raw_ids(conn, owner, event_ids)
        finally:
            conn.close()

    def raw_retention_stats(self, user_id: str):
        """Aggregate only. Visibility and age counts overlap within pending rows."""
        now = time.time()
        conn = self._conn()
        try:
            row = conn.execute("""
                SELECT COUNT(*) AS pending,
                       COUNT(CASE WHEN expires_at <= ? THEN 1 END) AS hidden,
                       COUNT(CASE WHEN created_at < ? THEN 1 END) AS older_than_30d,
                       MIN(created_at) AS oldest_at
                  FROM raw_logs
                 WHERE user_id = ? AND is_reflected IS NOT 1
            """, (now, now - 30 * 86400, user_id)).fetchone()
            return dict(row)
        finally:
            conn.close()

    def _archive_l1_batch(self):
        """按用户切片归档。先落 candidate、再原子写 ZIP、最后单事务删除。

        旧实现先写 ZIP 再 DELETE，两步之间失败会留下孤儿 ZIP 并允许重跑重复归档。
        新实现以 archive_batches 表为状态机：candidate -> committed，重跑幂等。
        """
        import os, zipfile, json, time, uuid, hashlib

        conn = self._conn()
        try:
            users = [r[0] for r in conn.execute("SELECT DISTINCT user_id FROM raw_logs WHERE is_reflected=1")]
        finally:
            conn.close()
        for uid in users:
            try:
                self.archive_batch_for_user(uid)
            except Exception as e:
                logger.warning(f"[Cyrene Memory] 用户 {uid} 归档失败: {e}")

    def _ensure_archive_table(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS archive_batches (
                archive_id    TEXT PRIMARY KEY,
                user_id       TEXT NOT NULL,
                source_kind   TEXT NOT NULL,
                source_ids    TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                zip_path      TEXT NOT NULL,
                state         TEXT NOT NULL CHECK(state IN ('candidate','committed','failed')),
                created_at    REAL NOT NULL,
                committed_at  REAL
            )
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_archive_source "
            "ON archive_batches(source_kind, user_id, source_ids)"
        )
        conn.commit()

    def archive_batch_for_user(self, user_id: str):
        """对单个用户执行一次归档。返回 committed / skip / empty。"""
        import os, zipfile, json, time, uuid, hashlib

        conn = self._conn()
        conn.row_factory = sqlite3.Row
        try:
            self._ensure_archive_table(conn)
            raw_filter = _archive_raw_filter(conn)
            rows = conn.execute(
                "SELECT * FROM raw_logs WHERE user_id = ?"
                + raw_filter + " ORDER BY created_at ASC,id ASC LIMIT 50", (user_id,)
            ).fetchall()
            if not rows:
                return "empty"

            ids = sorted(int(r["id"]) for r in rows)
            sid = ",".join(str(i) for i in ids)
            payload = hashlib.sha256(
                json.dumps([dict(r) for r in rows], ensure_ascii=False, sort_keys=True, default=str).encode()
            ).hexdigest()
            archive_id = str(uuid.uuid5(uuid.NAMESPACE_OID, f"raw_logs|{user_id}|{sid}|{payload}"))

            prev = conn.execute(
                "SELECT state, zip_path FROM archive_batches WHERE archive_id = ?", (archive_id,)
            ).fetchone()
            if prev and prev["state"] == "committed":
                return "skip"

            archive_dir = os.path.join(os.path.dirname(self.db_path), "archives", f"user_{user_id}")
            os.makedirs(archive_dir, exist_ok=True)
            zip_path = os.path.join(archive_dir, f"raw_{ids[0]}-{ids[-1]}.zip")

            need_zip = not (prev and prev["state"] == "candidate" and os.path.exists(zip_path))
            if need_zip:
                tmp_path = zip_path + ".tmp"
                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("raw_logs.jsonl",
                                "\n".join(json.dumps(dict(r), ensure_ascii=False, default=str) for r in rows))
                if zipfile.ZipFile(tmp_path).testzip() is not None:
                    os.remove(tmp_path)
                    raise RuntimeError(f"ZIP 校验失败: {zip_path}")
                os.replace(tmp_path, zip_path)
                conn.execute(
                    "INSERT OR REPLACE INTO archive_batches "
                    "(archive_id,user_id,source_kind,source_ids,payload_sha256,zip_path,state,created_at,committed_at) "
                    "VALUES (?,?,?,?,?,?,'candidate',?,NULL)",
                    (archive_id, user_id, "raw_logs", sid, payload, zip_path, time.time()),
                )
                conn.commit()

            # 事务只做删除与状态提交，压缩 I/O 不在事务内
            placeholders = ",".join("?" * len(ids))
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Recheck pin and original bytes at the destructive boundary.
                # A claimant may have reserved raw after ZIP was prepared.
                raw_filter = _archive_raw_filter(conn)
                current = conn.execute(
                    f"SELECT * FROM raw_logs WHERE id IN ({placeholders}) AND user_id = ?"
                    + raw_filter + " ORDER BY created_at ASC,id ASC", ids + [user_id]
                ).fetchall()
                if (len(current) != len(ids) or
                        hashlib.sha256(json.dumps([dict(r) for r in current],
                            ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest() != payload):
                    raise RuntimeError("archive source changed or owned by reflection")
                cur = conn.execute(
                    f"DELETE FROM raw_logs WHERE id IN ({placeholders}) AND user_id = ?"
                    + raw_filter, ids + [user_id]
                )
                if cur.rowcount != len(ids):
                    raise RuntimeError(f"删除行数不符: {cur.rowcount}/{len(ids)}")
                conn.execute(
                    "UPDATE archive_batches SET state='committed', committed_at=? WHERE archive_id=?",
                    (time.time(), archive_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            logger.info(f"[Cyrene Memory] 归档完成 user={user_id} 条数={len(ids)} 状态=committed")
            return "committed"
        finally:
            conn.close()

    def get_archives(self):
        """列出全部归档压缩包。

        递归扫描 archives 目录，兼容三种历史命名：
        - l1_archive_<时间戳>.zip        （旧版 L1 切片）
        - l1_<起>__<止>_ID<a>-<b>.zip    （两阶段状态机）
        - user_<uid>/raw_<a>-<b>.zip     （用户级归档，在子目录里）
        返回相对 archives 的路径，按文件修改时间从新到旧。
        """
        import os
        archive_dir = os.path.join(os.path.dirname(self.db_path), "archives")
        if not os.path.exists(archive_dir):
            return []
        items = []
        for root, _dirs, files in os.walk(archive_dir):
            for name in files:
                if not name.lower().endswith('.zip'):
                    continue
                full = os.path.join(root, name)
                rel = os.path.relpath(full, archive_dir).replace(os.sep, '/')
                try:
                    mtime = os.path.getmtime(full)
                except OSError:
                    mtime = 0
                items.append((mtime, rel))
        items.sort(key=lambda x: x[0], reverse=True)
        return [rel for _mtime, rel in items]


    def get_raw_logs(self, user_id: str, limit: int = 20):
        now = time.time()
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM raw_logs WHERE user_id = ? AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at DESC LIMIT ?",
                (user_id, now, limit)
            ).fetchall()
            return [dict(r) for r in rows][::-1]
        finally:
            conn.close()

    # ---------- L2 ----------
    def append_l2(self, user_id: str, content: str, importance: float = 0.5,
                  sentiment: str = None, tags: str = "[]", entities: str = "[]",
                  event_time: float = None, emotion_note: str = ""):
        now = time.time()
        conn = self._conn()
        try:
            conn.execute("""
                INSERT INTO l2_events (user_id, event_time, content, entities, sentiment, tags, importance, created_at, emotion_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (user_id, event_time or now, content, entities, sentiment, tags, importance, now, emotion_note or ""))
            conn.commit()
            return conn.execute("SELECT last_insert_rowid() as id").fetchone()["id"]
        finally:
            conn.close()

    def merge_l2_duplicate(self, rid: int, importance: float):
        """把重复事件并入既有条目。
        保留原 content 不动，避免与已存的向量错位；
        importance 取两者较高，use_count 累加，刷新 last_used_at。
        """
        now = time.time()
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT id FROM l2_events WHERE id = ?", (rid,)
            ).fetchone()
            if not row:
                return False
            conn.execute("""
                UPDATE l2_events
                   SET importance = MAX(importance, ?),
                       use_count = COALESCE(use_count, 0) + 1,
                       last_used_at = ?
                 WHERE id = ?
            """, (importance, now, rid))
            conn.commit()
            return True
        finally:
            conn.close()

    def search_l2(self, user_id: str, keyword: str = None, limit: int = 20):
        conn = self._conn()
        try:
            if keyword:
                rows = conn.execute(
                    "SELECT * FROM l2_events WHERE user_id = ? AND content LIKE ? ORDER BY importance DESC, created_at DESC LIMIT ?",
                    (user_id, f"%{keyword}%", limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM l2_events WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                    (user_id, limit)
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---------- Relationship ----------
    def get_relationship(self, user_id: str):
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM relationship_state WHERE user_id = ?", (user_id,)).fetchone()
            if row:
                return dict(row)
            # 如果没记录，返回默认值
            return {"user_id": user_id, "stage": "初识", "recent_mood": "平稳", "updated_at": time.time()}
        finally:
            conn.close()

    def update_relationship(self, user_id: str, stage: str = None, recent_mood: str = None):
        now = time.time()
        conn = self._conn()
        try:
            conn.execute("INSERT OR IGNORE INTO relationship_state (user_id, updated_at) VALUES (?, ?)", (user_id, now))
            if stage is not None:
                conn.execute("UPDATE relationship_state SET stage = ?, updated_at = ? WHERE user_id = ?", (stage, now, user_id))
            if recent_mood is not None:
                conn.execute("UPDATE relationship_state SET recent_mood = ?, updated_at = ? WHERE user_id = ?", (recent_mood, now, user_id))
            conn.commit()
        finally:
            conn.close()

    # ---------- Reflection 支持 ----------
    def get_unreflected_l1(self, user_id: str, limit: int = 50):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, role, content FROM raw_logs WHERE user_id = ? AND is_reflected = 0 ORDER BY id ASC LIMIT ?",
                (user_id, limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---------- Reflection 批次状态机 ----------
    REFLECTION_STALE_SECONDS = 600

    def _ensure_reflection_table(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reflection_batches (
                batch_id     TEXT PRIMARY KEY,
                user_id      TEXT NOT NULL,
                raw_ids      TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                state        TEXT NOT NULL CHECK(state IN ('pending','writing','committed','failed')),
                error        TEXT,
                created_at   REAL NOT NULL,
                updated_at   REAL NOT NULL
            )
        """)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_reflection_hash "
                     "ON reflection_batches(user_id, content_hash)")
        conn.commit()

    def claim_reflection(self, user_id: str, raw_rows: list):
        """申请一次反思批次。返回 (batch_id, 状态)；状态为 claimed/busy/duplicate。"""
        import time, uuid, hashlib, json
        if not raw_rows:
            return None, "empty"
        ids = sorted(int(r["id"]) for r in raw_rows)
        sid = ",".join(str(i) for i in ids)
        chash = hashlib.sha256(
            json.dumps([[int(r["id"]), r["role"], r["content"]] for r in raw_rows],
                       ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        conn = self._conn()
        try:
            self._ensure_reflection_table(conn)
            conn.execute("BEGIN IMMEDIATE")
            _guard_old_reflection_api(conn)
            now = time.time()
            # 清扫超时未收尾的批次，避免一次崩溃永久堵死该用户
            conn.execute(
                "UPDATE reflection_batches SET state='failed', error='stale', updated_at=? "
                "WHERE user_id=? AND state IN ('pending','writing') AND updated_at < ?",
                (now, user_id, now - self.REFLECTION_STALE_SECONDS),
            )
            row = conn.execute(
                "SELECT batch_id, state, content_hash FROM reflection_batches "
                "WHERE user_id=? AND state IN ('pending','writing') ORDER BY updated_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if row:
                conn.commit()
                return None, "busy"
            dup = conn.execute(
                "SELECT state FROM reflection_batches WHERE user_id=? AND content_hash=?",
                (user_id, chash),
            ).fetchone()
            if dup and dup[0] == "committed":
                conn.commit()
                return None, "duplicate"
            batch_id = str(uuid.uuid4())
            conn.execute(
                "INSERT OR REPLACE INTO reflection_batches "
                "(batch_id,user_id,raw_ids,content_hash,state,error,created_at,updated_at) "
                "VALUES (?,?,?,?,'pending',NULL,?,?)",
                (batch_id, user_id, sid, chash, now, now),
            )
            conn.commit()
            return batch_id, "claimed"
        finally:
            conn.close()

    def set_reflection_state(self, batch_id: str, state: str, error: str | None = None):
        import time
        conn = self._conn()
        try:
            self._ensure_reflection_table(conn)
            conn.execute("BEGIN IMMEDIATE")
            _guard_old_reflection_api(conn)
            conn.execute(
                "UPDATE reflection_batches SET state=?, error=?, updated_at=? WHERE batch_id=?",
                (state, error, time.time(), batch_id),
            )
            conn.commit()
        finally:
            conn.close()

    def commit_reflection(self, batch_id: str, raw_ids: list, user_id: str):
        """把「原料标记已反思」与「批次置 committed」放进同一个事务。"""
        import time
        if not raw_ids:
            return False
        conn = self._conn()
        try:
            self._ensure_reflection_table(conn)
            placeholders = ",".join("?" * len(raw_ids))
            conn.execute("BEGIN IMMEDIATE")
            try:
                _guard_old_reflection_api(conn)
                cur = conn.execute(
                    f"UPDATE raw_logs SET is_reflected = 1 "
                    f"WHERE id IN ({placeholders}) AND user_id = ?", list(raw_ids) + [user_id]
                )
                if cur.rowcount != len(raw_ids):
                    raise RuntimeError(f"标记行数不符: {cur.rowcount}/{len(raw_ids)}")
                conn.execute(
                    "UPDATE reflection_batches SET state='committed', updated_at=?, error=NULL "
                    "WHERE batch_id=?", (time.time(), batch_id)
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return True
        finally:
            conn.close()

    def mark_l1_reflected(self, ids: list):
        if not ids: return
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            _guard_old_reflection_api(conn)
            placeholders = ','.join('?' * len(ids))
            conn.execute(f"UPDATE raw_logs SET is_reflected = 1 WHERE id IN ({placeholders})", ids)
            conn.commit()
        finally:
            conn.close()

    # ---------- Tasks (状态机) ----------
    @staticmethod
    def normalize_title(title: str | None) -> str:
        """任务标题的规范化（R1 返工 / Issue #16）。

        折叠连续空白并去首尾空格；匹配、落库、提示全部使用同一规范化结果，
        保证「提示里看到的标题」与「库里写入的标题」完全一致。
        """
        return re.sub(r"\s+", " ", title or "").strip()

    def upsert_task(self, user_id: str, title: str, status: str = "active", summary: str = "",
                    *, task_id: int | None = None, create: bool = False):
        """写入任务（R1 返工 / Issue #16）。

        - task_id 给出时按 ID 精确更新（调用方已校验归属），不做同名合并；
        - create=True 表示「明确新建」：总是插入新行，即使已有同名/相近任务，
          也不被同一段歧义逻辑反复拒绝；
        - 默认（更新语义）：按规范化标题找同名未完成任务合并摘要，没有则新建。
        """
        now = time.time()
        title = self.normalize_title(title)
        conn = self._conn()
        try:
            if task_id is not None:
                cur = conn.execute(
                    "SELECT id, summary FROM tasks WHERE id = ? AND user_id = ?",
                    (task_id, user_id),
                ).fetchone()
                if cur is None:
                    raise KeyError(f"task {task_id} not found for user")
                merged = merge_summary(cur["summary"] or "", summary or "")
                conn.execute(
                    "UPDATE tasks SET title = ?, status = ?, summary = ?, updated_at = ? WHERE id = ?",
                    (title, status, merged, now, task_id)
                )
            elif create:
                conn.execute(
                    "INSERT INTO tasks (user_id, title, status, summary, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, title, status, summary, now, now)
                )
            else:
                # 检查是否存在同名且未完成的任务（规范化标题精确匹配）
                row = conn.execute(
                    "SELECT id, summary FROM tasks WHERE user_id = ? AND title = ? AND status != 'done'",
                    (user_id, title)).fetchone()
                if row is None:
                    # 兼容历史未规范化标题：按规范化后相等再找一次。
                    for cand in conn.execute(
                        "SELECT id, title, summary FROM tasks WHERE user_id = ? AND status != 'done'",
                        (user_id,),
                    ).fetchall():
                        if self.normalize_title(cand["title"]) == title:
                            row = cand
                            break
                if row:
                    merged = merge_summary(row["summary"] or "", summary or "")
                    conn.execute(
                        "UPDATE tasks SET status = ?, summary = ?, updated_at = ? WHERE id = ?",
                        (status, merged, now, row["id"])
                    )
                else:
                    conn.execute(
                        "INSERT INTO tasks (user_id, title, status, summary, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (user_id, title, status, summary, now, now)
                    )
            conn.commit()
        finally:
            conn.close()

    def get_task_by_id(self, user_id: str, task_id: int):
        """按 ID 取任务（任意状态），校验归属；不存在返回 None。"""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT id, title, status, summary, updated_at FROM tasks WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_task_summary(self, user_id: str, title: str):
        """取同名未完成任务的当前摘要，没有则返回 None。

        按规范化标题匹配（R1 返工 / Issue #16）。
        """
        title = self.normalize_title(title)
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT summary FROM tasks WHERE user_id = ? AND title = ? AND status != 'done'",
                (user_id, title),
            ).fetchone()
            if row is None:
                for cand in conn.execute(
                    "SELECT title, summary FROM tasks WHERE user_id = ? AND status != 'done'",
                    (user_id,),
                ).fetchall():
                    if self.normalize_title(cand["title"]) == title:
                        return cand["summary"]
            return row["summary"] if row else None
        finally:
            conn.close()

    def get_active_tasks(self, user_id: str, limit: int = 5):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT title, status, summary FROM tasks WHERE user_id = ? AND status IN ('active', 'paused') ORDER BY updated_at DESC LIMIT ?",
                (user_id, limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_all_tasks(self, user_id: str):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, title, status, summary, updated_at FROM tasks WHERE user_id = ? ORDER BY updated_at DESC",
                (user_id,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def find_similar_open_tasks(self, user_id: str, title: str, limit: int = 8):
        """同用户下与标题相近的未完成任务，供写前对象确认使用。

        只做字符级近似（双向包含 + 字符重合度），不做任何猜测性合并。

        R1 返工 / Issue #16：
        - 完全匹配（规范化后相等）永远排在最前，不受 limit 截断影响；
        - 近似（包含/重合度）只在同分时按更新时间排序；
        - 「C++ 复习」与「C 语言复习」这类字符重合但语言不同的标题不再误判：
          双向包含要求较短标题至少 2 个字符，difflib 重合度阈值收紧到 0.75。
        """
        needle = self.normalize_title(title)
        if not needle:
            return []
        rows = self.get_all_tasks(user_id)
        exact: list[dict] = []
        scored: list[tuple[float, dict]] = []
        for row in rows:
            if row.get("status") == "done":
                continue
            cand = self.normalize_title(row.get("title"))
            if not cand:
                continue
            if needle == cand:
                exact.append(row)
                continue
            shorter, longer = (needle, cand) if len(needle) <= len(cand) else (cand, needle)
            if len(shorter) >= 2 and (shorter in longer):
                scored.append((1.0, row))
                continue
            ratio = difflib.SequenceMatcher(None, needle, cand).ratio()
            if ratio >= 0.75:
                scored.append((ratio, row))
        scored.sort(key=lambda item: (-item[0], item[1].get("updated_at") or 0))
        # 完全匹配先于近似候选截断（不能被 limit 截掉）。
        return exact + [row for _, row in scored[:limit]]

    # ---------- Embeddings ----------
    def save_embedding(self, record_id: int, record_type: str, vector_bytes: bytes):
        conn = self._conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO embeddings (record_id, record_type, vector, updated_at) VALUES (?, ?, ?, ?)",
                (record_id, record_type, vector_bytes, time.time())
            )
            conn.commit()
        finally:
            conn.close()

    def get_all_embeddings(self, record_type: str):
        conn = self._conn()
        try:
            rows = conn.execute("SELECT record_id, vector FROM embeddings WHERE record_type = ?", (record_type,)).fetchall()
            return {r["record_id"]: r["vector"] for r in rows}
        finally:
            conn.close()

    def search_archives(self, keyword: str, limit: int = 15):
        """去压缩包冷数据里搜索相关对话"""
        import os, zipfile, json
        archive_dir = os.path.join(os.path.dirname(self.db_path), "archives")
        if not os.path.exists(archive_dir):
            return []
            
        results = []
        # 按时间倒序（最新的包先搜）
        files = sorted([f for f in os.listdir(archive_dir) if f.endswith('.zip')], reverse=True)
        
        for file in files:
            if len(results) >= limit: break
            file_path = os.path.join(archive_dir, file)
            try:
                with zipfile.ZipFile(file_path, 'r') as zf:
                    for name in zf.namelist():
                        if name.endswith('.jsonl'):
                            with zf.open(name) as f:
                                for line in f:
                                    try:
                                        row = json.loads(line.decode('utf-8'))
                                        content = row.get('content', '')
                                        if keyword.lower() in content.lower():
                                            results.append(f"[来自归档 {file}] {row.get('role')}: {content}")
                                            if len(results) >= limit:
                                                return results
                                    except Exception:
                                        pass
            except Exception as e:
                pass
        return results

    # ---------- True L1 Working Memory ----------
    def upsert_l1_working(self, user_id: str, key: str, value: str):
        """写入/更新 L1，返回 record_id（供向量化使用）"""
        now = time.time()
        conn = self._conn()
        try:
            # 检查是否存在该 key
            row = conn.execute("SELECT id FROM l1_working WHERE user_id = ? AND key = ?", (user_id, key)).fetchone()
            if row:
                rid = row["id"]
                conn.execute("UPDATE l1_working SET value = ?, updated_at = ? WHERE id = ?", (value, now, rid))
            else:
                cur = conn.execute("INSERT INTO l1_working (user_id, key, value, updated_at) VALUES (?, ?, ?, ?)", (user_id, key, value, now))
                rid = cur.lastrowid
            conn.commit()
            return rid
        finally:
            conn.close()

    def get_l1_working(self, user_id: str, limit: int = 20):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, key, value, updated_at FROM l1_working WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?",
                (user_id, limit)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_l1_working(self, row_id: int):
        conn = self._conn()
        try:
            conn.execute("DELETE FROM l1_working WHERE id = ?", (row_id,))
            conn.commit()
        finally:
            conn.close()

    def delete_l1_working_by_key(self, user_id: str, key: str):
        conn = self._conn()
        try:
            conn.execute("DELETE FROM l1_working WHERE user_id = ? AND key = ?", (user_id, key))
            conn.commit()
        finally:
            conn.close()

    # ---------- 页面 API 专用：单事务跨表移动 ----------
    def move_l0_atomic(self, rid: int, target: str, user_id: str) -> bool:
        """把一条 L0 记录移动到 L1 或 L2。写入目标表与删除源表在同一事务内完成。

        返回 True 表示移动成功；False 表示记录不存在或不属于该用户。
        """
        if target not in ("l1", "l2"):
            raise ValueError("target 只能是 l1 或 l2")
        now = time.time()
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM l0_profile WHERE id = ? AND user_id = ?", (rid, user_id)
            ).fetchone()
            if not row:
                return False
            if target == "l1":
                exist = conn.execute(
                    "SELECT id FROM l1_working WHERE user_id = ? AND key = ?",
                    (user_id, row["key"]),
                ).fetchone()
                if exist:
                    conn.execute(
                        "UPDATE l1_working SET value = ?, updated_at = ? WHERE id = ?",
                        (row["value"], now, exist["id"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO l1_working (user_id, key, value, updated_at) VALUES (?, ?, ?, ?)",
                        (user_id, row["key"], row["value"], now),
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO l2_events (user_id, event_time, content, entities, sentiment, tags, importance, created_at, emotion_note)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, now, f"[{row['key']}] {row['value']}", "[]", "neutral", "[]", 0.5, now, ""),
                )
            conn.execute("DELETE FROM l0_profile WHERE id = ? AND user_id = ?", (rid, user_id))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
