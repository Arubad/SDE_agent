"""The host side of the waiting-page Worker contract (plan 3 implements the Worker).

Every call is a signed `POST` with a JSON body:
  X-Demo-Timestamp: unix seconds
  X-Demo-Signature: hex(HMAC-SHA256(secret, f"{timestamp}\\n{method}\\n{path}\\n{sha256_hex(body)}"))
`path` is the request's URL path. A failed call is retried 3 times (1 s, 2 s, 4 s), then logged loudly.
With no base URL or no secret, every call is skipped (and counts as accepted)."""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from urllib.parse import urlsplit

import httpx

RETRY_DELAYS = (1, 2, 4)
MAX_LINE = 200
RED, RESET = "\033[31m", "\033[0m"


def sign(secret: str, ts: int, method: str, path: str, body: bytes) -> str:
    message = f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class WorkerClient:
    def __init__(self, base_url: str | None, secret: str | None, http: httpx.Client | None, *,
                 clock=time.time, sleep=time.sleep):
        self.base_url = (base_url or "").rstrip("/")
        self._secret = secret or ""
        self.http = http
        self.clock, self.sleep = clock, sleep

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self._secret and self.http is not None)

    def live(self, *, url: str, signin_deadline: str, budget_usd: float) -> bool:
        return self._post("/live", {"url": url, "signin_deadline": signin_deadline, "budget_usd": float(budget_usd)})

    def progress(self, line: str) -> bool:
        return self._post("/progress", {"line": line[:MAX_LINE]})

    def offline(self, reason: str, spent_usd: float, month_usd: float) -> bool:
        return self._post("/offline", {"reason": reason, "spent_usd": round(float(spent_usd), 6),
                                       "month_usd": round(float(month_usd), 6)})

    def _post(self, path: str, payload: dict) -> bool:
        """True when the Worker accepted (2xx) or no Worker is configured. Never raises."""
        if not self.enabled:
            return True
        url = self.base_url + path
        problem = ""
        for attempt in range(len(RETRY_DELAYS) + 1):
            if attempt:
                self.sleep(RETRY_DELAYS[attempt - 1])
            try:
                signed_path = urlsplit(url).path
                body = json.dumps(payload, separators=(",", ":")).encode()
                ts = int(self.clock())
                headers = {"Content-Type": "application/json", "X-Demo-Timestamp": str(ts),
                           "X-Demo-Signature": sign(self._secret, ts, "POST", signed_path, body)}
                resp = self.http.post(url, content=body, headers=headers)
            except Exception as e:  # noqa: BLE001 - httpx.InvalidURL, ValueError, transport errors: never raise
                problem = type(e).__name__
                continue
            if 200 <= resp.status_code < 300:
                return True
            problem = f"HTTP {resp.status_code}"
        # Only the path and an error type: never the body (/live carries the visitor's ticket) nor the secret.
        try:
            print(f"{RED}Worker {path} failed after {len(RETRY_DELAYS) + 1} attempts ({problem}){RESET}",
                  file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return False
