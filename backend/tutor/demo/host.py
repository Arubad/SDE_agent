"""`./demo`: run the live demo from the host.

  ./demo up                    start the demo stack, go live on the Funnel, watch it, tear it down at the end
  ./demo down                  the same teardown from any state (idempotent)
  ./demo snapshot [--exclude-url PREFIX ...]
                               export the Kubernetes seed from the owner's stack to ~/RoadmapTutor/demo/seed.jsonl.gz
  ./demo status                is the demo stack up, does the Funnel serve 8100, what was spent this month

Only the demo env file is read (never `backend/.env`): `~/RoadmapTutor/demo/demo.env`, beside the seed and the ledger
and outside the repo, or `$DEMO_ENV_FILE` when that is set. Its absolute path goes to Compose as DEMO_ENV_FILE
(compose.demo.yaml refuses to run without it). Every `demo ...` command runs inside a container through
`docker compose exec -T api`. Everything external (subprocess, clock, sleep, HTTP, signals) is injected into `main`.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

from backend.tutor.demo.ledger import Ledger, month_key
from backend.tutor.demo.worker_client import WorkerClient

ROOT = Path(__file__).resolve().parents[3]
DEMO_DIR = Path.home() / "RoadmapTutor" / "demo"
DEFAULT_ENV_FILE = DEMO_DIR / "demo.env"
ENV_EXAMPLE = "docker/demo.env.example"

PORT = 8100
SEED_SLUG = "kubernetes"
PER_DEMO_USD = 1.00
MONTH_CAP_USD = 10.00
POLL_S = 15
STATUS_FAILURES_MAX = 3  # consecutive unreadable `demo status` calls before the demo ends as an error
FIVE_MINUTES_S = 300
END_GRACE_S = 45  # after a time or budget end, the Funnel stays up this long so the visitor's page gets the 410
TEARDOWN_STATUS_TIMEOUT_S = 15
LOG_TAIL_LINES = 40  # of the demo api's logs, printed when `compose up` fails
STATUS_LINE_S = 60  # the owner's "time left, spent" line, once a minute
COMPOSE_DOWN_RETRY_S = 5
RECORDED_MARKER = "recorded.json"  # a demo whose spend is in the ledger but whose stack may still exist
FINISHED = {"ready", "ready_with_gaps", "failed"}

DEMO_COMPOSE = ["docker", "compose", "-f", "compose.yaml", "-f", "compose.demo.yaml", "-p", "roadmap-tutor-demo"]
OWNER_COMPOSE = ["docker", "compose", "-p", "roadmap-tutor"]
DEMO_CLI = ["python", "-m", "backend.tutor", "demo"]
# exec, ps and down never (re)create containers, but Compose refuses to interpolate compose.yaml without it.
SEARXNG_PLACEHOLDER = "placeholder-exec-and-down-do-not-create-containers"
_SERVES_PORT = re.compile(rf"(?:127\.0\.0\.1|localhost|\[::1\]):{PORT}\b")


def _funnels_port(cfg: dict) -> bool:
    """One Tailscale serve config: is it on the Funnel and does a handler proxy to the local port?"""
    allow = cfg.get("AllowFunnel")
    if not (isinstance(allow, dict) and any(allow.values())):
        return False
    web = cfg.get("Web")
    for site in (web.values() if isinstance(web, dict) else ()):
        handlers = site.get("Handlers") if isinstance(site, dict) else None
        for h in (handlers.values() if isinstance(handlers, dict) else ()):
            if isinstance(h, dict) and _SERVES_PORT.search(str(h.get("Proxy") or "")):
                return True
    return False


class GroupProc:
    """A child started with start_new_session=True, signalled as a whole process group.

    /usr/local/bin/tailscale on macOS is a `#!/bin/sh` wrapper that runs the app binary as a child rather than
    exec'ing it, so terminating only the wrapper leaves `Tailscale funnel 8100` running and the port on the
    Funnel."""

    def __init__(self, proc: subprocess.Popen):
        self._proc = proc
        self.pid = proc.pid

    @property
    def returncode(self):
        return self._proc.returncode

    def poll(self):
        return self._proc.poll()

    def wait(self, timeout=None):
        return self._proc.wait(timeout=timeout)

    def _signal(self, sig: int) -> None:
        try:
            os.killpg(self.pid, sig)
        except ProcessLookupError:
            pass  # the whole group is already gone

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)


def popen_group(argv, **kw) -> GroupProc:
    """The production `popen`: the child leads its own process group so teardown can stop all of it."""
    return GroupProc(subprocess.Popen(argv, **kw))

RED, YELLOW, RESET = "\033[31m", "\033[33m", "\033[0m"


class DemoError(Exception):
    pass


def env_file() -> Path:
    """The demo env file: $DEMO_ENV_FILE when set, else demo.env in DEMO_DIR. Always absolute."""
    override = os.environ.get("DEMO_ENV_FILE", "").strip()
    return Path(override).expanduser().resolve() if override else (DEMO_DIR / "demo.env").resolve()


class _OwnerStop(BaseException):
    """Raised from a SIGINT/SIGTERM/SIGHUP handler; a BaseException so no `except Exception` swallows it."""


def read_env(path: Path) -> dict[str, str]:
    """A small dotenv reader: `KEY=VALUE` lines, `export ` prefix, quoted values, `#` comments."""
    out: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value.count(value[0]) >= 2:
            value = value[1:value.index(value[0], 1)]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        out[key] = value
    return out


class _Session:
    """What one `up` (or `down`) has started, so teardown knows what to stop."""

    def __init__(self, *, worker: WorkerClient, ledger: Ledger, secret: str, budget: float = 0.0):
        self.worker, self.ledger, self.secret, self.budget = worker, ledger, secret, budget
        self.proc = None               # the `tailscale funnel 8100` child
        self.funnel_check = False      # confirm the Funnel is off even without a child of ours
        self.stack_started = False
        self.demo_started = False
        self.spent: float | None = None
        self.post_offline = True
        self.record = True
        self.tearing_down = False
        self.ended_reason: str | None = None  # set once `demo status` says the demo is over
        self.demo_id: str | None = None  # the demo's signin_deadline: names it in the record marker


class Host:
    def __init__(self, *, run, popen, clock, sleep, http, signals):
        self.run, self.popen, self.clock, self.sleep = run, popen, clock, sleep
        self._http, self._own_http = http, None
        self.signals = signals
        self._previous: dict = {}

    # --- output -------------------------------------------------------------------------------------------------
    # Output never raises: after SIGHUP the tty is gone and writes fail (EIO), and teardown must still run.
    @staticmethod
    def emit(msg: str, stream=None) -> None:
        try:
            print(msg, file=stream if stream is not None else sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    def log(self, msg: str) -> None:
        self.emit(msg)

    def red(self, msg: str) -> None:
        self.emit(f"{RED}{msg}{RESET}")

    def warn(self, msg: str) -> None:
        self.emit(f"{YELLOW}{msg}{RESET}")

    # --- externals ----------------------------------------------------------------------------------------------
    def http(self) -> httpx.Client:
        if self._http is None:
            self._own_http = self._http = httpx.Client(timeout=10)
        return self._http

    def close(self) -> None:
        if self._own_http is not None:
            self._own_http.close()

    @staticmethod
    def _env(secret: str) -> dict:
        return {**os.environ, "SEARXNG_SECRET": secret}

    @staticmethod
    def _demo_compose_env(secret: str) -> dict:
        """The demo project's Compose environment: the env file's absolute path (os.devnull when it is missing, so
        `ps` and `down` still work; `up` checks for it first) and a whisper-enabled image build."""
        path = env_file()
        return {**os.environ, "SEARXNG_SECRET": secret, "INSTALL_WHISPER": "true",
                "DEMO_ENV_FILE": str(path) if path.is_file() else os.devnull}

    def compose(self, args: list[str], *, secret: str, **kw):
        return self.run(DEMO_COMPOSE + args, cwd=str(ROOT), env=self._demo_compose_env(secret), **kw)

    def demo_cli(self, args: list[str], *, secret: str, **kw):
        return self.compose(["exec", "-T", "api", *DEMO_CLI, *args], secret=secret, capture_output=True, text=True,
                            **kw)

    def stack_up(self, secret: str, *, stopped_too: bool = False) -> bool | None:
        """Is there a demo api container (running, or any with `stopped_too`)? None when Compose cannot say."""
        args = ["ps", "-a", "-q", "api"] if stopped_too else ["ps", "-q", "api"]
        try:
            r = self.compose(args, secret=secret, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        return bool(r.stdout.strip()) if r.returncode == 0 else None

    def funnel_serving(self) -> bool | None:
        """Does a Funnel serve port 8100? None when Tailscale cannot say.

        Reads the JSON status: on Tailscale 1.106 a foreground `tailscale funnel 8100` (how `up` starts it) shows
        only there, under "Foreground", and the text status says "No serve config" while it is live."""
        try:
            r = self.run(["tailscale", "funnel", "status", "--json"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        try:
            data = json.loads(r.stdout or "")
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        foreground = data.get("Foreground")
        configs = [data, *(foreground.values() if isinstance(foreground, dict) else ())]
        return any(_funnels_port(c) for c in configs if isinstance(c, dict))

    def read_status(self, secret: str, *, timeout: float = 120) -> dict | None:
        try:
            r = self.demo_cli(["status"], secret=secret, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        try:
            data = json.loads(r.stdout)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def tailnet_name(self) -> str | None:
        try:
            r = self.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=30)
            name = json.loads(r.stdout)["Self"]["DNSName"] if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return None
        return name.rstrip(".") or None

    # --- signals ------------------------------------------------------------------------------------------------
    def install_signals(self, s: _Session) -> None:
        def handler(signum, _frame):
            if s.tearing_down:
                self.warn("Teardown in progress; it finishes on its own.")
                return
            raise _OwnerStop(signum)

        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self._previous[signum] = self.signals(signum, handler)

    def restore_signals(self) -> None:
        for signum, prev in self._previous.items():
            self.signals(signum, prev if prev is not None else signal.SIG_DFL)
        self._previous.clear()

    # --- up -----------------------------------------------------------------------------------------------------
    def up(self) -> int:
        ledger = Ledger(DEMO_DIR / "ledger.jsonl")
        try:
            total = ledger.month_total(month_key(self.clock()))
        except (ValueError, OSError) as e:
            self.red(f"Cannot read the ledger: {e}")
            return 2
        if total >= MONTH_CAP_USD:
            self.red(f"This month's demo spend is ${total:.2f}, the cap is ${MONTH_CAP_USD:.2f}. Not starting.")
            return 2
        budget = floor_cents(min(PER_DEMO_USD, MONTH_CAP_USD - total))
        if budget <= 0:
            self.red("Less than a cent of this month's demo budget is left. Not starting.")
            return 2

        env = self._demo_env()
        if env is None:
            return 2
        public = env.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if not public:
            name = self.tailnet_name()
            if not name:
                self.red(f"PUBLIC_BASE_URL is empty in {env_file()} and `tailscale status --json` gave no name.")
                return 2
            self.red(f"PUBLIC_BASE_URL is empty in {env_file()}. Add this line, then run ./demo up again:")
            print(f"PUBLIC_BASE_URL=https://{name}", flush=True)
            return 2
        seed = DEMO_DIR / "seed.jsonl.gz"
        if not seed.is_file():
            self.red(f"No seed at {seed}: run `./demo snapshot` first.")
            return 2

        worker = self._worker(env)
        s = _Session(worker=worker, ledger=ledger, secret=os.environ.get("SEARXNG_SECRET") or secrets.token_hex(32),
                     budget=budget)
        if self.stack_up(s.secret, stopped_too=True) is True or self.funnel_serving() is True:
            self.red(f"A demo container exists or port {PORT} is on the Funnel: run ./demo down first.")
            return 2
        (DEMO_DIR / RECORDED_MARKER).unlink(missing_ok=True)  # nothing of an earlier demo is left to record

        reason, code = "error", 0
        self.install_signals(s)
        try:
            reason = self._run(s, public, seed)
        except (_OwnerStop, KeyboardInterrupt):
            reason = s.ended_reason or "owner"  # a stop during the end-of-demo grace keeps the real reason
            self.log("Stopping (owner).")
        except Exception as e:  # noqa: BLE001 - every failure ends the demo through teardown
            reason = "error"
            self.red(f"The demo failed: {e}")
        finally:
            s.tearing_down = True
            if reason == "error":
                code = 1
            code = max(code, self.teardown(s, reason))
            self.restore_signals()
        return code

    def _run(self, s: _Session, public: str, seed: Path) -> str:
        s.stack_started = True
        self.log("Starting the demo stack (this builds the image the first time)...")
        if self.compose(["up", "-d", "--build", "--wait"], secret=s.secret).returncode != 0:
            self._print_api_logs(s.secret)
            raise DemoError("compose up failed (the api's last log lines are above)")

        self.log("Importing the seed...")
        with seed.open("rb") as fh:
            r = self.demo_cli(["import-seed"], secret=s.secret, stdin=fh)
        if r.returncode != 0:
            raise DemoError(f"import-seed failed: {_tail(r.stderr)}")

        r = self.demo_cli(["start", "--budget", f"{s.budget:.2f}", "--seed-slug", SEED_SLUG], secret=s.secret)
        if r.returncode != 0:
            raise DemoError(f"demo start failed: {_tail(r.stderr)}")
        s.demo_started = True
        try:
            started = json.loads(r.stdout)
            ticket, deadline = started["ticket"], started["signin_deadline"]
        except (ValueError, KeyError, TypeError) as e:
            raise DemoError("demo start printed no ticket") from e
        s.demo_id = deadline

        self.log(f"Opening the Funnel on port {PORT}...")
        s.funnel_check = True  # a signal between Popen returning and the assignment still turns the Funnel off
        s.proc = self.popen(["tailscale", "funnel", str(PORT)], stdin=subprocess.DEVNULL, start_new_session=True)
        self._wait_for_funnel(s)

        url = f"{public}/#demo={ticket}"
        if s.worker.enabled:
            if not s.worker.live(url=url, signin_deadline=deadline, budget_usd=s.budget):
                raise DemoError("the Worker did not accept /live, so no visitor can get the link")
            self.log("Live. The waiting page has the visitor link.")
        else:
            self.log("No Worker configured (DEMO_WORKER_URL / DEMO_SHARED_SECRET). The visitor link:")
            self.emit(url, sys.stdout)
        self.log(f"Sign-in window closes at {deadline}. Budget ${s.budget:.2f}. Ctrl-C ends the demo.")
        return self._watch(s)

    def _print_api_logs(self, secret: str) -> None:
        try:
            r = self.compose(["logs", "--no-color", "--tail", str(LOG_TAIL_LINES), "api"], secret=secret,
                             capture_output=True, text=True, timeout=60)
            text = ((r.stdout or "") + (r.stderr or "")).rstrip()
        except (OSError, subprocess.SubprocessError) as e:
            text = f"(could not read the logs: {e})"
        self.warn(f"Last {LOG_TAIL_LINES} lines of the demo api's logs:")
        self.emit(text or "(no log output)")

    def _wait_for_funnel(self, s: _Session) -> None:
        for _ in range(10):
            if s.proc.poll() is not None:
                raise DemoError(f"tailscale funnel exited with code {s.proc.returncode}")
            if self.funnel_serving():
                return
            self.sleep(1)
        raise DemoError(f"the Funnel does not serve port {PORT}")

    def _watch(self, s: _Session) -> str:
        done: set[str] = set()
        failures = 0
        last_line: float | None = None
        while True:
            st = self.read_status(s.secret)
            if st is None:
                failures += 1
                if failures >= STATUS_FAILURES_MAX:
                    raise DemoError(f"demo status failed {failures} times in a row")
                self.warn("demo status failed; retrying")
            else:
                failures = 0
                s.spent = float(st.get("spent_usd") or 0.0)
                self._milestones(s, st, done)
                now = self.clock()
                if last_line is None or now - last_line >= STATUS_LINE_S:
                    last_line = now
                    self.log(status_line(st, now))
                reason = end_reason(st)
                if reason:
                    self.log(f"The demo ended ({reason}).")
                    s.ended_reason = reason
                    if reason in ("time", "budget"):
                        self._grace(s)
                    return reason
            if s.proc is not None and s.proc.poll() is not None:
                raise DemoError("the Funnel process exited")
            self.sleep(POLL_S)

    def _grace(self, s: _Session) -> None:
        """Keep the Funnel and the stack up for END_GRACE_S so the visitor's next request gets "This demo has
        ended." instead of a dead page, then read the spend again (jobs may have finished meanwhile)."""
        self.log(f"Keeping the demo reachable for {END_GRACE_S} s so the visitor sees that it ended...")
        self.sleep(END_GRACE_S)
        st = self.read_status(s.secret, timeout=TEARDOWN_STATUS_TIMEOUT_S)
        if st is not None and st.get("spent_usd") is not None:
            s.spent = float(st["spent_usd"])

    def _milestones(self, s: _Session, st: dict, done: set[str]) -> None:
        lines: list[tuple[str, str]] = []
        if st.get("redeemed_at"):
            lines.append(("signin", "visitor signed in"))
        roadmaps = st.get("roadmaps") or []
        if roadmaps:
            rm = roadmaps[0]  # a demo can add one roadmap
            title = " ".join(str(rm.get("title") or rm.get("slug") or "").split())
            lines.append(("added", f'added roadmap "{title}", ingesting'))
            if rm.get("status") == "failed":
                lines.append(("ingested", "ingestion failed"))
            elif rm.get("status") in FINISHED:
                lines.append(("ingested", f"ingestion finished: {rm.get('resources', 0)} resources, "
                                          f"{rm.get('chunks', 0)} chunks"))
        budget, spent = st.get("budget_usd"), st.get("spent_usd") or 0.0
        if budget and spent >= 0.8 * budget:
            lines.append(("80", "80% of the budget used"))
        if st.get("ends_at") and not st.get("ended"):
            left = datetime.fromisoformat(st["ends_at"]).timestamp() - self.clock()
            if 0 < left <= FIVE_MINUTES_S:
                lines.append(("5min", "5 minutes left"))
        for key, line in lines:
            if key in done:
                continue
            done.add(key)
            self.log(f"progress: {line}")
            s.worker.progress(line)

    # --- teardown -----------------------------------------------------------------------------------------------
    def teardown(self, s: _Session, reason: str) -> int:
        """Offline, Funnel off, Compose down, ledger: each step attempted; a failed one is red and makes it 1."""
        s.tearing_down = True
        failed = False
        try:
            spent = self._final_spent(s, reason)
        except Exception:  # noqa: BLE001 - never skip the steps below
            spent = s.spent if s.spent is not None else (s.budget if s.demo_started else 0.0)
        try:
            month = s.ledger.month_total(month_key(self.clock())) + spent
        except (ValueError, OSError):
            month = spent

        if s.post_offline:
            try:
                ok = s.worker.offline(reason, spent, month)
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                self.red("teardown 1/4: the Worker did not accept /offline")
                failed = True

        try:
            self._stop_funnel(s)
        except Exception as e:  # noqa: BLE001
            self.red(f"teardown 2/4: {e}")
            failed = True

        stack_down = False
        for attempt in (1, 2):  # retried once
            try:
                r = self.compose(["down", "-v", "--remove-orphans"], secret=s.secret)
                if r.returncode != 0:
                    raise DemoError(f"compose down exited with {r.returncode}")
                stack_down = True
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 1:
                    self.warn(f"teardown 3/4: {e}; retrying once")
                    self.sleep(COMPOSE_DOWN_RETRY_S)
                else:
                    self.red(f"teardown 3/4: {e}")
                    failed = True

        marker = DEMO_DIR / RECORDED_MARKER
        if s.record:
            try:
                s.ledger.append(spent, reason, self.clock())
                self.log(f"Recorded ${spent:.2f} ({reason}). This month: ${month:.2f} of ${MONTH_CAP_USD:.2f}.")
                if not stack_down:  # a later `./demo down` must not record this demo again
                    marker.write_text(json.dumps({"demo": s.demo_id, "spent_usd": spent, "reason": reason}))
            except Exception as e:  # noqa: BLE001
                self.red(f"teardown 4/4: could not write the ledger: {e}")
                failed = True
        if stack_down:
            marker.unlink(missing_ok=True)
        return 1 if failed else 0

    def _final_spent(self, s: _Session, reason: str) -> float:
        """A fresh read after a signal or an error; else the loop's last read. When a started demo's spend cannot be
        read at all, the whole budget is recorded, never less."""
        if s.stack_started and reason in ("owner", "error"):
            st = self.read_status(s.secret, timeout=TEARDOWN_STATUS_TIMEOUT_S)
            if st is not None and st.get("spent_usd") is not None:
                return float(st["spent_usd"])
        if s.spent is not None:
            return s.spent
        return s.budget if s.demo_started else 0.0

    def _stop_funnel(self, s: _Session) -> None:
        if s.proc is None and not s.funnel_check:
            return  # never started
        attempts = 1
        if s.proc is not None:
            attempts = 3
            if s.proc.poll() is None:
                s.proc.terminate()
                try:
                    s.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    s.proc.kill()
                    try:
                        s.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass  # confirm with `funnel status --json` and fall back to `off` below
        serving = None
        for i in range(attempts):
            serving = self.funnel_serving()
            if serving is False:
                return
            if i < attempts - 1:
                self.sleep(1)
        try:
            self.run(["tailscale", "funnel", str(PORT), "off"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        if self.funnel_serving() is False:
            return
        raise DemoError(f"port {PORT} may still be on the Funnel: check `tailscale funnel status --json`")

    # --- down / snapshot / status -------------------------------------------------------------------------------
    def down(self) -> int:
        path = env_file()
        env = read_env(path) if path.is_file() else {}
        secret = os.environ.get("SEARXNG_SECRET") or SEARXNG_PLACEHOLDER
        s = _Session(worker=self._worker(env), ledger=Ledger(DEMO_DIR / "ledger.jsonl"), secret=secret)
        s.tearing_down = True
        self.install_signals(s)
        try:
            stack = self.stack_up(secret, stopped_too=True) is True  # a stopped container may hold a spend
            funnel = self.funnel_serving() is True
            s.funnel_check = funnel
            s.post_offline = s.record = stack or funnel
            st = None
            if stack:  # read before `compose down -v` deletes the volume
                st = self.read_status(secret, timeout=TEARDOWN_STATUS_TIMEOUT_S)
                if st is None:
                    s.spent = PER_DEMO_USD  # unreadable: record the whole per-demo budget, never less
                else:
                    s.spent = float(st.get("spent_usd") or 0.0)
                    s.demo_id = st.get("signin_deadline")
            if s.record and self._already_recorded(st):
                s.record = False
                self.log("This demo's spend is already in the ledger (an earlier teardown); not recording it again.")
            if not (stack or funnel):
                self.log("Nothing of the demo is running.")
            return self.teardown(s, "owner")
        finally:
            self.restore_signals()

    def snapshot(self, exclude: list[str]) -> int:
        DEMO_DIR.mkdir(parents=True, exist_ok=True)
        target, tmp = DEMO_DIR / "seed.jsonl.gz", DEMO_DIR / ".seed.jsonl.gz.partial"
        argv = OWNER_COMPOSE + ["exec", "-T", "api", *DEMO_CLI, "export-seed", "--slug", SEED_SLUG]
        for prefix in exclude:
            argv += ["--exclude-url", prefix]
        secret = os.environ.get("SEARXNG_SECRET") or SEARXNG_PLACEHOLDER
        try:
            with tmp.open("wb") as fh:
                r = self.run(argv, cwd=str(ROOT), env=self._env(secret), stdout=fh)
            if r.returncode != 0:
                self.red(f"export-seed failed (exit {r.returncode}); the old seed is kept.")
                return 1
            with tmp.open("rb") as fh:
                if fh.read(2) != b"\x1f\x8b":
                    self.red("export-seed wrote no gzip stream; the old seed is kept.")
                    return 1
            os.replace(tmp, target)
        except (OSError, subprocess.SubprocessError) as e:
            self.red(f"snapshot failed: {e}")
            return 1
        finally:
            tmp.unlink(missing_ok=True)
        self.log(f"Wrote {target} ({target.stat().st_size} bytes).")
        return 0

    def status(self) -> int:
        secret = os.environ.get("SEARXNG_SECRET") or SEARXNG_PLACEHOLDER
        stack = {True: "up", False: "down", None: "unknown"}[self.stack_up(secret)]
        funnel = {True: "on", False: "off", None: "unknown"}[self.funnel_serving()]
        print(f"demo stack: {stack}")
        print(f"funnel {PORT}: {funnel}")
        try:
            total = Ledger(DEMO_DIR / "ledger.jsonl").month_total(month_key(self.clock()))
        except (ValueError, OSError) as e:
            self.red(f"Cannot read the ledger: {e}")
            return 1
        print(f"this month: ${total:.2f} of ${MONTH_CAP_USD:.2f}")
        return 0

    # --- helpers ------------------------------------------------------------------------------------------------
    @staticmethod
    def _already_recorded(st: dict | None) -> bool:
        """An earlier teardown recorded a demo but could not remove its stack. It is this one unless the status
        names a different demo (when the status is unreadable, assume it is: never count a demo twice)."""
        try:
            marked = json.loads((DEMO_DIR / RECORDED_MARKER).read_text())
        except (OSError, ValueError):
            return False
        if not isinstance(marked, dict):
            return False
        return st is None or marked.get("demo") is None or marked.get("demo") == st.get("signin_deadline")

    def _demo_env(self) -> dict | None:
        path = env_file()
        if not path.is_file():
            self.red(f"{path} is missing: copy {ENV_EXAMPLE} there and fill it in.")
            return None
        return read_env(path)

    def _worker(self, env: dict) -> WorkerClient:
        url, secret = env.get("DEMO_WORKER_URL") or None, env.get("DEMO_SHARED_SECRET") or None
        return WorkerClient(url, secret, self.http() if url and secret else None, clock=self.clock, sleep=self.sleep)


def end_reason(st: dict) -> str | None:
    """Why the demo is over, from a `demo status` payload, or None while it runs."""
    if st.get("signin_deadline") is None:
        return "error"  # no demo row: nothing to watch
    left = st.get("budget_left_usd")
    if left is not None and left <= 0:
        return "budget"
    if st.get("ended"):
        return "time" if st.get("redeemed_at") else "no_signin"
    return None


def status_line(st: dict, now: float) -> str:
    """The owner's once-a-minute line: time left (or the sign-in window), and the spend."""
    spent, budget = float(st.get("spent_usd") or 0.0), float(st.get("budget_usd") or 0.0)
    money = f"${spent:.2f} of ${budget:.2f} spent"
    if st.get("ends_at"):
        return f"demo: {_mmss(datetime.fromisoformat(st['ends_at']).timestamp() - now)} left · {money}"
    if st.get("signin_deadline"):
        left = datetime.fromisoformat(st["signin_deadline"]).timestamp() - now
        return f"demo: sign-in window closes in {_mmss(left)} · {money}"
    return f"demo: {money}"


def _mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60}:{total % 60:02d}"


def floor_cents(usd: float) -> float:
    """Round down to whole cents (a budget never exceeds what is left). The inner round() absorbs float noise:
    10 - 9.40 is 0.5999999999999996, which is 60 cents."""
    return math.floor(round(usd * 100, 6)) / 100


def _tail(text: str | None, n: int = 400) -> str:
    return (text or "").strip()[-n:]


def main(argv: list[str] | None = None, *, run=subprocess.run, popen=popen_group, clock=time.time,
         sleep=time.sleep, http: httpx.Client | None = None, signals=signal.signal) -> int:
    parser = argparse.ArgumentParser(prog="./demo", description="Run the live demo from this machine.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("up", help="start the demo, go live, watch it and tear it down at the end")
    sub.add_parser("down", help="tear the demo down from any state (safe to repeat)")
    snap = sub.add_parser("snapshot", help="export the Kubernetes seed from the owner's stack")
    snap.add_argument("--exclude-url", action="append", default=[], metavar="PREFIX",
                      help="leave out documents whose URL starts with PREFIX (repeatable)")
    sub.add_parser("status", help="show the demo stack, the Funnel and this month's spend")
    args = parser.parse_args(argv)

    h = Host(run=run, popen=popen, clock=clock, sleep=sleep, http=http, signals=signals)
    try:
        if args.command == "up":
            return h.up()
        if args.command == "down":
            return h.down()
        if args.command == "snapshot":
            return h.snapshot(args.exclude_url)
        return h.status()
    finally:
        h.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
