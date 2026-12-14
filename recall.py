"""第四层 · 召回融合。

解决的问题（基线实测暴露的三条）：
  一 · event_stream 2765 条原文从未进检索池
  二 · auto_facts 944 条专名没参与召回
  三 · 向量优先、关键词兜底，专名类问题被挤掉

做法：
  · 三路并行检索，不设主次：专名路（auto_facts + 原文里的符号命中）、关键词路（原文中文词）、摘要路（L1/L2）
  · 用 RRF（倒数排名融合）合并，不比较不同路的原始分数
  · 专名精确命中额外加权：端口、路径、编号这类问题，命中就是命中，不该被语义分稀释
  · 输出带出处（event_id / 表名 + id），可回查第二层证据

本模块不依赖 AstrBot，可离线跑测试。
"""

import math
import re
import sqlite3
import struct

if __package__:
    from .extractor import extract
else:
    from extractor import extract

RRF_K = 60
VEC_MIN_SIM = 0.5      # 原文向量最低相似度（低于此不入池）


def _like(text: str) -> str:
    """把外部文本转成 LIKE 参数：转义通配符，配 ESCAPE '\\' 使用。

    与 data_reader._like 同一口径：% 和 _ 一律按字面处理，
    避免「100%」把「1000」也捞上来。
    """
    raw = str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{raw}%"


def _cos(a, b):
    if len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if not na or not nb:
        return 0.0
    return dot / (na ** 0.5 * nb ** 0.5)


def _blob_to_vec(blob):
    n = len(blob) // 4
    return struct.unpack(f"{n}f", blob)
_LAST_DEBUG = {}
# 专名命中在融合分上的额外加成（原始 RRF 分约 1/61≈0.016 起）
SYMBOL_BONUS = 0.05
MAX_EVENT_CANDIDATES = 400

# 两路查询都在截断前校验归属和证据；不可核实的专名不影响原文独立命中。
_VERIFIED_FACTS = """
    SELECT f.kind, f.value, f.surface
    FROM auto_facts AS f
    JOIN event_stream AS e ON e.id = f.event_id AND e.user_id = f.user_id
    WHERE f.user_id = ? AND e.kind = 'chat'
      AND cyrene_fact_matches(f.kind, f.value, f.surface, e.content)
"""

_STOP = {
    "什么", "怎么", "哪个", "哪些", "为什么", "多少", "是不是", "有没有", "一下",
    "我们", "咱们", "现在", "之前", "上次", "那次", "这个", "那个", "怎么配",
    "是什么", "干什么", "怎么才算", "在哪儿", "从哪儿", "几点",
}

# 问句里自带的符号型线索（直接当专名去查原文）
_SYM = re.compile(
    r"(?:https?://[^\s，。、；）)\]}\"'`]+)"
    r"|(?<![\w./:\-])(/(?:root|mnt|opt|etc|var|usr|home|tmp|srv|data)(?:/[\w.\-@+]+)+)"
    r"|(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5})?"
    r"|\b[\w\-]{1,40}\.(?:py|md|json|db|log|zip|sh|txt|ya?ml|toml|ini)\b"
    r"|\b(?:DL\d{6}|U\d{2}G\d{5}\.\d{2}|20\d{8})\b"
    r"|\b\d{1,2}:\d{2}\b"
)


def _fact_matches(kind, value, surface, content):
    """旧记录可缺片段，但有片段时须出自原文，专名值也须独立核对。"""
    if not isinstance(content, str) or not isinstance(value, str) or not value.strip():
        return False
    if surface not in (None, "") and (
        not isinstance(surface, str) or not surface.strip() or surface not in content
    ):
        return False
    if value in content:
        return True
    # 错误码、命令可能经过归一化（如 HTTP: 401 → HTTP 401），只对这种情况重提取。
    return kind in ("error", "cmd") and any(
        k == kind and v == value for k, v, _ in extract(content)
    )


def _zh_tokens(q: str):
    """中文按 2-3 字滑窗切，去停用词；够用且零依赖，不引分词库。"""
    out = []
    for seg in re.findall(r"[\u4e00-\u9fff]+", q):
        for n in (3, 2):
            for i in range(len(seg) - n + 1):
                t = seg[i:i + n]
                if t not in _STOP:
                    out.append(t)
    # 保序去重
    seen, res = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            res.append(t)
    return res[:12]


def _sym_tokens(q: str):
    return [m.group(0).strip("，。、；:：,;") for m in _SYM.finditer(q or "")]



def _window(text: str, needles, width: int = 600) -> str:
    """长文本只留命中词周围的一段，而不是从头切——答案往往在中间或末尾。"""
    if len(text) <= width:
        return text
    pos = -1
    for nd in needles:
        if not nd:
            continue
        i = text.find(nd)
        if i >= 0 and (pos < 0 or i < pos):
            pos = i
    if pos < 0:
        return text[:width] + "…"
    lo = max(0, pos - width // 3)
    hi = min(len(text), lo + width)
    lo = max(0, hi - width)
    return ("…" if lo else "") + text[lo:hi] + ("…" if hi < len(text) else "")



def _too_weak(conn, user_id, query: str, syms, names, zhs) -> bool:
    """判断这个问题值不值得召回。

    依据：真实对话里「希望顺利」「好的」这类短句也会触发召回，把几年前的事件硬拉进来，
    既占预算又误导。所以无专名线索时，要求问句足够具体、且至少有一个稀有词。
    """
    if syms or names:
        return False
    if len(query.strip()) < 6:
        return True
    if not zhs:
        return True
    for t in zhs:
        df = conn.execute(
            "SELECT COUNT(*) FROM event_stream WHERE kind='chat' AND user_id=? AND content LIKE ? ESCAPE '\\'",
            (user_id, _like(t))
        ).fetchone()[0]
        if df <= 200:          # 至少命中一个不那么烂大街的词
            return False
    return True


def recall(storage, user_id: str, query: str, limit: int = 12, budget_chars: int = 3500, query_vector=None):
    """返回 [{source, ref, text, score, why}]，按融合分降序。

    source: 'fact' 专名库 / 'event' 原文 / 'l1' 工作记忆 / 'l2' 长期事件
    ref:    可回查的标识（event_stream.id 或 表名:id）
    """
    query = (query or "").strip()
    if not query or not user_id or type(user_id) not in (str, int):
        return []
    user_id = str(user_id)
    if not user_id.strip() or not user_id.isprintable():
        return []
    syms = _sym_tokens(query)
    zhs = _zh_tokens(query)
    conn = storage._conn()
    conn.row_factory = sqlite3.Row
    ranks = {"sym": [], "kw": [], "sum": [], "vec": []}
    docs = {}

    names = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_\-]{2,}", query)
             if w.lower() not in ("http", "https", "the", "and", "www")]

    def remember(source, ref, text, why):
        key = (source, ref)
        if key not in docs and text:
            docs[key] = {"source": source, "ref": ref, "text": text.strip(), "why": set()}
        if key in docs:
            docs[key]["why"].add(why)

    try:
        if _too_weak(conn, user_id, query, syms, names, zhs):
            return []
        if syms or names:
            conn.create_function("cyrene_fact_matches", 4, _fact_matches)

        # ---------- 专名路 A：auto_facts 命中 ----------
        if syms:
            ph = " OR ".join(["f.value LIKE ? ESCAPE '\\'"] * len(syms))
            args = [_like(s) for s in syms]
            for r in conn.execute(
                _VERIFIED_FACTS + f" AND ({ph}) ORDER BY f.hits DESC, f.id ASC LIMIT 20",
                [user_id] + args
            ):
                ref = f"fact:{r['kind']}:{r['value']}"
                remember("fact", ref, f"{r['value']}（出现在原文：{r['surface'] or '—'}）", "专名库")
                ranks["sym"].append((ref, "fact", None))

        # ---------- 专名路 A2：问句里的英文名（openlist、dsh…）去专名库的原文片段里找 ----------
        if names:
            ph = " OR ".join(["f.value LIKE ? ESCAPE '\\' OR f.surface LIKE ? ESCAPE '\\'"] * len(names))
            args = []
            for n in names:
                args.extend([_like(n), _like(n)])
            for r in conn.execute(
                _VERIFIED_FACTS + f" AND ({ph}) ORDER BY f.hits DESC, f.id ASC LIMIT 10",
                [user_id] + args
            ):
                ref = f"fact:{r['kind']}:{r['value']}"
                remember("fact", ref, f"{r['value']}（出现在原文：{r['surface'] or '—'}）", "名号关联")
                ranks["sym"].append((ref, "fact", None))

        # ---------- 专名路 B：问句自带符号去原文里查 ----------
        if syms:
            ph = " OR ".join(["content LIKE ? ESCAPE '\\'"] * len(syms))
            args = [_like(s) for s in syms]
            for r in conn.execute(
                f"SELECT id, role, content, created_at FROM event_stream WHERE kind='chat' AND user_id=? AND ({ph})"
                f" ORDER BY id DESC LIMIT ?", [user_id] + args + [MAX_EVENT_CANDIDATES]
            ):
                remember("event", f"event:{r['id']}", r["content"], "专名命中")
                ranks["sym"].append((f"event:{r['id']}", "event", None))

        # ---------- 关键词路：原文中文词 ----------
        if zhs:
            ph = " OR ".join(["content LIKE ? ESCAPE '\\'"] * len(zhs))
            args = [_like(s) for s in zhs]
            # 稀有词加权：出现得越少的词，命中它越说明贴题
            w = {}
            for t in zhs:
                df = conn.execute(
                    "SELECT COUNT(*) FROM event_stream WHERE kind='chat' AND user_id=? AND content LIKE ? ESCAPE '\\'",
                    (user_id, _like(t))
                ).fetchone()[0]
                w[t] = 1.0 / (1.0 + math.log(df + 1))
            cand = []
            for r in conn.execute(
                f"SELECT id, content FROM event_stream WHERE kind='chat' AND user_id=? AND ({ph})"
                f" ORDER BY id DESC LIMIT ?", [user_id] + args + [MAX_EVENT_CANDIDATES]
            ):
                content = r["content"] or ""
                score = sum(w[t] for t in zhs if t in content)
                cand.append((round(score, 4), r["id"], content))
            cand.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for cover, rid, content in cand[:60]:
                remember("event", f"event:{rid}", content, f"关键词分{cover}")
                ranks["kw"].append((f"event:{rid}", "event", None))

        # ---------- 向量路：原文语义（2026-11-30 补完 2779 条后启用） ----------
        if query_vector:
            scored = []
            for r in conn.execute(
                "SELECT e.record_id, e.vector FROM embeddings e"
                " JOIN event_stream s ON s.id = e.record_id"
                " WHERE e.record_type='event' AND s.kind='chat' AND s.user_id=?", (user_id,)
            ):
                sim = _cos(query_vector, _blob_to_vec(r["vector"]))
                if sim >= VEC_MIN_SIM:
                    scored.append((sim, r["record_id"]))
            scored.sort(reverse=True)
            for sim, rid in scored[:8]:
                r = conn.execute(
                    "SELECT content FROM event_stream WHERE id=? AND kind='chat' AND user_id=?",
                    (rid, user_id)).fetchone()
                if r and r["content"]:
                    remember("event", f"event:{rid}", r["content"], f"语义{sim:.2f}")
                    ranks["vec"].append((f"event:{rid}", "event", None))

        # ---------- 摘要路：L1 / L2 ----------
        if zhs:
            ph = " OR ".join(["(content LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"] * len(zhs))
            args = []
            for t in zhs:
                args.extend([_like(t), _like(t)])
            for r in conn.execute(
                f"SELECT id, content FROM l2_events WHERE user_id=? AND ({ph})"
                f" ORDER BY importance DESC, id DESC LIMIT 20", [user_id] + args
            ):
                remember("l2", f"l2:{r['id']}", r["content"], "摘要关键词")
                ranks["sum"].append((f"l2:{r['id']}", "l2", None))

            ph = " OR ".join(["key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\'"] * len(zhs))
            args = []
            for t in zhs:
                args.extend([_like(t), _like(t)])
            for r in conn.execute(
                f"SELECT id, key, value FROM l1_working WHERE user_id=? AND ({ph}) LIMIT 20",
                [user_id] + args
            ):
                remember("l1", f"l1:{r['id']}", f"{r['key']}: {r['value']}", "工作记忆")
                ranks["sum"].append((f"l1:{r['id']}", "l1", None))

        # L0 常驻画像：与 L1 同级，但要独立于 L1 是否存在
        if zhs:
            ph = " OR ".join(["key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\'"] * len(zhs))
            args = []
            for t in zhs:
                args.extend([_like(t), _like(t)])
            l0_rows = list(conn.execute(
                f"SELECT category, key, value FROM l0_profile WHERE user_id=? AND ({ph}) LIMIT 20",
                [user_id] + args
            ))
            # 画像条目按命中词数排序：不排的话 SQL 按插入顺序返回，
            # 「服务器升级策略」会被「设备称呼约定」这类同词不同题的条目挡在后面。
            l0_rows.sort(key=lambda r: sum(1 for t in zhs if t in (r["key"] or "") or t in (r["value"] or "")), reverse=True)
            for r in l0_rows:
                remember("l0", f"l0:{r['category']}:{r['key']}", f"{r['key']}: {r['value']}", "常驻画像")
                ranks["sum"].append((f"l0:{r['category']}:{r['key']}", "l0", None))
    finally:
        conn.close()

    # 摘要路内部排序：常驻画像 > 工作记忆 > 长期事件（同一路里分数不比较来源，只排先后）
    _prio = {"l0": 0, "l1": 1, "l2": 2}
    ranks["sum"].sort(key=lambda t: _prio.get(t[1], 9))

    _LAST_DEBUG.clear()
    _LAST_DEBUG.update({k: len(v) for k, v in ranks.items()})
    _LAST_DEBUG["docs"] = len(docs)
    _LAST_DEBUG["zhs"] = zhs

    # ---------- RRF 融合 ----------
    # 各路权重：专名 > 关键词 > 摘要 > 语义。
    # 语义权重最低是有实测依据的——等权时它会把专名精确命中挤下去（十题从 8/10 掉到 7/10）。
    WEIGHTS = {"sym": 1.0, "kw": 0.9, "sum": 0.8, "vec": 0.5}
    score = {}
    for name, lst in ranks.items():
        w = WEIGHTS.get(name, 1.0)
        for rank, (ref, source, _) in enumerate(lst):
            key = (source, ref)
            score[key] = score.get(key, 0.0) + w * (1.0 / (RRF_K + rank + 1))

    # 专名路命中额外加成；出现在两路以上再加一点
    sym_hits = {(s, r) for r, s, _ in ranks["sym"]}
    for key in score:
        if key in sym_hits:
            score[key] += SYMBOL_BONUS
        if len(docs.get(key, {}).get("why", ())) >= 2:
            score[key] += 0.02

    ordered = sorted(score.items(), key=lambda kv: kv[1], reverse=True)

    # 保底：摘要路（常驻画像/工作记忆/长期事件）至少留一条位置。
    # 实测证据：不保底时，语义路塞进来的原文会把「服务器升级策略」这类画像条目挤出前十。
    if ranks["sum"]:
        first_sum = (ranks["sum"][0][1], ranks["sum"][0][0])
        if first_sum not in [k for k, _ in ordered[:10]]:
            # 注意：ordered 的元素是 (key, score)，直接插裸 key 会让后面的解包炸掉
            score[first_sum] = score.get(first_sum, 0.0) + 0.01
            ordered = sorted(score.items(), key=lambda kv: kv[1], reverse=True)
    out, used = [], 0
    for (source, ref), sc in ordered:
        d = docs.get((source, ref))
        if not d:
            continue
        text = d["text"]
        if len(text) > 600:
            # 每条只留 600 字，但切在命中词附近，避免把答案句切掉
            text = _window(text, syms + zhs, 600)
        if used + len(text) > budget_chars and out:
            break
        used += len(text)
        out.append({
            "source": source,
            "ref": ref,
            "text": text,
            "score": round(sc, 4),
            "why": "/".join(sorted(d["why"])),
        })
        if len(out) >= limit:
            break
    return out
