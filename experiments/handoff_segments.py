"""Offline handoff patch experiment. No storage, identity or conflict handling."""

import json
import re
from collections.abc import Iterable, Mapping

# A tagged final line, not headings inferred from a user's free-form notes.
_TAG = re.compile(r"(?:^|\n)\[cyrene-handoff/")
_V1 = "[cyrene-handoff/v1] "
_NAMES = {
    "进展": "进展",
    "进度": "进展",
    "阻塞": "阻塞",
    "卡点": "阻塞",
    "下一步": "下一步",
    "后续": "下一步",
}


def _check_text(value: object) -> None:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("invalid handoff text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("invalid handoff text") from None


def _normalize(
    pairs: Iterable[tuple[str, str | None]],
    *,
    patch: bool = False,
) -> dict[str, str | None]:
    fields: dict[str, str | None] = {}
    for name, value in pairs:
        if not isinstance(name, str) or name not in _NAMES:
            raise ValueError("unknown handoff section")
        key = _NAMES[name]
        if value is not None:
            _check_text(value)
            if not value.strip():
                raise ValueError("blank handoff section")
        elif not patch:
            raise ValueError("unexpected clear in stored handoff")
        if key in fields and fields[key] != value:
            raise ValueError("conflicting handoff sections")
        fields[key] = value
    return fields


def _read(summary: str) -> tuple[str, dict[str, str | None]]:
    marker = _TAG.search(summary)
    if not marker:
        return summary, {}
    # The separator belongs to the trailer, even if the old text ended in LF.
    legacy = summary[: marker.start()]
    trailer = summary[marker.start() :].removeprefix("\n")
    if not trailer.startswith(_V1) or "\n" in trailer or "\r" in trailer:
        raise ValueError("unsupported handoff trailer")
    try:
        # Validate pairs before a JSON decoder can collapse duplicate keys.
        fields = json.loads(trailer[len(_V1) :], object_pairs_hook=_normalize)
    except (ValueError, RecursionError):
        raise ValueError("invalid handoff trailer") from None
    if not isinstance(fields, dict):
        raise ValueError("invalid handoff trailer")
    return legacy, fields


def merge_handoff_sections(summary: str, changes: Mapping[str, str | None]) -> str:
    """Build one full candidate summary from one reviewed snapshot.

    Omitted keys keep their contents. An explicit None deletes that key only.
    Invalid or conflicting inputs raise ValueError; never fall back to replacement.
    """
    _check_text(summary)
    if not isinstance(changes, Mapping):
        raise ValueError("expected a handoff patch")
    legacy, current = _read(summary)
    merged = current.copy()
    for name, value in _normalize(changes.items(), patch=True).items():
        if value is None:
            merged.pop(name, None)
        else:
            merged[name] = value
    if merged == current:
        return summary
    if not merged:
        return legacy
    payload = json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (legacy + "\n" if legacy else "") + _V1 + payload
