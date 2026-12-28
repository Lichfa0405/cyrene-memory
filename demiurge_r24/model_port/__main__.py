"""Only validate syntax. There is deliberately no live probe command."""
import argparse
import json
from pathlib import Path

from .config import ConfigError, load


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    try:
        profile = load(args.profile)
    except (ConfigError, OSError):
        parser.error("profile unavailable or invalid")
    print(json.dumps({"valid": True, "alias": profile.alias, "enabled": profile.enabled,
                      "provider": profile.provider, "model": profile.model, "network_calls": 0}))


if __name__ == "__main__":
    main()
