"""The host script `./demo` (backend.tutor.demo.host) and the signed Worker contract.

Nothing here runs docker, tailscale or a real HTTP call: `run`, `popen`, `clock`, `sleep`, the signal registration
and the HTTP client are all fakes."""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import signal
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from backend.tutor.demo import host, ledger, worker_client

T0 = 1_800_000_000.0  # a fixed "now" for the fake clock
PUBLIC = "https://box.tail1234.ts.net"
WORKER = "https://worker.test"
SECRET = "s3cret-shared"
TICKET = "TICKET-abc123"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def st(*, redeemed=False, ends_at=None, spent=0.0, budget=1.0, ended=False, roadmaps=()):
    """A `demo status` payload (state.status plus `roadmaps`)."""
    return {
        "active": not ended, "redeemed_at": iso(T0 + 30) if redeemed else None,
        "ends_at": iso(ends_at) if ends_at is not None else None, "signin_deadline": iso(T0 + 600),
        "budget_usd": budget, "spent_usd": spent, "ended": ended, "budget_left_usd": max(budget - spent, 0.0),
        "roadmaps": list(roadmaps),
    }


class FakeProc:
    def __init__(self, world):
        self.world, self.returncode = world, None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.world.events.append("funnel terminate")
        self.world.funnel_on = False
        self.returncode = -15

    def kill(self):
        self.world.events.append("funnel kill")
        self.world.funnel_on = False
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def funnel_json(*, foreground: bool, port: int = 8100, allow: bool = True) -> dict:
    """`tailscale funnel status --json` as Tailscale 1.106 prints it. A foreground session (`tailscale funnel 8100`
    without --bg) appears only here, under "Foreground", and not in the plain-text status."""
    host_port = "box.tail1234.ts.net:443"
    cfg = {"TCP": {"443": {"HTTPS": True}},
           "Web": {host_port: {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}}}}
    if allow:
        cfg["AllowFunnel"] = {host_port: True}
    return {"Foreground": {"18577996cdfe6e12": cfg}} if foreground else cfg


def kind(argv) -> str:
    a = list(argv)
    if a[:2] == ["tailscale", "status"]:
        return "tailscale status"
    if a[:3] == ["tailscale", "funnel", "status"]:
        return "funnel status"
    if a[:2] == ["tailscale", "funnel"] and a[-1] == "off":
        return "funnel off"
    if a[:2] == ["tailscale", "funnel"]:
        return "funnel start"
    if a[:2] == ["docker", "compose"]:
        if "exec" in a:
            return a[a.index("demo") + 1]  # import-seed / start / status / export-seed
        for verb in ("up", "down", "ps", "logs"):
            if verb in a:
                return f"compose {verb}"
    return " ".join(a)


class World:
    """The host machine as the script sees it: Compose, the Funnel, the clock and the Worker."""

    def __init__(self, statuses=(), *, stack_up=False, stack_stopped=False, funnel_on=False, worker_status=None):
        self.events: list[str] = []
        self.argv: list[list[str]] = []
        self.envs: list[dict | None] = []
        self.kws: list[tuple[str, dict]] = []  # (kind, kwargs) of every `run` call
        self.stack_stopped = stack_stopped  # a demo api container that exists but is not running
        self.statuses = list(statuses)
        self.stack_up, self.funnel_on = stack_up, funnel_on
        self.now = T0
        self.sleeps: list[float] = []
        self.on_sleep = None
        self.handlers: dict = {}
        self.registrations: list = []
        self.http: list[httpx.Request] = []
        self.worker_status = worker_status or {}
        self.fail: dict[str, int] = {}  # command kind -> return code
        self.proc = None

    # injected externals
    def run(self, argv, **kw):
        k = kind(argv)
        self.events.append(k)
        self.argv.append(list(argv))
        self.envs.append(kw.get("env"))
        self.kws.append((k, kw))
        rc = self.fail.get(k, 0)
        out = ""
        if k == "compose up" and rc == 0:
            self.stack_up = True
        elif k == "compose down" and rc == 0:
            self.stack_up = self.stack_stopped = False
        elif k == "compose ps":
            out = "c0ffee\n" if self.stack_up or ("-a" in argv and self.stack_stopped) else ""
        elif k == "funnel status":
            out = json.dumps(funnel_json(foreground=True)) if self.funnel_on else "{}"
        elif k == "funnel off":
            self.funnel_on = False
        elif k == "tailscale status":
            out = json.dumps({"Self": {"DNSName": "box.tail1234.ts.net."}})
        elif k == "import-seed":
            self.seed_in = kw["stdin"].read()
        elif k == "start":
            out = json.dumps({"ticket": TICKET, "signin_deadline": iso(T0 + 600)})
        elif k == "status":
            if not self.stack_up:
                rc = 1
            elif self.statuses:
                out = json.dumps(self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0])
        elif k == "export-seed" and rc == 0:
            kw["stdout"].write(gzip.compress(b'{"kind":"meta"}\n'))
        elif k == "compose logs":
            out = "".join(f"api-1  | log line {i}\n" for i in range(40))
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    def popen(self, argv, **kw):
        self.events.append(kind(argv))
        self.argv.append(list(argv))
        self.funnel_on = True
        self.proc = FakeProc(self)
        return self.proc

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s
        if self.on_sleep:
            self.on_sleep(s)

    def signal(self, signum, handler):
        self.registrations.append((signum, handler))
        prev = self.handlers.get(signum, signal.SIG_DFL)
        self.handlers[signum] = handler
        return prev

    def handler(self, request: httpx.Request):
        self.http.append(request)
        self.events.append("POST " + request.url.path)
        code = self.worker_status.get(request.url.path, 200)
        return httpx.Response(code, json={"ok": code < 300})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def bodies(self, path):
        return [json.loads(r.content) for r in self.http if r.url.path == path]


@pytest.fixture
def demo_env(tmp_path, monkeypatch):
    """A temp demo dir with a seed and demo.env beside it; no SEARXNG_SECRET or DEMO_ENV_FILE in the environment."""
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()
    (demo_dir / "seed.jsonl.gz").write_bytes(b"SEED-BYTES")
    env_file = demo_dir / "demo.env"
    monkeypatch.setattr(host, "DEMO_DIR", demo_dir)
    monkeypatch.delenv("SEARXNG_SECRET", raising=False)
    monkeypatch.delenv("DEMO_ENV_FILE", raising=False)

    def write(public=PUBLIC, worker=WORKER, secret=SECRET):
        env_file.write_text(
            "# demo settings\n"
            f"PUBLIC_BASE_URL={public}\n"
            f"DEMO_WORKER_URL={worker}\n"
            f'DEMO_SHARED_SECRET="{secret}"\n'
            "YOUTUBE_API_KEY=yt-key # trailing comment\n"
        )

    write()
    return type("Env", (), {"dir": demo_dir, "file": env_file, "write": staticmethod(write),
                            "ledger": demo_dir / "ledger.jsonl"})


def call(world: World, argv):
    return host.main(argv, run=world.run, popen=world.popen, clock=world.clock, sleep=world.sleep,
                     http=world.client(), signals=world.signal)


def ledger_lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def progress(world):
    return [b["line"] for b in world.bodies("/progress")]


# --- the signing contract ---------------------------------------------------------------------------------------

def test_sign_matches_known_vector():
    assert worker_client.sign("test-secret", 1700000000, "POST", "/live", b'{"a":1}') == \
        "fb1d9d3fe809cff31559db56348e6b9b9c28e18b88e7fb26753dfc24308d4757"


def test_requests_are_signed_over_the_exact_body():
    world = World()
    client = worker_client.WorkerClient(WORKER, SECRET, world.client(), clock=lambda: 1700000123.9,
                                        sleep=world.sleep)
    assert client.progress("visitor signed in") is True
    (req,) = world.http
    assert req.method == "POST" and req.url.path == "/progress"
    assert req.headers["x-demo-timestamp"] == "1700000123"
    body_hash = hashlib.sha256(req.content).hexdigest()
    expected = hmac.new(SECRET.encode(), f"1700000123\nPOST\n/progress\n{body_hash}".encode(),
                        hashlib.sha256).hexdigest()
    assert req.headers["x-demo-signature"] == expected
    assert req.headers["content-type"] == "application/json"
    assert json.loads(req.content) == {"line": "visitor signed in"}


def test_progress_line_is_capped_at_200_chars():
    world = World()
    client = worker_client.WorkerClient(WORKER, SECRET, world.client(), clock=world.clock, sleep=world.sleep)
    client.progress("x" * 500)
    assert len(world.bodies("/progress")[0]["line"]) == 200


def test_worker_retries_three_times_with_backoff(capsys):
    world = World(worker_status={"/offline": 503})
    client = worker_client.WorkerClient(WORKER, SECRET, world.client(), clock=world.clock, sleep=world.sleep)
    assert client.offline("owner", 0.25, 3.5) is False
    assert len(world.bodies("/offline")) == 4
    assert world.sleeps == [1, 2, 4]
    err = capsys.readouterr().err
    assert "/offline" in err and SECRET not in err


def test_post_never_raises(capsys):
    world = World()
    bad_url = worker_client.WorkerClient("https://[::1", SECRET, world.client(), clock=world.clock, sleep=world.sleep)
    assert bad_url.offline("owner", 0.1, 0.2) is False  # the URL cannot even be split: ValueError

    for exc in (httpx.InvalidURL("bad url"), RuntimeError("transport bug")):  # neither is an httpx.HTTPError
        def explode(_request, exc=exc):
            raise exc

        broken = worker_client.WorkerClient(WORKER, SECRET, httpx.Client(transport=httpx.MockTransport(explode)),
                                            clock=world.clock, sleep=world.sleep)
        assert broken.live(url=f"{PUBLIC}/#demo={TICKET}", signin_deadline="d", budget_usd=1.0) is False
    err = capsys.readouterr().err
    assert "ValueError" in err and "InvalidURL" in err and "RuntimeError" in err
    assert SECRET not in err and TICKET not in err


def test_worker_disabled_without_url_or_secret():
    world = World()
    for url, secret in ((None, SECRET), ("", SECRET), (WORKER, None), (WORKER, "")):
        client = worker_client.WorkerClient(url, secret, world.client(), clock=world.clock, sleep=world.sleep)
        assert client.enabled is False
        assert client.live(url="u", signin_deadline="d", budget_usd=1.0) is True
        assert client.offline("owner", 0.0, 0.0) is True
    assert world.http == []


# --- the ledger -------------------------------------------------------------------------------------------------

def test_ledger_month_total_and_append(tmp_path):
    led = ledger.Ledger(tmp_path / "sub" / "ledger.jsonl")
    month = ledger.month_key(T0)
    assert led.month_total(month) == 0.0
    led.append(0.4, "time", T0)
    led.append(0.35, "budget", T0 + 60)
    led.append(5.0, "time", T0 - 40 * 86400)  # another month
    assert led.month_total(month) == pytest.approx(0.75)
    lines = ledger_lines(tmp_path / "sub" / "ledger.jsonl")
    assert len(lines) == 3 and lines[0]["reason"] == "time" and lines[0]["month"] == month
    assert lines[0]["spent_usd"] == 0.4


def test_ledger_default_path():
    assert ledger.DEFAULT_PATH.parts[-3:] == ("RoadmapTutor", "demo", "ledger.jsonl")


# --- the env file -----------------------------------------------------------------------------------------------

def test_read_env_file(tmp_path):
    p = tmp_path / "e"
    p.write_text("# c\n\nA=1\nexport B='two'\nC=\"three # not a comment\"\nD=four # comment\nE=\nbad line\n")
    assert host.read_env(p) == {"A": "1", "B": "two", "C": "three # not a comment", "D": "four", "E": ""}


# --- up ---------------------------------------------------------------------------------------------------------

def test_up_refuses_when_month_spent(demo_env):
    ledger.Ledger(demo_env.ledger).append(10.00, "time", T0)
    world = World()
    assert call(world, ["up"]) == 2
    assert not [e for e in world.events if e.startswith("compose") or e in ("import-seed", "start")]
    assert world.http == []


def test_budget_is_min_of_1_and_month_left(demo_env):
    led = ledger.Ledger(demo_env.ledger)
    led.append(9.00, "time", T0)
    led.append(0.40, "budget", T0)
    world = World([st(ended=True)])
    call(world, ["up"])
    start = next(a for a in world.argv if kind(a) == "start")
    assert start[start.index("--budget") + 1] == "0.60"
    assert start[start.index("--seed-slug") + 1] == "kubernetes"
    assert world.bodies("/live")[0]["budget_usd"] == pytest.approx(0.60)


def test_budget_is_one_dollar_with_room(demo_env):
    world = World([st(ended=True)])
    call(world, ["up"])
    start = next(a for a in world.argv if kind(a) == "start")
    assert start[start.index("--budget") + 1] == "1.00"


def test_up_happy_path_order(demo_env):
    world = World([st(), st(ended=True)])
    assert call(world, ["up"]) == 0
    assert world.events == [
        "compose ps", "funnel status",          # preflight: nothing of the demo already running
        "compose up", "import-seed", "start",
        "funnel start", "funnel status",        # the Funnel serves 8100 before going live
        "POST /live",
        "status", "status",                     # the loop; the second status has ended
        "POST /offline",                        # teardown 1
        "funnel terminate", "funnel status",    # teardown 2
        "compose down",                         # teardown 3
    ]
    up = next(a for a in world.argv if kind(a) == "compose up")
    assert up[:8] == ["docker", "compose", "-f", "compose.yaml", "-f", "compose.demo.yaml", "-p",
                      "roadmap-tutor-demo"]
    assert up[8:] == ["up", "-d", "--build", "--wait"]
    down = next(a for a in world.argv if kind(a) == "compose down")
    assert down[8:] == ["down", "-v", "--remove-orphans"]
    assert ["tailscale", "funnel", "8100"] in world.argv
    exec_status = next(a for a in world.argv if kind(a) == "status")
    assert exec_status[8:] == ["exec", "-T", "api", "python", "-m", "backend.tutor", "demo", "status"]
    assert world.seed_in == b"SEED-BYTES"
    live = world.bodies("/live")[0]
    assert live["url"] == f"{PUBLIC}/#demo={TICKET}"
    assert live["signin_deadline"] == iso(T0 + 600)
    assert world.sleeps == [15]
    (off,) = world.bodies("/offline")
    assert off["reason"] == "no_signin" and off["spent_usd"] == 0.0
    (line,) = ledger_lines(demo_env.ledger)
    assert line["reason"] == "no_signin" and line["spent_usd"] == 0.0


def test_up_end_reasons(demo_env):
    cases = [
        (st(redeemed=True, ends_at=T0 + 10, ended=True, spent=0.3), "time"),
        (st(redeemed=True, ends_at=T0 + 2700, spent=1.0), "budget"),
        (st(ended=True), "no_signin"),
    ]
    for status, reason in cases:
        demo_env.ledger.unlink(missing_ok=True)
        world = World([status])
        assert call(world, ["up"]) == 0
        assert world.bodies("/offline")[0]["reason"] == reason
        assert ledger_lines(demo_env.ledger)[0]["reason"] == reason


def test_end_of_demo_grace_keeps_the_funnel_up(demo_env):
    """After a time or budget end the visitor's page must still reach the api (and see the 410) for 45 s."""
    for status, reason in ((st(redeemed=True, ends_at=T0 + 10, ended=True, spent=0.3), "time"),
                           (st(redeemed=True, ends_at=T0 + 2700, spent=1.0, ended=True), "budget")):
        demo_env.ledger.unlink(missing_ok=True)
        world = World([status, dict(status, spent_usd=0.31 if reason == "time" else 1.0)])
        during = []
        world.on_sleep = lambda secs, w=world: during.append((secs, w.funnel_on, w.stack_up, list(w.events)))
        assert call(world, ["up"]) == 0
        assert world.sleeps == [host.END_GRACE_S] and host.END_GRACE_S == 45
        secs, funnel_on, stack_up, events = during[0]
        assert funnel_on and stack_up and "POST /offline" not in events and "funnel terminate" not in events
        assert world.bodies("/offline")[0]["reason"] == reason
        if reason == "time":  # the spend is read again after the grace
            assert ledger_lines(demo_env.ledger)[-1]["spent_usd"] == pytest.approx(0.31)


def test_no_grace_when_nobody_signed_in(demo_env):
    world = World([st(ended=True)])
    assert call(world, ["up"]) == 0
    assert world.sleeps == []


def test_ctrl_c_during_the_grace_keeps_the_end_reason(demo_env):
    world = World([st(redeemed=True, ends_at=T0 + 2700, spent=1.0, ended=True)])
    world.on_sleep = lambda _s: world.handlers[signal.SIGINT](signal.SIGINT, None)
    assert call(world, ["up"]) == 0
    assert world.bodies("/offline")[0]["reason"] == "budget"
    assert ledger_lines(demo_env.ledger)[-1]["reason"] == "budget"


def test_offline_carries_spend_and_month_total(demo_env):
    ledger.Ledger(demo_env.ledger).append(2.50, "time", T0)
    world = World([st(redeemed=True, ends_at=T0 + 10, ended=True, spent=0.42)])
    assert call(world, ["up"]) == 0
    off = world.bodies("/offline")[0]
    assert off["spent_usd"] == pytest.approx(0.42)
    assert off["month_usd"] == pytest.approx(2.92)
    assert ledger_lines(demo_env.ledger)[-1]["spent_usd"] == pytest.approx(0.42)


def test_progress_lines(demo_env):
    rust = {"slug": "rust", "title": "Rust", "status": "ingesting", "resources": 3, "chunks": 10}
    done = dict(rust, status="ready", resources=12, chunks=340)
    end = T0 + 2700
    world = World([
        st(),
        st(redeemed=True, ends_at=end),
        st(redeemed=True, ends_at=end, roadmaps=[rust]),
        st(redeemed=True, ends_at=end, roadmaps=[rust]),
        st(redeemed=True, ends_at=end, roadmaps=[done]),
        st(redeemed=True, ends_at=end, roadmaps=[done], spent=0.85),
        st(redeemed=True, ends_at=T0 + 240, roadmaps=[done], spent=0.86),
        st(redeemed=True, ends_at=T0 + 240, roadmaps=[done], spent=0.9),
        st(redeemed=True, ends_at=T0 + 240, roadmaps=[done], spent=0.9, ended=True),
    ])
    assert call(world, ["up"]) == 0
    assert progress(world) == [
        "visitor signed in",
        'added roadmap "Rust", ingesting',
        "ingestion finished: 12 resources, 340 chunks",
        "80% of the budget used",
        "5 minutes left",
    ]
    assert world.bodies("/offline")[0]["reason"] == "time"


def test_failed_ingestion_milestone(demo_env):
    rust = {"slug": "rust", "title": "Rust", "status": "ingesting", "resources": 3, "chunks": 10}
    failed = dict(rust, status="failed", resources=4, chunks=0)
    world = World([st(redeemed=True, ends_at=T0 + 2700, roadmaps=[rust]),
                   st(redeemed=True, ends_at=T0 + 2700, roadmaps=[failed]),
                   st(redeemed=True, ends_at=T0 + 10, roadmaps=[failed], ended=True)])
    assert call(world, ["up"]) == 0
    lines = progress(world)
    assert "ingestion failed" in lines
    assert not [x for x in lines if x.startswith("ingestion finished")]


def test_a_line_a_minute_with_time_left_and_spend(demo_env, capsys):
    end = T0 + 2700
    statuses = [st()] + [st(redeemed=True, ends_at=end, spent=0.05 * i) for i in range(1, 10)]
    world = World(statuses + [st(redeemed=True, ends_at=end, spent=0.5, ended=True)])
    assert call(world, ["up"]) == 0  # polls at T0, T0+15, ..., T0+150
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("demo: ")]
    assert lines == [
        "demo: sign-in window closes in 10:00 · $0.00 of $1.00 spent",
        "demo: 44:00 left · $0.20 of $1.00 spent",        # T0+60
        "demo: 43:00 left · $0.40 of $1.00 spent",        # T0+120
    ]


def test_live_refused_ends_the_demo_as_an_error(demo_env):
    world = World([st()], worker_status={"/live": 500})
    world.on_sleep = lambda _s: len(world.sleeps) > 50 and pytest.fail("the demo kept running after /live failed")
    assert call(world, ["up"]) == 1
    assert len(world.bodies("/live")) == 4  # the client's retries
    assert world.events.count("status") == 1  # only teardown's spend read: no watch loop
    assert world.bodies("/offline")[0]["reason"] == "error"
    assert "funnel terminate" in world.events and "compose down" in world.events
    assert ledger_lines(demo_env.ledger)[-1]["reason"] == "error"


def test_compose_down_is_retried_once(demo_env):
    world = World([st(ended=True)])
    run, downs = world.run, []

    def flaky(argv, **kw):
        if kind(argv) == "compose down":
            downs.append(1)
            world.fail["compose down"] = 1 if len(downs) == 1 else 0
        return run(argv, **kw)

    world.run = flaky
    assert call(world, ["up"]) == 0
    assert world.events.count("compose down") == 2
    assert not (demo_env.dir / "recorded.json").exists()


def test_failed_teardown_then_down_records_the_demo_once(demo_env):
    status = st(redeemed=True, ends_at=T0 + 10, ended=True, spent=0.42)
    world = World([status])
    world.fail["compose down"] = 1
    assert call(world, ["up"]) == 1
    assert world.events.count("compose down") == 2  # tried twice
    assert [x["spent_usd"] for x in ledger_lines(demo_env.ledger)] == [pytest.approx(0.42)]
    assert (demo_env.dir / "recorded.json").exists()

    # the owner runs ./demo down: the container is still there, its spend was already recorded
    later = World([status], stack_up=True)
    assert call(later, ["down"]) == 0
    assert "compose down" in later.events
    assert [x["spent_usd"] for x in ledger_lines(demo_env.ledger)] == [pytest.approx(0.42)]
    assert not (demo_env.dir / "recorded.json").exists()


def test_down_after_failed_teardown_with_unreadable_status_records_nothing_more(demo_env):
    world = World([st(redeemed=True, ends_at=T0 + 10, ended=True, spent=0.42)])
    world.fail["compose down"] = 1
    call(world, ["up"])
    later = World(stack_up=True)
    later.fail["status"] = 1
    assert call(later, ["down"]) == 0
    assert len(ledger_lines(demo_env.ledger)) == 1


def test_a_stale_record_marker_does_not_hide_another_demo(demo_env):
    (demo_env.dir / "recorded.json").write_text(json.dumps({"demo": "2020-01-01T00:00:00+00:00"}))
    world = World([st(redeemed=True, ends_at=T0 + 900, spent=0.37)], stack_up=True)
    assert call(world, ["down"]) == 0
    assert [x["spent_usd"] for x in ledger_lines(demo_env.ledger)] == [pytest.approx(0.37)]
    # and `up` clears a leftover marker once it has checked that nothing of a demo runs
    (demo_env.dir / "recorded.json").write_text(json.dumps({"demo": iso(T0 + 600)}))
    up = World([st(ended=True)])
    assert call(up, ["up"]) == 0
    assert len(ledger_lines(demo_env.ledger)) == 2


def test_teardown_runs_on_signal_and_error(demo_env):
    # an exception in the loop
    world = World([st()])

    def boom(_s):
        raise RuntimeError("loop exploded")

    world.on_sleep = boom
    assert call(world, ["up"]) == 1
    assert world.bodies("/offline")[0]["reason"] == "error"
    assert "funnel terminate" in world.events and "compose down" in world.events
    assert world.events.index("POST /offline") < world.events.index("funnel terminate") \
        < world.events.index("compose down")
    assert ledger_lines(demo_env.ledger)[-1]["reason"] == "error"

    # a simulated SIGHUP
    demo_env.ledger.unlink()
    world = World([st()])
    world.on_sleep = lambda _s: world.handlers[signal.SIGHUP](signal.SIGHUP, None)
    assert call(world, ["up"]) == 0
    assert {s for s, _ in world.registrations} >= {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    assert world.bodies("/offline")[0]["reason"] == "owner"
    assert world.events[-4:] == ["POST /offline", "funnel terminate", "funnel status", "compose down"]
    assert ledger_lines(demo_env.ledger)[-1]["reason"] == "owner"
    # the previous handlers are put back
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        assert world.handlers[signum] == signal.SIG_DFL


def test_signal_during_teardown_does_not_abort_it(demo_env):
    world = World([st(ended=True)])
    fired = []

    def on_terminate():
        fired.append(1)
        world.handlers[signal.SIGINT](signal.SIGINT, None)  # owner presses Ctrl-C again

    orig = world.popen

    def popen(argv, **kw):
        proc = orig(argv, **kw)
        t = proc.terminate
        proc.terminate = lambda: (on_terminate(), t())
        return proc

    world.popen = popen
    assert call(world, ["up"]) == 0
    assert fired and "compose down" in world.events
    assert ledger_lines(demo_env.ledger)


def test_teardown_continues_after_a_failed_step(demo_env):
    world = World([st(ended=True)], worker_status={"/offline": 500})
    assert call(world, ["up"]) == 1
    assert len(world.bodies("/offline")) == 4
    assert world.sleeps[-3:] == [1, 2, 4]
    assert "funnel terminate" in world.events and "compose down" in world.events
    assert ledger_lines(demo_env.ledger)[-1]["reason"] == "no_signin"


def test_failed_compose_down_is_red_and_exit_1(demo_env, capsys):
    world = World([st(ended=True)])
    world.fail["compose down"] = 1
    assert call(world, ["up"]) == 1
    assert "\033[31m" in capsys.readouterr().err
    assert ledger_lines(demo_env.ledger)  # step 4 still ran


def test_funnel_still_serving_falls_back_to_off(demo_env):
    world = World([st(ended=True)])
    orig = world.popen

    def popen(argv, **kw):
        proc = orig(argv, **kw)
        t = proc.terminate

        def stubborn():
            t()
            world.funnel_on = True  # terminated, yet the serve config is still there

        proc.terminate = stubborn
        return proc

    world.popen = popen
    assert call(world, ["up"]) == 0
    assert "funnel off" in world.events
    assert world.events[-2:] == ["funnel status", "compose down"]


def test_up_failure_partway_tears_down_what_started(demo_env):
    world = World()
    world.fail["compose up"] = 1
    assert call(world, ["up"]) == 1
    assert "import-seed" not in world.events and "funnel start" not in world.events
    assert "POST /live" not in world.events
    assert "compose down" in world.events
    assert world.bodies("/offline")[0]["reason"] == "error"
    assert ledger_lines(demo_env.ledger)[-1]["spent_usd"] == 0.0


def test_up_failure_after_start_records_the_budget_if_spend_unknown(demo_env):
    world = World([st()])

    def popen(argv, **kw):
        raise FileNotFoundError("tailscale")

    world.popen = popen
    world.fail["status"] = 1  # the final spend cannot be read
    assert call(world, ["up"]) == 1
    assert "compose down" in world.events
    # the spend is unknown after a started demo: record the whole budget, never less
    assert ledger_lines(demo_env.ledger)[-1]["spent_usd"] == pytest.approx(1.0)


def test_up_needs_public_base_url(demo_env, capsys):
    demo_env.write(public="")
    world = World()
    assert call(world, ["up"]) == 2
    out = capsys.readouterr()
    assert "PUBLIC_BASE_URL=https://box.tail1234.ts.net\n" in out.out + out.err
    assert f"PUBLIC_BASE_URL is empty in {demo_env.file}" in out.err
    assert world.events == ["tailscale status"]


def test_up_needs_a_seed(demo_env, capsys):
    (demo_env.dir / "seed.jsonl.gz").unlink()
    world = World()
    assert call(world, ["up"]) == 2
    assert "./demo snapshot" in capsys.readouterr().err
    assert not [e for e in world.events if e.startswith("compose up")]


def test_up_needs_the_env_file(demo_env, capsys):
    demo_env.file.unlink()
    world = World()
    assert call(world, ["up"]) == 2
    err = capsys.readouterr().err
    assert str(demo_env.file) in err and "docker/demo.env.example" in err
    assert world.events == []


def test_env_file_lives_beside_the_seed_and_ledger():
    assert host.DEFAULT_ENV_FILE.parts[-3:] == ("RoadmapTutor", "demo", "demo.env")
    assert not str(host.DEFAULT_ENV_FILE).startswith(str(host.ROOT))


def test_every_compose_call_gets_the_env_file_path_and_whisper(demo_env):
    world = World([st(ended=True)])
    seen = []
    run = world.run
    world.run = lambda argv, **kw: (seen.append((list(argv), kw.get("env"))), run(argv, **kw))[1]
    assert call(world, ["up"]) == 0
    compose_envs = [env for argv, env in seen if argv[:2] == ["docker", "compose"]]
    assert len(compose_envs) >= 5  # ps, up, import-seed, start, status, down
    for env in compose_envs:
        assert env["DEMO_ENV_FILE"] == str(demo_env.file) and Path(env["DEMO_ENV_FILE"]).is_absolute()
        assert env["INSTALL_WHISPER"] == "true"  # compose.yaml passes it to the image build as a build arg


def test_demo_env_file_override(demo_env, tmp_path, monkeypatch):
    other = tmp_path / "elsewhere" / "my-demo.env"
    other.parent.mkdir()
    other.write_text(demo_env.file.read_text())
    demo_env.file.unlink()
    monkeypatch.setenv("DEMO_ENV_FILE", str(other))
    world = World([st(ended=True)])
    assert call(world, ["up"]) == 0
    assert world.envs[world.events.index("compose up")]["DEMO_ENV_FILE"] == str(other)


def test_host_reads_only_the_demo_env_file(demo_env, monkeypatch):
    read = []
    real = host.read_env
    monkeypatch.setattr(host, "read_env", lambda path: (read.append(Path(path)), real(path))[1])
    world = World([st(ended=True)])
    call(world, ["up"])
    call(World(), ["down"])
    assert read and set(read) == {demo_env.file}


def test_down_without_the_env_file_still_tears_down(demo_env):
    demo_env.file.unlink()
    world = World(stack_up=True, funnel_on=True)
    assert call(world, ["down"]) == 0
    assert "compose down" in world.events
    assert world.envs[world.events.index("compose down")]["DEMO_ENV_FILE"] == os.devnull


def test_failed_compose_up_prints_the_api_logs(demo_env, capsys):
    world = World()
    world.fail["compose up"] = 1
    assert call(world, ["up"]) == 1
    logs = next(a for a in world.argv if kind(a) == "compose logs")
    assert logs[:8] == host.DEMO_COMPOSE and logs[8:] == ["logs", "--no-color", "--tail", "40", "api"]
    assert world.events.index("compose logs") < world.events.index("compose down")
    err = capsys.readouterr().err
    assert "api-1  | log line 0" in err and "api-1  | log line 39" in err and "compose up failed" in err


def test_up_refuses_when_a_demo_is_already_running(demo_env):
    world = World(stack_up=True)
    assert call(world, ["up"]) == 2
    assert "compose up" not in world.events and "compose down" not in world.events


def test_no_worker_configured_prints_url(demo_env, capsys):
    demo_env.write(worker="")
    world = World([st(ended=True)])
    assert call(world, ["up"]) == 0
    assert world.http == []
    out = capsys.readouterr()
    assert f"{PUBLIC}/#demo={TICKET}" in out.out
    assert TICKET not in out.err


def test_ticket_never_printed_when_worker_configured(demo_env, capsys):
    world = World([st(ended=True)])
    call(world, ["up"])
    out = capsys.readouterr()
    assert TICKET not in out.out + out.err
    assert SECRET not in out.out + out.err


def test_up_uses_a_fresh_searxng_secret_never_printed(demo_env, capsys):
    world = World([st(ended=True)])
    call(world, ["up"])
    up_env = world.envs[world.events.index("compose up")]
    secret = up_env["SEARXNG_SECRET"]
    assert len(secret) == 64 and int(secret, 16) >= 0
    out = capsys.readouterr()
    assert secret not in out.out + out.err


def test_searxng_secret_from_environment_is_kept(demo_env, monkeypatch):
    monkeypatch.setenv("SEARXNG_SECRET", "from-env")
    world = World([st(ended=True)])
    call(world, ["up"])
    assert world.envs[world.events.index("compose up")]["SEARXNG_SECRET"] == "from-env"


# --- down -------------------------------------------------------------------------------------------------------

def test_down_is_idempotent(demo_env):
    world = World()
    assert call(world, ["down"]) == 0
    assert call(world, ["down"]) == 0
    assert world.http == []
    assert not demo_env.ledger.exists()
    assert "funnel off" not in world.events and "status" not in world.events
    down_env = world.envs[world.events.index("compose down")]
    assert down_env["SEARXNG_SECRET"]  # a placeholder: compose refuses to interpolate without it


def test_down_tears_down_a_running_demo(demo_env):
    world = World([st(redeemed=True, ends_at=T0 + 900, spent=0.37)], stack_up=True, funnel_on=True)
    assert call(world, ["down"]) == 0
    assert world.events == ["compose ps", "funnel status", "status", "POST /offline",
                            "funnel status", "funnel off", "funnel status", "compose down"]
    off = world.bodies("/offline")[0]
    assert off["reason"] == "owner" and off["spent_usd"] == pytest.approx(0.37)
    assert ledger_lines(demo_env.ledger)[-1]["spent_usd"] == pytest.approx(0.37)
    assert world.stack_up is False and world.funnel_on is False


def test_down_records_the_per_demo_budget_when_status_unreadable(demo_env):
    world = World(stack_up=True)
    world.fail["status"] = 1
    assert call(world, ["down"]) == 0
    assert ledger_lines(demo_env.ledger)[-1]["spent_usd"] == pytest.approx(host.PER_DEMO_USD)


def test_down_counts_a_stopped_container_and_records_the_budget(demo_env):
    world = World(stack_stopped=True)  # `ps -q` sees nothing, `ps -a -q` sees the container
    assert call(world, ["down"]) == 0
    ps = next(a for a in world.argv if kind(a) == "compose ps")
    assert ps[8:] == ["ps", "-a", "-q", "api"]
    # the spend is read before `compose down -v` deletes the volume, with the short teardown timeout
    assert world.events.index("status") < world.events.index("compose down")
    assert [kw["timeout"] for k, kw in world.kws if k == "status"] == [15]
    (line,) = ledger_lines(demo_env.ledger)
    assert line["spent_usd"] == pytest.approx(host.PER_DEMO_USD) and line["reason"] == "owner"
    assert world.bodies("/offline")[0]["spent_usd"] == pytest.approx(host.PER_DEMO_USD)


def test_down_with_no_container_and_no_funnel_records_nothing(demo_env):
    world = World()
    assert call(world, ["down"]) == 0
    assert not demo_env.ledger.exists() and world.http == []


def test_up_refuses_when_a_stopped_demo_container_exists(demo_env):
    world = World(stack_stopped=True)
    assert call(world, ["up"]) == 2
    assert "compose up" not in world.events and "compose down" not in world.events


class _BrokenStream:
    """A hung-up tty: every write fails with EIO."""

    def write(self, _s):
        raise OSError(5, "Input/output error")

    def flush(self):
        raise OSError(5, "Input/output error")


def test_teardown_survives_output_failing_after_sighup(demo_env, monkeypatch):
    world = World([st()], worker_status={"/offline": 500})

    def hang_up(_s):
        if world.sleeps == [15]:  # the first loop sleep: the terminal closes, output starts failing
            monkeypatch.setattr("sys.stderr", _BrokenStream())
            monkeypatch.setattr("sys.stdout", _BrokenStream())
            world.handlers[signal.SIGHUP](signal.SIGHUP, None)

    world.on_sleep = hang_up
    code = call(world, ["up"])
    monkeypatch.undo()
    assert code == 1  # /offline failed (and its red line could not even be printed)
    assert len(world.bodies("/offline")) == 4
    assert world.bodies("/offline")[0]["reason"] == "owner"
    assert "funnel terminate" in world.events and "compose down" in world.events
    assert ledger_lines(demo_env.ledger)[-1]["reason"] == "owner"


def test_teardown_spend_read_uses_a_short_timeout(demo_env):
    world = World([st()])
    world.on_sleep = lambda _s: world.handlers[signal.SIGHUP](signal.SIGHUP, None)
    call(world, ["up"])
    assert [kw["timeout"] for k, kw in world.kws if k == "status"] == [120, 15]  # the loop, the teardown read


def test_signal_right_after_funnel_popen_still_turns_the_funnel_off(demo_env):
    world = World([st()])
    orig = world.popen

    def popen(argv, **kw):
        orig(argv, **kw)  # the Funnel is up ...
        world.handlers[signal.SIGTERM](signal.SIGTERM, None)  # ... and a signal lands before s.proc is set

    world.popen = popen
    assert call(world, ["up"]) == 0
    assert "funnel off" in world.events and world.funnel_on is False
    assert world.bodies("/offline")[0]["reason"] == "owner"


def test_funnel_child_that_ignores_kill_still_falls_back_to_off(demo_env):
    world = World([st(ended=True)])
    orig = world.popen

    def popen(argv, **kw):
        proc = orig(argv, **kw)
        proc.terminate = lambda: world.events.append("funnel terminate")
        proc.kill = lambda: world.events.append("funnel kill")

        def wait(timeout=None):
            raise subprocess.TimeoutExpired(argv, timeout)

        proc.wait = wait
        return proc

    world.popen = popen
    assert call(world, ["up"]) == 0
    assert world.events.index("funnel kill") < world.events.index("funnel off") < world.events.index("compose down")
    assert world.funnel_on is False


def test_budget_floors_to_cents(demo_env):
    ledger.Ledger(demo_env.ledger).append(9.004, "time", T0)  # 0.996 left: round() would give 1.00
    world = World([st(ended=True)])
    call(world, ["up"])
    start = next(a for a in world.argv if kind(a) == "start")
    assert start[start.index("--budget") + 1] == "0.99"
    assert host.floor_cents(10 - 9.40) == 0.60


# --- snapshot and status ----------------------------------------------------------------------------------------

def test_snapshot_writes_the_seed_from_the_owners_stack(demo_env):
    (demo_env.dir / "seed.jsonl.gz").unlink()
    world = World()
    assert call(world, ["snapshot", "--exclude-url", "https://a.example/", "--exclude-url", "https://b/"]) == 0
    (argv,) = world.argv
    assert argv == ["docker", "compose", "-p", "roadmap-tutor", "exec", "-T", "api", "python", "-m",
                    "backend.tutor", "demo", "export-seed", "--slug", "kubernetes",
                    "--exclude-url", "https://a.example/", "--exclude-url", "https://b/"]
    assert world.envs[0]["SEARXNG_SECRET"]
    assert gzip.decompress((demo_env.dir / "seed.jsonl.gz").read_bytes()) == b'{"kind":"meta"}\n'
    assert sorted(p.name for p in demo_env.dir.iterdir()) == ["demo.env", "seed.jsonl.gz"]


def test_snapshot_failure_keeps_the_old_seed(demo_env):
    world = World()
    world.fail["export-seed"] = 2
    assert call(world, ["snapshot"]) != 0
    assert (demo_env.dir / "seed.jsonl.gz").read_bytes() == b"SEED-BYTES"
    assert sorted(p.name for p in demo_env.dir.iterdir()) == ["demo.env", "seed.jsonl.gz"]


def test_status_command(demo_env, capsys):
    ledger.Ledger(demo_env.ledger).append(1.25, "time", T0)
    world = World(stack_up=True, funnel_on=False)
    assert call(world, ["status"]) == 0
    out = capsys.readouterr().out
    assert "demo stack: up" in out
    assert "funnel 8100: off" in out
    assert "$1.25 of $10.00" in out
    assert world.events == ["compose ps", "funnel status"]


def test_wrapper_script_is_executable():
    import os

    path = host.ROOT / "demo"
    assert path.exists() and os.access(path, os.X_OK)
    assert "backend.tutor.demo.host" in path.read_text()


# --- the Funnel check reads the JSON status (foreground sessions are missing from the text one) ------------------

def _funnel_host(stdout: str, rc: int = 0) -> tuple[host.Host, list]:
    calls: list = []

    def run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr="")

    return host.Host(run=run, popen=None, clock=lambda: T0, sleep=lambda s: None, http=None,
                     signals=lambda *a: None), calls


@pytest.mark.parametrize("payload, expected", [
    (funnel_json(foreground=True), True),                  # `tailscale funnel 8100`, as ./demo up starts it
    (funnel_json(foreground=False), True),                 # a --bg Funnel
    ({}, False),                                           # nothing served
    (funnel_json(foreground=True, port=3000), False),      # a Funnel, but for another port
    (funnel_json(foreground=True, allow=False), False),    # served on the tailnet only, not on the Funnel
])
def test_funnel_serving_reads_the_json_status(payload, expected):
    h, calls = _funnel_host(json.dumps(payload))
    assert h.funnel_serving() is expected
    assert calls == [["tailscale", "funnel", "status", "--json"]]


def test_funnel_serving_ignores_the_text_status():
    """The text status of 1.106 says "No serve config" while a foreground Funnel is up; it must not read as off."""
    h, _ = _funnel_host("\n# Funnel on:\n\nNo serve config\n")
    assert h.funnel_serving() is None


def test_funnel_serving_unknown_when_tailscale_fails():
    h, _ = _funnel_host("", rc=1)
    assert h.funnel_serving() is None


def test_funnel_child_runs_in_its_own_process_group(demo_env):
    world = World([st(ended=True)])
    seen: list[dict] = []
    orig = world.popen

    def popen(argv, **kw):
        seen.append(kw)
        return orig(argv, **kw)

    world.popen = popen
    assert call(world, ["up"]) == 0
    assert seen and seen[0].get("start_new_session") is True


def test_group_proc_terminate_stops_a_wrappers_grandchild():
    """/usr/local/bin/tailscale on macOS is `#!/bin/sh` running the app binary as a child, not exec. Stopping only
    the wrapper left `Tailscale funnel 8100` running and the port on the Funnel after teardown."""
    import time as _time

    wrapper = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True,
                               start_new_session=True)
    proc = host.GroupProc(wrapper)
    grandchild = int(wrapper.stdout.readline())
    try:
        proc.terminate()
        proc.wait(timeout=5)
        deadline = _time.monotonic() + 5
        alive = True
        while alive and _time.monotonic() < deadline:
            try:
                os.kill(grandchild, 0)
                _time.sleep(0.05)
            except ProcessLookupError:
                alive = False
        assert not alive, "the wrapper's child survived terminate()"
    finally:
        try:
            os.kill(grandchild, signal.SIGKILL)
        except ProcessLookupError:
            pass
        wrapper.stdout.close()
