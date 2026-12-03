"""The demo spend ledger on the host: one JSON line per finished demo, used for the $10.00-a-month cap.

Months are calendar months in local time (`YYYY-MM`)."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

DEFAULT_PATH = Path.home() / "RoadmapTutor" / "demo" / "ledger.jsonl"


def month_key(ts: float) -> str:
    """The local calendar month of a unix time, as `YYYY-MM`."""
    return time.strftime("%Y-%m", time.localtime(ts))


class Ledger:
    def __init__(self, path: Path = DEFAULT_PATH):
        self.path = Path(path)

    def month_total(self, month: str) -> float:
        """The spend recorded for `month` (`YYYY-MM`). A malformed line raises ValueError: the cap is never guessed."""
        if not self.path.exists():
            return 0.0
        total = 0.0
        for n, raw in enumerate(self.path.read_text().splitlines(), 1):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
                if entry["month"] == month:
                    total += float(entry["spent_usd"])
            except (ValueError, KeyError, TypeError) as e:
                raise ValueError(f"{self.path}: line {n} is not a ledger entry") from e
        return total

    def append(self, spent_usd: float, reason: str, ended_at: float) -> None:
        """Write one line for a finished demo. `ended_at` is a unix time."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ended_at": datetime.fromtimestamp(ended_at).astimezone().isoformat(timespec="seconds"),
            "month": month_key(ended_at),
            "spent_usd": round(float(spent_usd), 6),
            "reason": reason,
        }
        with self.path.open("a") as fh:
            fh.write(json.dumps(entry) + "\n")
