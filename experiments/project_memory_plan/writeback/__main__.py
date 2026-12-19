"""Run both offline writeback drills from the repository root."""

import json
import sys

from .drill import run

if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("ticket-03 accepts no arguments")
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True))
