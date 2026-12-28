"""Conservative, deterministic filtering at the thinker data boundary.

Recognizes explicitly labelled credentials and common token forms. This is not
an arbitrary-secret detector: callers must authorize sources separately, apply
filtering *before* serializing evidence and queries, and still validate the
model's replies and scope. No environment values are read by this module.
"""

from __future__ import annotations

import json
import math
import re

REDACTED = "[REDACTED]"

# Match common fields, not telemetry such as prompt_tokens or token_count.
_LABEL = (r"(?:(?:x[\s_-]*)?api[\s_-]*key|access[\s_-]*token|refresh[\s_-]*token|"
          r"(?:auth|session|oauth|id|bot|csrf)[\s_-]*token|client[\s_-]*secret|private[\s_-]*key|"
          r"secret(?:[\s_-]*access)?[\s_-]*key|password(?:[\s_-]*hash)?|passwd|pwd|secret|token|"
          r"authorization|credentials?|cookie|set-cookie|密码|口令|密钥|令牌|"
          r"访问令牌|刷新令牌|授权令牌|客户端密钥)")
_KEY = re.compile(rf"^{_LABEL}$", re.IGNORECASE)
# Quoted JSON / configuration, shell assignments, and natural-language labels.
# Preserve quoting; quoted values may contain escaped delimiters and spaces.
_ASSIGN = re.compile(
    rf"(?P<prefix>(?<![A-Za-z0-9_-])(?:[\"']?){_LABEL}(?:[\"']?)\s*(?::|：|=|＝|\bis\b|为|是)\s*)"
    r'''(?P<value>\[REDACTED\]|“[^”]*”|‘[^’]*’|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;，；。\]}>"']+)''',
    re.IGNORECASE,
)
# Header credentials/cookies often include spaces and semicolon-separated fields.
_HEADER = re.compile(r"(?im)^(?P<prefix>\s*(?:authorization|proxy-authorization|cookie|set-cookie)\s*:)\s*[^\r\n]+")
_BEARER = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.IGNORECASE)
_JWT = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?![A-Za-z0-9_-])")
_PROVIDER = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}|"
    r"gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|"
    r"xox[baprs]-[A-Za-z0-9-]{12,}|AIza[A-Za-z0-9_-]{30,}|"
    r"AKIA[A-Z0-9]{16}|AK[A-Z][A-Z0-9]{17})(?![A-Za-z0-9_-])"
)
_URI_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@")


def _replace_assignment(match: re.Match) -> str:
    value = match.group("value")
    if value == REDACTED:
        return match.group(0)
    if value[0] in ('"', "'", "“", "‘"):
        return match.group("prefix") + value[0] + REDACTED + value[-1]
    return match.group("prefix") + REDACTED


class _DuplicateJSON(ValueError):
    pass


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _DuplicateJSON("ambiguous JSON")
    return obj


def sanitize_text(value: str) -> str:
    """Return a filtered string. Do not use its result as scope authority."""
    if not isinstance(value, str):
        raise ValueError("invalid privacy text")
    # Message content can be a complete JSON envelope, which must stay valid
    # after filtering. Applying regex to escaped quotation marks could break
    # its syntax or miss a credential. Filter parsed fields and serialize
    # back only if a change is necessary. Plain text remains plain text.
    if value.lstrip().startswith(("{", "[")):
        try:
            structured = json.loads(value, object_pairs_hook=_unique_object)
        except _DuplicateJSON:
            # Do not preserve the original encoding when duplicate fields may
            # hide an earlier credential discarded by a normal JSON decoder.
            return REDACTED
        except (json.JSONDecodeError, RecursionError):
            structured = None
        if isinstance(structured, (dict, list)):
            filtered = sanitize_payload(structured)
            if filtered == structured:
                return value
            return json.dumps(filtered, ensure_ascii=False, separators=(",", ":"))
    # Control characters and a few invisible separators may conceal labels.
    # Keep whitespace and visible text intact for citation and UI rendering.
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u200c\u200d\ufeff]", "", value)
    value = _PEM.sub(REDACTED, value)
    value = _HEADER.sub(lambda m: m.group("prefix") + " " + REDACTED, value)
    # Apply header-style bearer credentials before generic key-value matching.
    value = _BEARER.sub(REDACTED, value)
    value = _URI_USERINFO.sub(lambda m: m.group(1) + REDACTED + "@", value)
    value = _JWT.sub(REDACTED, value)
    value = _PROVIDER.sub(REDACTED, value)
    value = _ASSIGN.sub(_replace_assignment, value)
    return value


def sanitize_payload(value):
    """Filter JSON-compatible material without dropping structural metadata.

    Reject unsupported types/colliding dictionary keys rather than silently
    coercing objects that could contain credentials. This is intentionally
    also used for archived model-facing data and run details.
    """
    if isinstance(value, str):
        return sanitize_text(value)
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, list):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("invalid privacy key")
            safe_key = sanitize_text(key)
            if safe_key in result:
                raise ValueError("duplicate filtered privacy key")
            result[safe_key] = REDACTED if _KEY.fullmatch(safe_key) else sanitize_payload(item)
        return result
    raise ValueError("invalid privacy payload")
