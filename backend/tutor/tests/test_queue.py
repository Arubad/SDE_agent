import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from backend.tutor.jobs import queue
from backend.tutor.jobs.queue import PermanentError, RetryableError, job_key
from backend.tutor.jobs.worker import (STUCK_AFTER_S, JobContext, WorkerPool, reap_and_settle, run_one,
                                       run_until_idle, sweep_stuck)
from backend.tutor.models import Job, Roadmap


@pytest.fixture
def rid(engine):
    r = uuid.uuid4()
    with Session(engine) as s:
        s.add(Roadmap(id=r, slug=f"q-{r.hex[:10]}", title="t", source_text="x", status="ingesting"))
        s.commit()
    yield r
    with Session(engine) as s:  # cascades the jobs; keeps unscoped queue calls in other tests isolated
        s.execute(text("delete from roadmaps where id=:r"), {"r": r})
        s.commit()


@pytest.fixture
def ctx(engine):
    return JobContext(engine=engine)


@pytest.fixture
def fake_clock(monkeypatch):
    state = {"now": datetime(2030, 1, 1, tzinfo=timezone.utc)}
    monkeypatch.setattr(queue, "clock", lambda: state["now"])
    return state


def _add(engine, rid, n=1, prefix="j", **kw):
    ids = []
    with Session(engine) as s:
        for i in range(n):
            j = queue.enqueue(s, type=kw.get("type", "t"), roadmap_id=rid, payload={"i": i},
                              key=f"{prefix}:{rid}:{i}", max_attempts=kw.get("max_attempts", 5))
            ids.append(j.id)
        s.commit()
    return ids


def _get(engine, jid):
    with Session(engine) as s:
        return s.get(Job, jid)


def test_enqueue_is_idempotent(engine, rid):
    with Session(engine) as s:
        a = queue.enqueue(s, type="t", roadmap_id=rid, payload={"a": 1}, key=f"k:{rid}")
        b = queue.enqueue(s, type="t", roadmap_id=rid, payload={"a": 2}, key=f"k:{rid}")
        s.commit()
        assert a.id == b.id
        assert s.execute(text("select count(*) from jobs where roadmap_id=:r"), {"r": rid}).scalar() == 1


def test_job_key_normalizes_urls():
    r = uuid.uuid4()
    assert job_key("fetch", r, "HTTP://A.dev/x/#f?") == job_key("fetch", r, "http://a.dev/x?utm_source=z")
    assert job_key("fetch", r, "http://a.dev/x") != job_key("fetch", r, "http://a.dev/y")
    assert job_key("fetch", r, "http://a.dev/x?q=1&utm_medium=m") == job_key("fetch", r, "http://a.dev/x?q=1")


def test_concurrent_claims_never_duplicate(engine, rid):
    _add(engine, rid, 50)
    got, lock = [], threading.Lock()

    def work(w):
        while True:
            j = queue.claim(engine, f"w{w}", roadmap_id=rid)
            if j is None:
                return
            with lock:
                got.append(j.id)

    ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 50 and len(set(got)) == 50


def test_failure_backs_off_then_dead_letters(engine, rid, fake_clock):
    (jid,) = _add(engine, rid, max_attempts=3)
    t0 = fake_clock["now"]
    j = queue.claim(engine, "w", roadmap_id=rid)
    assert j.id == jid and j.attempts == 1
    assert queue.fail(engine, jid, "boom", worker_id="w") == "queued"
    row = _get(engine, jid)
    assert row.status == "queued"
    assert 8 <= (row.not_before - t0).total_seconds() <= 12
    assert queue.claim(engine, "w", roadmap_id=rid) is None  # still backing off
    fake_clock["now"] = row.not_before + timedelta(seconds=1)
    assert queue.claim(engine, "w", roadmap_id=rid).attempts == 2
    queue.fail(engine, jid, "boom", worker_id="w")
    fake_clock["now"] += timedelta(seconds=1000)
    assert queue.claim(engine, "w", roadmap_id=rid).attempts == 3
    assert queue.fail(engine, jid, "boom", worker_id="w") == "dead"
    assert _get(engine, jid).status == "dead"


def test_backoff_is_capped():
    assert all(queue.backoff_seconds(20) <= 300 * 1.2 + 1e-9 for _ in range(50))


def test_error_is_redacted(engine, rid):
    (jid,) = _add(engine, rid)
    queue.claim(engine, "w", roadmap_id=rid)
    queue.fail(engine, jid, "contact bob@example.com failed", worker_id="w")
    err = _get(engine, jid).error
    assert "bob@example.com" not in err and "[email]" in err


def test_permanent_error_goes_straight_to_dead(engine, rid, ctx):
    _add(engine, rid)

    def h(c, j):
        raise PermanentError("nope")

    assert run_until_idle(ctx, {"t": h}, roadmap_id=rid) == 1
    with Session(engine) as s:
        j = s.execute(select(Job).where(Job.roadmap_id == rid)).scalar_one()
    assert j.status == "dead" and j.attempts == 1 and "nope" in j.error


def test_unexpected_exception_is_retryable(engine, rid, ctx, fake_clock):
    (jid,) = _add(engine, rid)

    def h(c, j):
        raise ValueError("odd")

    run_one(ctx, {"t": h}, "w", roadmap_id=rid)
    assert _get(engine, jid).status == "queued"
    assert _get(engine, jid).updated_at == fake_clock["now"]


def test_expired_lease_is_requeued(engine, rid, fake_clock):
    (jid,) = _add(engine, rid)
    queue.claim(engine, "dead-worker", roadmap_id=rid)
    assert queue.requeue_expired(engine, lease_s=600) == 0
    fake_clock["now"] += timedelta(seconds=601)
    assert queue.requeue_expired(engine, lease_s=600) >= 1
    row = _get(engine, jid)
    assert row.status == "queued" and row.locked_by is None
    assert queue.claim(engine, "w2", roadmap_id=rid).id == jid


def test_run_until_idle_runs_children(engine, rid, ctx):
    _add(engine, rid, type="parent")

    def parent(c, j):
        for i in range(3):
            c.enqueue("child", {"i": i}, (j.id, i), j.id, roadmap_id=j.roadmap_id)
        return {"spawned": 3}

    handlers = {"parent": parent, "child": lambda c, j: {"ok": True}}
    assert run_until_idle(ctx, handlers, roadmap_id=rid) == 4
    with Session(engine) as s:
        rows = s.execute(select(Job).where(Job.roadmap_id == rid)).scalars().all()
    assert len(rows) == 4 and all(r.status == "done" for r in rows)
    parent_id = next(r.id for r in rows if r.type == "parent")
    assert {r.parent_id for r in rows if r.type == "child"} == {parent_id}
    with Session(engine) as s:
        counts = queue.roadmap_job_counts(s, rid)
    assert counts == {"parent": {"done": 1}, "child": {"done": 3}}


def _status(engine, rid):
    with Session(engine) as s:
        return s.get(Roadmap, rid).status


@pytest.mark.parametrize("attempt", range(3))
def test_settled_hook_fires_once(engine, rid, ctx, attempt):
    _add(engine, rid, 20)
    calls = []
    barrier = threading.Barrier(2)

    def h(c, j):
        return None

    def work(w):
        barrier.wait()
        while run_one(ctx, {"t": h}, f"w{w}", on_settled=calls.append, roadmap_id=rid):
            pass

    ts = [threading.Thread(target=work, args=(i,)) for i in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert calls == [rid]
    assert _status(engine, rid) == "finalizing"


def test_dead_last_job_settles_and_hook_errors_are_swallowed(engine, rid, ctx):
    _add(engine, rid)

    def h(c, j):
        raise PermanentError("x")

    def hook(r):
        raise RuntimeError("hook blew up")

    assert run_until_idle(ctx, {"t": h}, roadmap_id=rid, on_settled=hook) == 1
    assert _status(engine, rid) == "finalizing"


def test_no_settle_while_work_remains(engine, rid, ctx):
    _add(engine, rid, 2)
    calls = []
    run_one(ctx, {"t": lambda c, j: None}, "w", on_settled=calls.append, roadmap_id=rid)
    assert calls == [] and _status(engine, rid) == "ingesting"


def test_worker_pool_processes_and_stops(engine, rid, ctx):
    _add(engine, rid, 6)
    done = threading.Event()
    pool = WorkerPool(ctx, {"t": lambda c, j: None}, 2, on_settled=lambda r: done.set())
    pool.start()
    try:
        assert done.wait(10)
    finally:
        pool.stop(5)
    assert not pool._threads
    assert not [t for t in threading.enumerate() if t.name.startswith("job-worker")]


def test_job_span_is_exported_when_provider_configured(engine, rid, ctx):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from backend.tutor.telemetry import setup_tracing

    exporter = InMemorySpanExporter()
    provider = setup_tracing(None, exporter=exporter)
    _add(engine, rid)
    run_one(ctx, {"t": lambda c, j: None}, "w", tracer_provider=provider, roadmap_id=rid)
    assert "job:t" in {s.name for s in exporter.get_finished_spans()}


def test_poison_job_is_dead_lettered_on_expiry_and_settles(engine, rid, fake_clock):
    (jid,) = _add(engine, rid, max_attempts=2)
    calls = []
    for n in (1, 2):
        assert queue.claim(engine, "w", roadmap_id=rid).attempts == n
        fake_clock["now"] += timedelta(seconds=601)
        reap_and_settle(engine, calls.append)
        if n == 1:
            assert _get(engine, jid).status == "queued" and calls == []
    row = _get(engine, jid)
    assert row.status == "dead" and row.error == "lease expired"
    assert _status(engine, rid) == "finalizing" and calls == [rid]
    reap_and_settle(engine, calls.append)
    assert calls == [rid]


def test_stale_worker_cannot_complete_or_fail(engine, rid, fake_clock):
    (jid,) = _add(engine, rid)
    queue.claim(engine, "A", roadmap_id=rid)
    fake_clock["now"] += timedelta(seconds=601)
    assert queue.requeue_expired(engine) >= 1
    assert queue.claim(engine, "B", roadmap_id=rid).locked_by == "B"
    assert queue.complete(engine, jid, {"x": 1}, worker_id="A") is False
    assert queue.fail(engine, jid, "late", worker_id="A") is None
    row = _get(engine, jid)
    assert row.status == "running" and row.locked_by == "B" and row.result is None and row.error is None
    assert queue.complete(engine, jid, worker_id="B") is True


def test_empty_handlers_claims_nothing(engine, rid, ctx):
    (jid,) = _add(engine, rid)
    assert run_one(ctx, {}, "w", roadmap_id=rid) is False
    assert _get(engine, jid).status == "queued"


# -- the sweep for roadmaps left ingesting/finalizing by a crash ---------------------------------------
@pytest.fixture
def roadmaps(engine):
    made = []

    def make(status, job_status="done", age_s=None):
        """A roadmap in `status` with one job in `job_status`, last updated `age_s` seconds before queue.clock()."""
        r = uuid.uuid4()
        with Session(engine) as s:
            s.add(Roadmap(id=r, slug=f"sw-{r.hex[:10]}", title="t", source_text="x", status=status))
            s.flush()
            j = queue.enqueue(s, type="t", roadmap_id=r, payload={}, key=f"sw:{r}")
            j.status = job_status
            j.updated_at = queue.clock() - timedelta(seconds=age_s if age_s is not None else STUCK_AFTER_S + 5)
            s.commit()
        made.append(r)
        return r
    yield make
    with Session(engine) as s:
        s.execute(text("delete from roadmaps where id = any(:ids)"), {"ids": made})
        s.commit()


def test_sweep_settles_stuck_roadmaps_and_leaves_active_ones(engine, roadmaps, fake_clock):
    stuck_ingesting = roadmaps("ingesting")  # died between complete() and the settle check
    stuck_finalizing = roadmaps("finalizing")  # died inside the hook, after the CAS
    dead_last = roadmaps("ingesting", job_status="dead")
    busy = roadmaps("ingesting", job_status="queued")  # work remains (e.g. backing off)
    running = roadmaps("finalizing", job_status="running")
    recent = roadmaps("finalizing", age_s=STUCK_AFTER_S - 5)  # a hook may still be running: not yet
    done = roadmaps("ready")
    calls = []
    sweep_stuck(engine, calls.append)
    assert {stuck_ingesting, stuck_finalizing, dead_last} <= set(calls)
    assert not {busy, running, recent, done} & set(calls)
    assert calls.count(stuck_ingesting) == calls.count(stuck_finalizing) == 1
    assert _status(engine, stuck_ingesting) == "finalizing"  # through the normal CAS
    assert [_status(engine, r) for r in (busy, running, recent, done)] == ["ingesting", "finalizing",
                                                                           "finalizing", "ready"]


def test_sweep_without_a_hook_does_nothing(engine, roadmaps, fake_clock):
    stuck = roadmaps("ingesting")
    sweep_stuck(engine, None)
    assert _status(engine, stuck) == "ingesting"  # no hook to finish it: do not strand it in finalizing


def test_sweep_races_safely_with_itself(engine, roadmaps, fake_clock):
    stuck = roadmaps("ingesting")
    calls, barrier = [], threading.Barrier(3)

    def go():
        barrier.wait()
        sweep_stuck(engine, calls.append)
    ts = [threading.Thread(target=go) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert 1 <= calls.count(stuck)  # the CAS lets one sweep win; a later one may see `finalizing` and re-run
    assert _status(engine, stuck) == "finalizing"  # the hook, which is idempotent (finalize_roadmap is)


def test_pool_start_sweeps_stuck_roadmaps(engine, roadmaps, ctx):
    stuck = roadmaps("finalizing")
    seen = threading.Event()
    pool = WorkerPool(ctx, {"t": lambda c, j: None}, 1, on_settled=lambda r: seen.set() if r == stuck else None)
    pool.start()
    try:
        assert seen.wait(10)
    finally:
        pool.stop(5)


# -- worker ids ----------------------------------------------------------------------------------------
def test_worker_ids_are_unique_across_pools_and_processes(engine, rid, ctx):
    import os
    import socket

    a = WorkerPool(ctx, {"t": lambda c, j: None}, 2)
    b = WorkerPool(ctx, {"t": lambda c, j: None}, 2)  # e.g. the API's pool and a CLI `ingest` pool
    ids = a.worker_ids + b.worker_ids
    assert len(set(ids)) == 4
    assert all(socket.gethostname() in w and str(os.getpid()) in w for w in ids)
    (jid,) = _add(engine, rid)
    run_until_idle(ctx, {"t": lambda c, j: None}, roadmap_id=rid)  # the inline runner too
    with Session(engine) as s:
        assert s.get(Job, jid).status == "done"
    claimed = []
    _add(engine, rid, prefix="again")
    run_until_idle(ctx, {"t": lambda c, j: claimed.append(j.locked_by)}, roadmap_id=rid)
    assert claimed and claimed[0] != "inline" and str(os.getpid()) in claimed[0]


# --- heartbeat -----------------------------------------------------------------------------------------------

def _heartbeat_threads():
    return [t for t in threading.enumerate() if t.name.startswith("job-heartbeat") and t.is_alive()]


def _counting_heartbeat(monkeypatch, n, real=None):
    """Wrap queue.heartbeat; `reached` is set after n calls. Returns (reached, calls)."""
    real = real or queue.heartbeat
    reached, calls = threading.Event(), []

    def wrapped(engine, job_id, *, worker_id):
        out = real(engine, job_id, worker_id=worker_id)
        calls.append(out)
        if len(calls) >= n:
            reached.set()
        return out

    monkeypatch.setattr(queue, "heartbeat", wrapped)
    return reached, calls


def test_heartbeat_is_fenced(engine, rid, fake_clock):
    (jid,) = _add(engine, rid)
    assert queue.claim(engine, "w1", roadmap_id=rid).id == jid
    fake_clock["now"] += timedelta(seconds=300)
    assert queue.heartbeat(engine, jid, worker_id="w1") is True
    assert _get(engine, jid).locked_at == fake_clock["now"]
    stamp = fake_clock["now"]
    fake_clock["now"] += timedelta(seconds=300)
    assert queue.heartbeat(engine, jid, worker_id="w2") is False
    assert _get(engine, jid).locked_at == stamp
    assert queue.complete(engine, jid, worker_id="w1") is True
    assert queue.heartbeat(engine, jid, worker_id="w1") is False  # settled: never touched again
    assert _get(engine, jid).locked_at is None


def test_heartbeat_keeps_lease(engine, rid, ctx, fake_clock, monkeypatch):
    (jid,) = _add(engine, rid)
    _, calls = _counting_heartbeat(monkeypatch, 2)
    release = threading.Event()

    def handler(c, job):
        fake_clock["now"] += timedelta(seconds=700)  # past the lease, as a long transcription would be
        after = len(calls)  # beats before the jump saw the old clock; one more may be in flight: wait for two after it
        deadline = time.monotonic() + 5
        while len(calls) < after + 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(calls) >= after + 2
        assert queue.requeue_expired(engine, lease_s=600) == 0  # the heartbeat kept locked_at fresh
        release.set()
        return {"ok": True}

    assert run_one(ctx, {"t": handler}, "w1", roadmap_id=rid, heartbeat_s=0.02) is True
    assert release.is_set()
    row = _get(engine, jid)
    assert row.status == "done" and row.result == {"ok": True}
    assert _heartbeat_threads() == []


def test_without_heartbeat_the_lease_would_expire(engine, rid, ctx, fake_clock):
    (jid,) = _add(engine, rid)
    seen = {}

    def handler(c, job):
        fake_clock["now"] += timedelta(seconds=700)
        seen["requeued"] = queue.requeue_expired(engine, lease_s=600)
        return None

    run_one(ctx, {"t": handler}, "w1", roadmap_id=rid, heartbeat_s=3600)
    assert seen["requeued"] == 1  # the control: the heartbeat is what saves it
    assert _get(engine, jid).status == "queued"  # and the settle was fenced off


@pytest.mark.parametrize("every", [0, -1])
def test_heartbeat_disabled_when_not_positive(engine, rid, ctx, monkeypatch, every):
    _add(engine, rid)
    _, calls = _counting_heartbeat(monkeypatch, 1)
    during = []

    def handler(c, job):
        time.sleep(0.1)
        during.append(_heartbeat_threads())

    assert run_one(ctx, {"t": handler}, "w1", roadmap_id=rid, heartbeat_s=every) is True
    assert during == [[]] and calls == []
    assert _heartbeat_threads() == []


def test_heartbeat_stops_after_handler(engine, rid, ctx, monkeypatch):
    _add(engine, rid, n=2)
    reached, calls = _counting_heartbeat(monkeypatch, 1)
    state = {}

    def ok(c, job):
        state["ok_beat"] = reached.wait(5)  # asserted in the test body: run_one swallows handler exceptions

    def boom(c, job):
        state["before"] = len(calls)
        deadline = time.monotonic() + 5
        while len(calls) <= state["before"] and time.monotonic() < deadline:
            time.sleep(0.005)  # a live heartbeat on the failure path beats once more
        state["beat"] = len(calls) > state["before"]
        raise PermanentError("x")

    assert run_one(ctx, {"t": ok}, "w1", roadmap_id=rid, heartbeat_s=0.02) is True
    assert state["ok_beat"] is True
    assert _heartbeat_threads() == []
    n = len(calls)
    assert n >= 1
    stable = len(calls)
    threading.Event().wait(0.1)
    assert len(calls) == stable  # nothing beats after the first run_one returned
    assert run_one(ctx, {"t": boom}, "w1", roadmap_id=rid, heartbeat_s=0.02) is True  # also on failure
    assert state["beat"] is True and _heartbeat_threads() == []
    stable = len(calls)
    threading.Event().wait(0.1)
    assert len(calls) == stable >= n


def test_heartbeat_errors_are_logged_and_the_loop_continues(engine, rid, ctx, monkeypatch, caplog):
    (jid,) = _add(engine, rid)
    real = queue.heartbeat
    first = []

    def flaky(engine_, job_id, *, worker_id):
        if not first:
            first.append(1)
            raise RuntimeError("db down")
        return real(engine_, job_id, worker_id=worker_id)

    reached, _ = _counting_heartbeat(monkeypatch, 3, real=flaky)

    def handler(c, job):
        assert reached.wait(5)

    with caplog.at_level("ERROR"):
        run_one(ctx, {"t": handler}, "w1", roadmap_id=rid, heartbeat_s=0.02)
    assert _get(engine, jid).status == "done"
    assert any("heartbeat" in r.getMessage() for r in caplog.records)


def test_on_job_hook_gets_each_settled_status(engine, rid, ctx, fake_clock):
    _add(engine, rid, type="flaky")
    calls = []
    seen = {"n": 0}

    def flaky(c, j):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RetryableError("timeout")
        return {"x": 1}

    def spy(eng, job, status, result, error):
        calls.append((eng, job.type, status, result, error))

    run_until_idle(ctx, {"flaky": flaky}, roadmap_id=rid, on_job=spy)
    fake_clock["now"] += timedelta(seconds=1000)  # past the retry backoff
    run_until_idle(ctx, {"flaky": flaky}, roadmap_id=rid, on_job=spy)
    assert [c[2] for c in calls] == ["retry", "done"]
    assert calls[0][4] == "RetryableError: timeout" and calls[0][3] is None
    assert calls[1][3] == {"x": 1} and calls[1][4] is None and calls[1][0] is engine
