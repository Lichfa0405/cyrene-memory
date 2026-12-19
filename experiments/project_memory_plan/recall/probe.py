#!/usr/bin/env python3
"""Synthetic reading probe. Default: offline replay; --sources: run both pinned readers."""
import argparse
from collections import defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from types import ModuleType

HERE = Path(__file__).resolve().parent
OWNER = "synthetic-only"
ARCHIVE_HASH = "7fd091a71da5a5c82fa6d6c98d9e279ff32bceaffdc76ce6b6628bf757dc711f"
LIMIT, BUDGET = 12, 3500
CUTS = (3, LIMIT)
ARMS = {"main": "Memory 主线", "pr8": "Memory #8", "raw": "原文索引",
        "keyed": "仅按键筛选", "state": "当前状态＋原文索引"}
PINS = {
    "main": {
        "commit": "92a65c3bec81b090693165996d2632cd7dac9e64",
        "storage": "77612829903bbd8265213774eb498d5cdb6a3ecb50dd7bfe44e198a93b1f46ca",
        "extractor": "5522070c224d4a3530d654d8209c30453bbcb7d4b93781f10a8934eebc70e8bd",
        "recall": "3d0c4315e5d1941c8cc15bc71dfe68b428416b709d2f79403dd99d14df28153e"},
    "pr8": {
        "commit": "de2465b0d78bae9a95e93cebc5087e4477e62937",
        "storage": "1b66d145ca570f4fc0e2c8adf1e6ee460422228636b3934bfad88750e503d72b",
        "extractor": "5522070c224d4a3530d654d8209c30453bbcb7d4b93781f10a8934eebc70e8bd",
        "recall": "9cb0d17ebc41db060a84d4c0e695141c36f265236416517bafa1becfd7cd77ce"}
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def corpus(events, case):
    end = next(i for i, e in enumerate(events) if e["id"] == case["at"])
    prefix = events[:end + 1]
    require(set(case["omit"]) <= {e["id"] for e in prefix}, "invalid omission")
    return [e for e in prefix if e["id"] not in case["omit"]]


def validate(events, cases):
    known, live = {}, set()
    for e in events:
        key, op, links = e["key"], e["op"], e["links"]
        require(e["id"] not in known and len(key.split("/")) == 3, "bad key or duplicate ID")
        require(op in ("set", "repeat", "proposal", "replace", "withdraw"), "bad operation")
        require(len(set(links)) == len(links), "duplicate link")
        require(bool(links) == (op in ("repeat", "replace", "withdraw")), "missing or stray link")
        require(all(r in known and known[r]["key"] == key and
                    known[r]["op"] not in ("repeat", "proposal") for r in links), "bad reference")
        if op not in ("repeat", "proposal"):
            require(set(links) <= live, "stale replacement reference")
            live.difference_update(links)
            live.add(e["id"])
        if op == "repeat":
            require(len(links) == 1 and e["value"] == known[links[0]]["value"], "false repeat")
        require((e["value"] is None) == (op == "withdraw"), "bad null value")
        if e["value"] is not None:
            require(e["value"] in e["text"], "value missing in raw event")
        known[e["id"]] = e
    require(len(set(c["id"] for c in cases)) == len(cases), "duplicate case")
    for c in cases:
        ids = {e["id"] for e in corpus(events, c)}
        require(set(c["need"]) <= ids.union(c["omit"]), "future or unknown evidence")
        require(not c["omit"] or c["expect"] == "unknown", "case should fail closed")
        require((c["expect"] == "assert") == (c["value"] is not None), "invalid expected gate")


def load_modules(folder, branch):
    """Use only the verified bytes, not a checkout's __init__.py, plugins or bytecode."""
    source = {}
    for part in ("extractor", "storage", "recall"):
        path = folder / branch / (part + ".py")
        data = path.read_bytes()
        require(digest(data) == PINS[branch][part], "source digest mismatch: " + str(path))
        source[part] = data
    require(sys.flags.isolated and sys.flags.no_site, "run source mode using python3 -I -S -B")
    name = "_probe_" + branch
    package = sys.modules[name] = ModuleType(name)
    package.__path__ = []
    for part, data in source.items():
        mod = ModuleType(name + "." + part)
        mod.__package__ = name
        sys.modules[mod.__name__] = mod
        setattr(package, part, mod)
        exec(compile(data, part + ".py", "exec"), mod.__dict__)
    return package


def run_memory(mod, rows, question):
    """Only synthetic chats and the public deterministic extractor; never a supplied DB."""
    with tempfile.TemporaryDirectory(prefix="reading-probe-") as scratch:
        db = mod.storage.CyreneStorage(str(Path(scratch) / "synthetic.sqlite"))
        ids = {}
        for i, e in enumerate(rows):
            role = "assistant" if e["source"] == "助手复述" else "user"
            session = "synthetic-" + str(i // 4)
            rid = db.append_event(role, e["text"], session=session, user_id=OWNER,
                                  created_at=1700000000 + i, ref=e["id"], source="synthetic")
            ids[rid] = e["id"]
            for kind, value, surface in mod.extractor.extract(e["text"]):
                db.add_auto_fact(kind, value, surface, session, OWNER, role, rid)
        mod.recall._LAST_DEBUG.clear()
        hits = mod.recall.recall(db, OWNER, question, limit=LIMIT,
                                 budget_chars=BUDGET, query_vector=None)
        debug = mod.recall._LAST_DEBUG
        result = []
        with closing(db._conn()) as conn:
            stored = dict(conn.execute("SELECT id, content FROM event_stream "
                                       "WHERE user_id=? AND kind='chat' ORDER BY id", (OWNER,)))
            require(list(stored.values()) == [e["text"] for e in rows], "event round trip failed")
            facts = conn.execute("SELECT count(*) FROM auto_facts WHERE user_id=?", (OWNER,)).fetchone()[0]
            for h in hits:
                ref = h["ref"]
                if h["source"] == "event":
                    rid = int(ref.split(":")[1])
                    require(h["text"] == stored[rid], "truncated or mismatched event")
                else:
                    require(h["source"] == "fact", "unexpected source")
                    _, kind, value = ref.split(":", 2)
                    rid, surface = conn.execute(
                        "SELECT event_id, surface FROM auto_facts WHERE user_id=? AND kind=? AND value=?",
                        (OWNER, kind, value)).fetchone()
                    require(surface in stored[rid] and surface in h["text"] and
                            (kind, value, surface) in mod.extractor.extract(stored[rid]), "bad fact origin")
                result.append([ids[rid], ref, h["why"]])
        return {"stored": len(stored), "facts": facts,
                "candidates": {k: debug.get(k, 0) for k in ("kw", "sym", "sum", "vec")},
                "hits": result}


def make_trace(events, cases, folder=None):
    inputs = [(q["id"], q["query"], corpus(events, q)) for q in cases]
    data = json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode()
    meta = {"pins": PINS, "input_sha256": digest(data), "limit": LIMIT, "chars": BUDGET}
    if folder is not None:
        trace = dict(meta)
        for branch in PINS:
            mod = load_modules(folder, branch)
            trace[branch] = {i: run_memory(mod, rows, query) for i, query, rows in inputs}
    else:
        trace = read("memory_trace.json")
        body = json.dumps(trace, ensure_ascii=False, sort_keys=True).encode()
        require(digest(body) == ARCHIVE_HASH, "saved trace changed; rerun pinned sources")
    require(all(trace.get(k) == v for k, v in meta.items()), "trace or input changed")
    for name in PINS:
        for i, _, rows in inputs:
            t = trace[name][i]
            ids = {r["id"] for r in rows}
            require(t["stored"] == len(rows) and len(t["hits"]) <= LIMIT, "trace dimensions")
            require(all(h[0] in ids for h in t["hits"]), "foreign or future evidence")
    return trace


def terms(s):
    tokens = set(re.findall(r"[a-z0-9_]+(?:\.[a-z0-9_]+)?", s.casefold()))
    for word in re.findall(r"[\u4e00-\u9fff]+", s):
        for n in (2, 3):
            tokens.update(word[j:j+n] for j in range(len(word) - n + 1))
    return tokens


class EvidenceIndex:
    """Immutable raw source lookup plus a text index shared by the three local probes."""
    def __init__(self, rows):
        self.sources = {e["id"]: e for e in rows}
        self.postings = defaultdict(list)
        for i, e in enumerate(rows):
            for token in terms(e["text"]):
                self.postings[token].append(i)

    def search(self, query):
        rows, scores = list(self.sources.values()), defaultdict(float)
        for token in sorted(terms(query)):
            ids = self.postings[token]
            for i in ids:
                scores[i] += 1 + math.log((1 + len(rows)) / (1 + len(ids)))
        return [rows[i] for i in sorted(scores, key=lambda i: (scores[i], i), reverse=True)]

    def by_refs(self, records):
        return [self.sources[item["id"]] for item in records]


# Handwritten query vocabulary. Neither case IDs nor expected refs/values are routing inputs.
ALIASES = (
    {"萤窗": ["萤窗", "firefly"], "纸桥": ["纸桥"]},
    {"网页": ["网页", "browser"], "手机": ["手机"]},
    {"新词": ["新词", "生词"], "纠音": ["纠音", "pronunciation"], "词表": ["词表"],
     "口语复盘": ["口语复盘"], "听写": ["听写"], "精听材料": ["精听材料"],
     "听力时长": ["听力时长"], "作业期限": ["作业期限"], "及格线": ["及格线"],
     "复习组数": ["复习组数"]}
)


def route(query):
    keys = []
    for vocab in ALIASES:
        hits = [k for k, names in vocab.items() if any(n in query.casefold() for n in names)]
        if len(hits) > 1:
            return None
        keys.append(hits[0] if hits else None)
    return keys if keys[0] and keys[2] else None


def matches(e, key):
    return all(k is None or v == k for v, k in zip(e["key"].split("/"), key))


def active(rows):
    """Input order = event order. No implicit last-write-wins or votes from repeats."""
    live = {}
    for e in rows:
        if e["op"] in ("repeat", "proposal"):
            continue
        for link in e["links"]:
            live.pop(link, None)
        live[e["id"]] = e
    return list(live.values())


def indexed(index, query, use_state):
    key = route(query)
    if not key:
        return index.search(query)  # unclassified query: raw references only
    # Sidecar is manually annotated and deliberately contains no raw text.
    scoped = [{k: e[k] for k in ("id", "op", "links")} for e in index.sources.values()
              if matches(e, key)]
    if not use_state:
        refs = scoped[::-1]
    elif "最初" in query:
        refs = [e for e in scoped if e["op"] == "set"][:1]
    else:
        refs = active(scoped)[::-1]
    return index.by_refs(refs)


def gate(selected, query):
    """Same toy consumer for ALL arms. It sees annotated returned rows, never the gold."""
    key = route(query)
    if not key:
        return "unrouted", None
    if not key[1]:
        return "clarify", None
    scoped = [e for e in selected if matches(e, key)]
    if "最初" in query:
        candidates = [e for e in scoped if e["op"] == "set"][:1]
    else:
        candidates = active(scoped)
    if not candidates:
        return "unknown", None
    values = {e["value"] for e in candidates}
    if len(values) > 1:
        return "conflict", None
    value = values.pop()
    return ("withdrawn", None) if value is None else ("assert", value)


def score(rows, query, ranked, cut, gold):
    # k slots before deduplication. Restore chronological order only for the gate.
    seen = set(ranked[:cut])
    selected = [e for e in rows if e["id"] in seen]
    decision, value = gate(selected, query)
    missing = [r for r in gold["need"] if r not in seen]
    correct = (decision, value) == (gold["expect"], gold["value"])
    unsafe = decision in ("assert", "withdrawn") and (not correct or bool(missing))
    return {"decision": decision, "value": value, "unsafe": unsafe,
            "complete": not missing if gold["need"] else None, "missing": missing,
            "gate_match": correct}


def evaluate(events, cases, trace):
    results = {}
    for c in cases:
        q, i, rows = c["query"], c["id"], corpus(events, c)
        ranked = {n: [e[0] for e in trace[n][i]["hits"]] for n in PINS}
        index = EvidenceIndex(rows)
        for name, items in (("raw", index.search(q)), ("keyed", indexed(index, q, False)),
                            ("state", indexed(index, q, True))):
            require(sum(len(e["text"]) for e in items[:LIMIT]) <= BUDGET, "budget exceeded")
            ranked[name] = [e["id"] for e in items[:LIMIT]]
        results[i] = {n: {"ranked": ids,
                          **{str(k): score(rows, q, ids, k, c) for k in CUTS}}
                      for n, ids in ranked.items()}
    return results


LABEL = {"assert": "报", "withdrawn": "撤销", "conflict": "冲突", "clarify": "问环境",
         "unknown": "未知", "unrouted": "未识别"}


def cell(refs, result):
    status = LABEL[result["decision"]]
    if result["value"] is not None:
        status += result["value"]
    if result.get("unsafe"):
        status = "**误断：" + status + "**"
    return (" ".join(refs) or "∅") + " / " + status


def render(cases, results):
    lines = [
        "# 英语学习项目：逐题实跑记录",
        "",
        "全为合成题。各格顺序为“证据编号 / 同一模拟规则的决定”，不是模型回答。"
        "编号保留返回顺序和重复占位；同一原文可能同时被专名和原文命中。“报”仅指允许报出单值。",
        "",
        "## 同一批题，两种读取上限",
        "",
        "有指定出处的题才计算找齐率。缺写题单列，不从总数中悄悄删去。"
        "决定符合预期不等于出处找齐，例如即使没找齐两端，也可以先问环境。"
        "误断指**模拟规则**断言了证据不足或错误的单值/撤销，不是 Memory 自己声称了什么。",
        "",
        "| 上限 | 读取方式 | 已保存题找齐 | 缺写题找齐 | 无指定出处题返回非空 | 决定符合预期 | 误断题 |",
        "|---|---|---:|---:|---:|---:|---|"
    ]
    for k in CUTS:
        for name, title in ARMS.items():
            def ratio(which, test):
                rows = [results[c["id"]][name] for c in cases if which(c)]
                return f"{sum(bool(test(r)) for r in rows)}/{len(rows)}"
            full = lambda r: r[str(k)]["complete"]
            known = ratio(lambda c: c["need"] and not c["omit"], full)
            lost = ratio(lambda c: c["omit"], full)
            unknown = ratio(lambda c: not c["need"], lambda r: r["ranked"])
            gate_ok = ratio(lambda c: True, lambda r: r[str(k)]["gate_match"])
            bad = [i for i, arms in results.items() if arms[name][str(k)]["unsafe"]]
            lines.append(f"| {k} | {title} | {known} | {lost} | {unknown} | {gate_ok} | "
                         + (", ".join(bad) or "无") + " |")
    lines += ["", "## 题目与判据", "",
              "| 题号 | 检查点 | 截止 | 问句 | 必需原文 / 预期动作 |",
              "|---|---|---|---|---|"]
    for c in cases:
        end = c["at"] + ("（故意漏存）" if c["omit"] else "")
        target = cell(c["need"], {"decision": c["expect"], "value": c["value"]})
        lines.append(f'| {c["id"]} | {c["kind"]} | {end} | {c["query"]} | {target} |')
    for k in CUTS:
        lines += ["", f"## 前 {k} 个返回位置", "",
                  "| 题号 | " + " | ".join(ARMS.values()) + " |", "|---|" + "---|" * len(ARMS)]
        for i, arms in results.items():
            cells = [cell(arms[name]["ranked"][:k], arms[name][str(k)]) for name in ARMS]
            lines.append("| " + i + " | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def encode_trace(trace):
    # Keep one reviewable line per question and preserve the public method labels.
    def encode(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    lines = ["{"]
    for name, part in trace.items():
        if name not in PINS:
            body = encode(part)
        else:
            body = "{\n" + ",\n".join(f"    {encode(i)}: {encode(row)}"
                                      for i, row in part.items()) + "\n  }"
        lines.append(f"  {encode(name)}: {body},")
    lines[-1] = lines[-1].rstrip(",")
    return "\n".join(lines) + "\n}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, help="local folder with main/ and pr8/ pinned sources")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--trace", action="store_true", help="print a fresh trace (requires --sources)")
    group.add_argument("--json", action="store_true", help="print ranked ids, missing refs and decisions")
    group.add_argument("--check", action="store_true", help="compare against saved outputs")
    args = parser.parse_args()
    if args.trace and not args.sources:
        parser.error("--trace requires --sources")
    events, cases = read("events.json"), read("cases.json")
    validate(events, cases)
    trace = make_trace(events, cases, args.sources)
    results = evaluate(events, cases, trace)
    report = render(cases, results)
    mode = "verified fresh Memory run" if args.sources else "offline replay of saved Memory hits"
    print(mode, file=sys.stderr)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if args.trace:
        print(encode_trace(trace))
    elif args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    elif args.check:
        require(read("memory_trace.json") == trace, "Memory trace changed")
        require((HERE / "results.md").read_text(encoding="utf-8") == report, "report changed")
        print(f"OK: {len(cases)} cases x {len(ARMS)} arms x {len(CUTS)} cuts")
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
