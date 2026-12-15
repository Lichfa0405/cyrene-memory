"""Run the synthetic wiring review; never start an AstrBot process."""
import json
from .drill import run
from .preflight import IsolationError

if __name__ == "__main__":
    try:
        print(json.dumps(run(), ensure_ascii=False, sort_keys=True))
    except IsolationError as exc:
        raise SystemExit(f"wiring preflight denied: {exc}") from None
