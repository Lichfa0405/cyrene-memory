"""Strict host configuration. Parsing never reads credentials or opens a connection."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

ENDPOINT = "https://api.deepseek.com/v1/chat/completions"


class ConfigError(ValueError):
    """Invalid or unauthorized host input."""


def unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ConfigError("duplicate key")
        result[name] = value
    return result


@dataclass(frozen=True, slots=True)
class Profile:
    """Single reviewed provider binding. The secret is never part of this object."""

    enabled: bool
    alias: str
    provider: str
    model: str
    key_env: str
    request_timeout_seconds: int

    def __post_init__(self):
        if (type(self.enabled) is not bool or self.provider != "deepseek"
                or self.model != "deepseek-flash"
                or self.key_env != "CYRENE_MODEL_DEEPSEEK_KEY"
                or not isinstance(self.alias, str)
                or not re.fullmatch("[a-z][a-z0-9_-]{0,39}", self.alias)
                or type(self.request_timeout_seconds) is not int
                or not 1 <= self.request_timeout_seconds <= 120):
            raise ConfigError("invalid model profile")


def load(path: Path) -> Profile:
    """Require an explicit configuration file, with no defaults on parse failure."""
    with path.open("rb") as stream:
        raw = stream.read(8193)
    try:
        if len(raw) <= 8192:
            document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
            if isinstance(document, dict):
                return Profile(**document)
    except (ValueError, TypeError, RecursionError):
        pass
    raise ConfigError("invalid model configuration")
