"""第三层 · 确定性抽取：零模型调用，正则抓「带符号的专名」。

设计原则（2026-11-30，基于 2761 条真实对话盘点）：
· 只抓高置信模式，宁可漏也不误抽 —— 裸正则会把「00」「01」「失败」当端口和报错
· 端口必须锚定（host:port / 端口 6185），报错码必须锚定（HTTP 401 / retcode=500）
· 每条事实都带 surface（原文片段），出问题时能顺着片段回查原句
"""

import re

# 单条消息最多抽这么多条，防止长文本刷爆库
MAX_FACTS_PER_MESSAGE = 20
MAX_VALUE_LEN = 200
MAX_SURFACE_LEN = 160

_PATH = re.compile(
    r"(?<![\w./:\-])(/(?:root|mnt|opt|etc|var|usr|home|tmp|srv|data)"
    r"(?:/[\w.\-@+]+){1,8})"
)
_URL = re.compile(r"https?://[^\s，。、；）)\]}\"'`<>]+")
_IP = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_PORT_ANCHORED = re.compile(
    r"((?:127\.0\.0\.1|0\.0\.0\.0|localhost|(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,10})):(\d{2,5})(?![\d.])"
)
_PORT_WORD = re.compile(r"(?:端口|port|PORT|Port)\s*[:：=]?\s*(\d{2,5})(?![\d.])")
_HTTP_CODE = re.compile(r"(?:HTTP|http|status|Status|状态码|retcode|返回码|code)\s*[:：=]?\s*(\d{3})(?![\d.])")

# 形如 client.js:735 的是行号，不是端口 —— host 结尾像文件扩展名就丢弃
_BAD_HOST_EXT = {
    "js", "mjs", "cjs", "ts", "py", "md", "json", "db", "txt", "sh", "yml", "yaml",
    "log", "css", "html", "htm", "sql", "toml", "ini", "csv", "zip", "bak",
}
_ERR_NAME = re.compile(
    r"\b(?:ERR[A-Z_]{2,}|ModuleNotFoundError|ImportError|KeyError|TypeError|ValueError"
    r"|AttributeError|OperationalError|TimeoutError|ConnectionRefusedError|PermissionError"
    r"|FileNotFoundError|JSONDecodeError|RuntimeError|IndexError|SyntaxError|OSError)\b"
)
_CMD = re.compile(
    r"\b(systemctl|docker|git|curl|python3?|uv|pip3?|sqlite3|tar|rsync|journalctl"
    r"|npm|node|grep|sed|awk|chmod|chown|mount|ss|netstat)\s+([a-z][a-z\-]{1,14})"
)
_FILE = re.compile(
    r"\b[\w\-]{1,40}\.(?:py|md|json|db|log|zip|sh|txt|ya?ml|toml|ini|docx|xlsx|pdf|csv)\b"
)
_ID = re.compile(r"\b(?:DL\d{6}|U\d{2}G\d{5}\.\d{2}|20\d{8})\b")

_JUNK_VALUES = {
    "2147483647", "2147483648",  # 整数溢出占位，别当学号
    "/root", "/mnt", "/opt", "/etc", "/var", "/tmp", "/data",
}


def _clip(s: str, n: int) -> str:
    s = s.strip().strip("，。、；:：,;")
    return s[:n]


def _valid_ip(v: str) -> bool:
    parts = v.split(".")
    if len(parts) != 4:
        return False
    try:
        if any(int(p) > 255 for p in parts):
            return False
    except ValueError:
        return False
    # 版本号误伤：x.y.z.0 且前三段都很小，如 1.2.3.0 —— 保留，IP 也可能长这样，不额外排除
    return True


def _valid_port(v: str) -> bool:
    try:
        n = int(v)
    except ValueError:
        return False
    return 1 <= n <= 65535


def extract(text: str):
    """返回 [(kind, value, surface)]。

    互斥规则（2026-11-30 按验收意见修订）：
    · 网址整体算一条，URL 内部的 IP 与端口不再单独记账
    · host:port 记成一条 endpoint，不再拆成 IP + 端口两条
    · 只有「孤立出现」的 IP、或「端口 8080」这种独立端口，才单独入库
    目的：一段原文只产出最具体的那一条，不重复记账。
    """
    if not text or len(text) < 4:
        return []
    out = []
    seen = set()
    url_spans = []
    ep_spans = []

    def inside(pos, spans):
        return any(a <= pos < b for a, b in spans)

    def add(kind: str, value: str, s_idx: int = None, e_idx: int = None):
        value = _clip(value, MAX_VALUE_LEN)
        if not value or value in _JUNK_VALUES:
            return
        key = (kind, value)
        if key in seen or len(out) >= MAX_FACTS_PER_MESSAGE:
            return
        seen.add(key)
        if s_idx is not None:
            lo = max(0, s_idx - 40)
            surface = text[lo:min(len(text), e_idx + 40)]
        else:
            surface = ""
        out.append((kind, value, _clip(surface, MAX_SURFACE_LEN)))

    for m in _URL.finditer(text):
        url_spans.append((m.start(), m.end()))
        add("url", m.group(0), m.start(), m.end())

    for m in _PORT_ANCHORED.finditer(text):
        if inside(m.start(), url_spans):
            continue
        host = m.group(1)
        if host not in ("127.0.0.1", "0.0.0.0", "localhost"):
            if "." in host and host.rsplit(".", 1)[-1].lower() in _BAD_HOST_EXT:
                continue
        if not _valid_port(m.group(2)):
            continue
        ep_spans.append((m.start(), m.end()))
        add("endpoint", f"{host}:{m.group(2)}", m.start(), m.end())

    for m in _PORT_WORD.finditer(text):
        if inside(m.start(), url_spans):
            continue
        if _valid_port(m.group(1)):
            add("port", m.group(1), m.start(), m.end())

    for m in _IP.finditer(text):
        if inside(m.start(), url_spans) or inside(m.start(), ep_spans):
            continue
        if _valid_ip(m.group(0)):
            add("ip", m.group(0), m.start(), m.end())

    for m in _PATH.finditer(text):
        if inside(m.start(), url_spans):
            continue
        add("path", m.group(1), m.start(), m.end())

    for m in _HTTP_CODE.finditer(text):
        code = m.group(1)
        if code[0] in ("4", "5"):
            add("error", f"HTTP {code}", m.start(), m.end())

    for m in _ERR_NAME.finditer(text):
        add("error", m.group(0), m.start(), m.end())

    for m in _CMD.finditer(text):
        add("cmd", f"{m.group(1)} {m.group(2)}".strip(), m.start(), m.end())

    for m in _FILE.finditer(text):
        add("file", m.group(0), m.start(), m.end())

    for m in _ID.finditer(text):
        add("id", m.group(0), m.start(), m.end())

    return out


KIND_LABELS = {
    "path": "路径",
    "url": "网址",
    "ip": "IP",
    "port": "端口",
    "endpoint": "主机端口",
    "error": "报错",
    "cmd": "命令",
    "file": "文件",
    "id": "编号",
}
