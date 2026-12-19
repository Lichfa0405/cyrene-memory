"""Final pre-send filtering for the designated QQ private route."""
from __future__ import annotations
import re

_NORM = re.compile(r"[\s\W_]+", re.UNICODE)


def _norm(text: str) -> str:
    return _NORM.sub("", str(text)).casefold()


def filter_chain(chain, *, allow: bool, live: str = "", blocked=(), marker: str = ""):
    """Return (kept_chain, stripped_count). Fail-closed for shared bodies.

    Live published progress is allowed; revoked/history bodies and the synthetic
    marker (after whitespace/punctuation rewriting) are stripped from the chain.
    Normal non-shared messages pass through.
    """
    live_n = _norm(live) if allow and live else ""
    blocked_n = [n for n in (_norm(b) for b in blocked) if n]
    marker_n = _norm(marker) if marker else ""
    kept, stripped = [], 0
    for comp in chain:
        text = str(getattr(comp, "text", ""))
        tn = _norm(text)
        hit = False
        if tn:
            for bn in blocked_n:
                if bn and bn in tn and not (live_n and bn in live_n and not (marker_n and marker_n in tn and live_n not in tn)):
                    if bn != live_n or not allow:
                        hit = True
                        break
            if not allow and marker_n and marker_n in tn:
                hit = True
        if hit:
            stripped += 1
            continue
        kept.append(comp)
    return kept, stripped
