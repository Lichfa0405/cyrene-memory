"""Run the offline directed-sharing drill from the repository root."""

import json

from .drill import run

if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True))
