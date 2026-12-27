"""Resolve trusted host reflection configuration without granting authority.

This is intentionally a pure function. Only the Memory-owned persisted mode
and epoch authorize a claim. Configuration alone is never a write capability.
"""
from collections.abc import Mapping

REFLECTION_MODES = frozenset(("off", "legacy", "thinker_review"))


def configured_reflection_mode(reflection, *, thinker_enabled=False):
    """Prefer an explicit mode; otherwise interpret old explicit enable flags.

    The empty mode is a schema migration sentinel, not an active mode. It is
    necessary so AstrBot's automatic schema defaults do not mask saved values
    of the old enabled boolean. Unknown/invalid input is fail-closed.
    """
    if not isinstance(reflection, Mapping):
        return "off"
    mode = reflection.get("mode", "")
    if not isinstance(mode, str):
        return "off"
    if mode:
        return mode if mode in REFLECTION_MODES else "off"
    legacy_enabled = reflection.get("enabled", False)
    if type(legacy_enabled) is not bool or type(thinker_enabled) is not bool:
        return "off"
    # Pre-R2.2-02 standalone host disabled thinker reflection when old
    # reflection was enabled. Keep that precedence for existing configs.
    if legacy_enabled:
        return "legacy"
    return "thinker_review" if thinker_enabled else "off"


def old_thinker_reflection_enabled(settings):
    """Only an explicitly enabled, scheduled old #25 path requests review."""
    if not isinstance(settings, Mapping) or settings.get("enabled") is not True:
        return False
    reflection = settings.get("reflection")
    scheduler = settings.get("scheduler")
    return (
        isinstance(reflection, Mapping)
        and reflection.get("enabled") is True
        and isinstance(scheduler, Mapping)
        and scheduler.get("enabled") is True
    )
