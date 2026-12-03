"""The judge calibration tool: Cohen's kappa, the loopback review server, export and the report."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from backend.core import config
from backend.tutor.eval import calibration as C
from backend.tutor.eval.judge import CRITERIA, RUBRIC_VERSION

T, F = True, False


def test_kappa_known_values():
    assert C.cohen_kappa([T, T, F, F], [T, F, F, F]) == pytest.approx(0.5)
    assert C.cohen_kappa([T, F, T, F], [T, F, T, F]) == pytest.approx(1.0)
    assert C.cohen_kappa([T, T], [T, T]) is None  # both constant: expected agreement is 1
    assert C.cohen_kappa([F, F, F], [F, F, F]) is None
    assert C.cohen_kappa([T, T, T], [T, T, F]) == pytest.approx(0.0)  # one constant rater: 0, not n/a
    assert C.cohen_kappa([F, F, F, F], [F, T, F, F]) == pytest.approx(0.0)
    assert C.cohen_kappa([], []) is None
    assert C.cohen_kappa([T], [T, F]) is None


@pytest.fixture
def cal(tmp_path, monkeypatch):
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    for i in range(3):
        (tdir / f"p__s__r{i}.json").write_text(json.dumps(
            {"config": f"p/s/r{i}", "persona": "p", "scenario": "s", "transcript": [
                {"role": "learner", "text": f"hi <b>{i}</b>"}, {"role": "tutor", "text": "hello"}]}))
    monkeypatch.setattr(C, "TRANSCRIPTS_DIR", tdir)
    monkeypatch.setattr(C, "GRADES_PATH", tmp_path / "grades.json")
    monkeypatch.setattr(C, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(C, "JUDGE_CACHE_DIR", tmp_path / "judge")
    return tmp_path


@pytest.fixture
def server(cal):
    srv = C.make_server(0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _req(srv, method, path, body=None, host=None):
    port = srv.server_address[1]
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                               data=None if body is None else json.dumps(body).encode(),
                               headers={"Host": host or f"127.0.0.1:{port}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_server_binds_loopback_only(server):
    assert server.server_address[0] == "127.0.0.1"


def test_put_grade_validates_and_persists(server, cal):
    full = {c: True for c in CRITERIA}
    status, body = _req(server, "GET", "/api/transcripts")
    ids = [t["id"] for t in json.loads(body)]
    assert ids == ["p__s__r0", "p__s__r1", "p__s__r2"]
    assert _req(server, "PUT", "/api/grades/nope", full)[0] == 400
    assert _req(server, "PUT", f"/api/grades/{ids[0]}", {k: v for k, v in full.items() if k != "cites"})[0] == 400
    assert _req(server, "PUT", f"/api/grades/{ids[0]}", {**full, "cites": "yes"})[0] == 400
    assert _req(server, "GET", "/api/grades")[1] == b"{}"
    assert _req(server, "PUT", f"/api/grades/{ids[0]}", {**full, "cites": False, "note": "n"})[0] == 200
    grades = json.loads(_req(server, "GET", "/api/grades")[1])
    assert grades == {ids[0]: {**full, "cites": False, "note": "n"}}
    assert json.loads((cal / "grades.json").read_text()) == grades
    assert [p.name for p in cal.glob("*.tmp*")] == []  # the atomic write leaves no temp file


def test_rejects_foreign_host_header(server):
    port = server.server_address[1]
    assert _req(server, "GET", "/api/grades", host="evil.example")[0] == 403
    assert _req(server, "PUT", "/api/grades/p__s__r0", {c: True for c in CRITERIA}, host=f"evil.example:{port}")[0] == 403
    assert _req(server, "GET", "/api/grades", host=f"localhost:{port}")[0] == 200
    assert _req(server, "GET", "/api/grades", host="127.0.0.1:1")[0] == 403


def test_page_has_no_external_or_innerhtml():
    page = C.PAGE_PATH.read_text()
    assert "innerHTML" not in page and "http://" not in page and "https://" not in page
    assert "<script src" not in page and "textContent" in page
    assert C.PAGE_PATH.is_file()


def test_report_without_grades(cal):
    out = C.report()
    text = (cal / "results" / "calibration_latest.md").read_text()
    assert "no grades yet" in text and out["graded"] == 0


def test_report_computes_kappa_from_cached_verdicts(cal, monkeypatch):
    from backend.tutor.eval import judge as J
    docs = {p.stem: json.loads(p.read_text()) for p in C.TRANSCRIPTS_DIR.glob("*.json")}
    verdicts = [{"checks_understanding": T, "no_dumping": T, "cites": T, "follows_plan": T, "rationale": "r"},
                {"checks_understanding": F, "no_dumping": T, "cites": F, "follows_plan": T, "rationale": "r"},
                {"checks_understanding": T, "no_dumping": F, "cites": F, "follows_plan": F, "rationale": "r"}]
    C.JUDGE_CACHE_DIR.mkdir()
    for (tid, d), v in zip(sorted(docs.items()), verdicts):
        (C.JUDGE_CACHE_DIR / f"{J.cache_key(d['transcript'])}.json").write_text(json.dumps(v))
    mine = [dict.fromkeys(CRITERIA, True), {**dict.fromkeys(CRITERIA, False), "no_dumping": True},
            {**dict.fromkeys(CRITERIA, True), "cites": False}]
    C.GRADES_PATH.write_text(json.dumps(dict(zip(sorted(docs), mine))))
    out = C.report()
    assert out["graded"] == 3
    assert out["criteria"]["cites"]["agreement"] == pytest.approx(1.0)
    assert out["criteria"]["cites"]["kappa"] == pytest.approx(1.0)
    assert out["criteria"]["checks_understanding"]["agreement"] == pytest.approx(1.0)
    # Disagreeing criteria. no_dumping: mine T,T,T (constant) vs the judge's T,T,F: kappa is 0, not n/a.
    assert out["criteria"]["no_dumping"]["agreement"] == pytest.approx(2 / 3)
    assert out["criteria"]["no_dumping"]["kappa"] == pytest.approx(0.0)
    # follows_plan: mine T,F,T vs T,T,F: po 1/3, pe 5/9, kappa -0.5.
    assert out["criteria"]["follows_plan"]["agreement"] == pytest.approx(1 / 3)
    assert out["criteria"]["follows_plan"]["kappa"] == pytest.approx(-0.5)
    text = (cal / "results" / "calibration_latest.md").read_text()
    assert "single judge sample" in text
    assert "| no_dumping | 3 | 67% | 0.00 |" in text and "| follows_plan | 3 | 33% | -0.50 |" in text
    assert "either rater gave the same answer" not in text  # the old, wrong footnote
    assert "expected agreement is 1" in text and "uninformative" in text


def test_report_names_who_graded_and_flags_model_grades(cal):
    ids = sorted(p.stem for p in C.TRANSCRIPTS_DIR.glob("*.json"))
    model = {**dict.fromkeys(CRITERIA, True), "grader": "Claude Fable 5.2 (high effort)"}
    C.GRADES_PATH.write_text(json.dumps({ids[0]: model, ids[1]: model, ids[2]: dict.fromkeys(CRITERIA, True)}))
    out = C.report()
    assert out["graders"] == {"Claude Fable 5.2 (high effort)": 2, "owner": 1}
    text = (cal / "results" / "calibration_latest.md").read_text()
    assert "Graded by: Claude Fable 5.2 (high effort) (2), owner (1)." in text
    assert "not all by a human" in text


def test_report_by_the_owner_alone_has_no_model_warning(cal):
    ids = sorted(p.stem for p in C.TRANSCRIPTS_DIR.glob("*.json"))
    C.GRADES_PATH.write_text(json.dumps({i: dict.fromkeys(CRITERIA, True) for i in ids}))
    C.report()
    text = (cal / "results" / "calibration_latest.md").read_text()
    assert "Graded by: owner (3)." in text and "not all by a human" not in text


def test_report_never_calls_a_model(cal, monkeypatch):
    """A verdict missing from the cache is reported as unjudged; under replay no Foundry client is ever built."""
    from backend.core import llm

    def boom(*a, **k):
        raise AssertionError("a model client was built")
    monkeypatch.setattr(llm, "_foundry_client", boom)
    monkeypatch.setattr(llm, "_foundry_async_client", boom)
    monkeypatch.setattr(config, "LLM_PROVIDER", "foundry")  # report() must override it
    tid = "p__s__r0"
    C.GRADES_PATH.write_text(json.dumps({tid: {**dict.fromkeys(CRITERIA, True)}}))
    out = C.report()
    assert out["unjudged"] == [tid]
    assert config.LLM_PROVIDER == "foundry"  # restored


def test_export_redacts_drops_verdict_and_stamps_version(cal, monkeypatch):
    src = cal / "src"
    src.mkdir()
    for persona in ("a", "b"):
        for scen in ("x", "y"):
            (src / f"{persona}__{scen}__r1.json").write_text(json.dumps(
                {"config": "c", "persona": persona, "scenario": scen, "split": "test", "verdict": {"cites": True},
                 "transcript": [{"role": "learner", "text": "mail me at joe@example.com"}]}))
    monkeypatch.setattr(C, "SOURCE_DIR", src)
    out_dir = cal / "out"
    monkeypatch.setattr(C, "TRANSCRIPTS_DIR", out_dir)
    paths = C.export(3)
    assert len(paths) == 3
    assert {p.name.split("__")[0] for p in paths} == {"a", "b"}  # round-robin across personas
    doc = json.loads(paths[0].read_text())
    assert doc["rubric_version"] == RUBRIC_VERSION and "verdict" not in doc
    assert "joe@example.com" not in paths[0].read_text()
    assert len(C.export()) == 4  # fewer than 20: all of them


def test_committed_calibration_set_hits_the_judge_cache_without_a_model(monkeypatch, tmp_path):
    """The committed transcripts all have a cached verdict: judge() makes no request (replay with no recordings)."""
    from backend.tutor.eval import judge as J
    from backend.tutor.eval.common import llm_mode
    files = sorted(C.TRANSCRIPTS_DIR.glob("*.json"))
    if not files:
        pytest.skip("no committed calibration transcripts")
    with llm_mode("replay", tmp_path / "empty"):
        for f in files:
            v = J.judge(json.loads(f.read_text())["transcript"], cache_dir=C.JUDGE_CACHE_DIR)
            assert "error" not in v, f.name
