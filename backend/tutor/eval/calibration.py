"""Judge calibration: hand-grade tutor transcripts and measure how far the rubric judge agrees (Cohen's kappa).

    python -m backend.tutor.eval.calibration export          copy up to 20 transcripts for grading
    python -m backend.tutor.eval.calibration serve [--port]  the review page (loopback only, default port 8770)
    python -m backend.tutor.eval.calibration report          kappa and agreement per criterion

`export` copies redacted transcripts from `results/tutor_transcripts/` into `data/calibration/transcripts/`
without the judge's verdict (so grading is blind) and stamps each with RUBRIC_VERSION. `serve` is a standalone
tool, not part of the product: it binds 127.0.0.1 only and answers 403 to any request whose Host header is not
127.0.0.1:<port> or localhost:<port> (a DNS-rebinding guard for the PUT endpoint). Grades are written atomically
to `data/calibration/grades.json`. `report` compares the grades with the judge's cached verdicts
(`cache/judge/`) and never makes a model call: it runs under the replay provider with no recordings, so a
transcript with no cached verdict is listed as unjudged. Verdicts are a single judge sample, and the judge has
proved unstable between rubric versions, so read the kappas with that in mind."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from backend.core.redact import redact_obj
from backend.tutor.eval import judge as judge_mod
from backend.tutor.eval.common import llm_mode
from backend.tutor.eval.judge import CRITERIA, RUBRIC, RUBRIC_VERSION

HERE = Path(__file__).resolve().parent
SOURCE_DIR = HERE / "results" / "tutor_transcripts"
DATA_DIR = HERE / "data" / "calibration"
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
GRADES_PATH = DATA_DIR / "grades.json"
RESULTS_DIR = HERE / "results"
JUDGE_CACHE_DIR = HERE / "cache" / "judge"
PAGE_PATH = HERE / "calibration_page.html"
HOST = "127.0.0.1"


def cohen_kappa(a: list[bool], b: list[bool]) -> float | None:
    """Cohen's kappa of two yes/no raters; None for empty or unequal lists, or when expected agreement is 1."""
    n = len(a)
    if n == 0 or n != len(b):
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    if pe >= 1:
        return None
    return (po - pe) / (1 - pe)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# --- export -----------------------------------------------------------------------

def export(n: int = 20) -> list[Path]:
    """Copy up to `n` transcripts, round-robin over (persona, scenario) groups, redacted, verdict dropped."""
    groups: dict[tuple, list[Path]] = {}
    for p in sorted(Path(SOURCE_DIR).glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        groups.setdefault((d.get("persona"), d.get("scenario")), []).append(p)
    order: list[Path] = []
    queues = [groups[k] for k in sorted(groups, key=str)]
    while any(queues):
        for q in queues:
            if q:
                order.append(q.pop(0))
    chosen = order[:n]
    out_dir = Path(TRANSCRIPTS_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for p in chosen:
        d = json.loads(p.read_text(encoding="utf-8"))
        d.pop("verdict", None)
        d["rubric_version"] = RUBRIC_VERSION
        dest = out_dir / p.name
        _write_atomic(dest, json.dumps(redact_obj(d), indent=2, ensure_ascii=False) + "\n")
        written.append(dest)
    print(f"exported {len(written)} transcripts to {out_dir}")
    return written


def _load_transcripts() -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(Path(TRANSCRIPTS_DIR).glob("*.json"))}


def _load_grades() -> dict:
    p = Path(GRADES_PATH)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _rubric_items() -> list[dict]:
    items = []
    for block in RUBRIC.split("\n\n"):
        name, _, text = block.partition(":")
        if name in CRITERIA:
            items.append({"id": name, "text": " ".join(text.split())})
    return items


# --- report -----------------------------------------------------------------------

def report() -> dict:
    """Kappa and agreement per criterion between the owner's grades and the judge's cached verdicts."""
    transcripts, grades = _load_transcripts(), _load_grades()
    graded = [t for t in sorted(grades) if t in transcripts]
    verdicts: dict[str, dict] = {}
    unjudged: list[str] = []
    with tempfile.TemporaryDirectory() as empty, llm_mode("replay", Path(empty)):  # a miss can never reach a model
        for tid in graded:
            v = judge_mod.judge(transcripts[tid]["transcript"], cache_dir=JUDGE_CACHE_DIR)
            if "error" in v:
                unjudged.append(tid)
            else:
                verdicts[tid] = v
    crit: dict[str, dict] = {}
    for c in CRITERIA:
        ids = [t for t in graded if t in verdicts]
        mine = [bool(grades[t][c]) for t in ids]
        theirs = [bool(verdicts[t][c]) for t in ids]
        crit[c] = {"n": len(ids), "kappa": cohen_kappa(mine, theirs),
                   "agreement": (sum(x == y for x, y in zip(mine, theirs)) / len(ids)) if ids else None}
    # A grade saved from the review page has no `grader`: it is the owner's. Grades written by a model carry one.
    graders: dict[str, int] = {}
    for t in graded:
        name = str(grades[t].get("grader") or "owner")
        graders[name] = graders.get(name, 0) + 1
    out = {"graded": len(graded), "judged": len(verdicts), "unjudged": unjudged, "rubric_version": RUBRIC_VERSION,
           "graders": graders, "criteria": crit}
    lines = ["# Judge calibration", "", f"Rubric version {RUBRIC_VERSION}. Verdicts are a single judge sample.", ""]
    if not graded:
        lines.append(f"Status: no grades yet. Grade the {len(transcripts)} exported transcripts with "
                     "`python -m backend.tutor.eval.calibration serve`.")
    else:
        lines += [f"{len(graded)} transcripts graded, {len(verdicts)} with a cached judge verdict.",
                  "Graded by: " + ", ".join(f"{g} ({n})" for g, n in sorted(graders.items())) + "."]
        if set(graders) != {"owner"}:
            lines.append("These grades are not all by a human: where a model graded, the kappas measure how far two "
                         "models agree, not how far the judge agrees with a person.")
        lines += ["", "| criterion | n | agreement | kappa |", "|---|---|---|---|"]
        for c, m in crit.items():
            ag = "n/a" if m["agreement"] is None else f"{m['agreement']:.0%}"
            k = "n/a" if m["kappa"] is None else f"{m['kappa']:.2f}"
            lines.append(f"| {c} | {m['n']} | {ag} | {k} |")
        lines += ["", "kappa is n/a only when expected agreement is 1: both raters gave the same single answer on "
                  "every transcript. When one rater gave the same answer on every transcript and the other did "
                  "not, kappa is 0.00 whatever the agreement.",
                  "A kappa from a rater who never varied is uninformative: read that criterion's agreement instead.",
                  ""]
        if unjudged:
            lines.append("Not judged (no cached verdict): " + ", ".join(unjudged))
    _write_atomic(Path(RESULTS_DIR) / "calibration_latest.md", "\n".join(lines) + "\n")
    return out


# --- server -----------------------------------------------------------------------

def _transcript_entry(tid: str, doc: dict) -> dict:
    return {"id": tid, "persona": doc.get("persona"), "scenario": doc.get("scenario"),
            "text": judge_mod.render(doc["transcript"], tutor_cards=True)}  # the judge's view


class Handler(BaseHTTPRequestHandler):
    server_version = "calibration"

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "bad host"})
        path = self.path.split("?")[0]
        if path == "/":
            return self._send(200, PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/transcripts":
            return self._json(200, [_transcript_entry(t, d) for t, d in _load_transcripts().items()])
        if path == "/api/rubric":
            return self._json(200, _rubric_items())
        if path == "/api/grades":
            return self._json(200, _load_grades())
        self._json(404, {"error": "not found"})

    def do_PUT(self):
        if not self._host_ok():
            return self._json(403, {"error": "bad host"})
        prefix = "/api/grades/"
        if not self.path.startswith(prefix):
            return self._json(404, {"error": "not found"})
        tid = self.path[len(prefix):]
        if tid not in _load_transcripts():
            return self._json(400, {"error": "unknown transcript"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "invalid json"})
        if not isinstance(body, dict) or any(not isinstance(body.get(c), bool) for c in CRITERIA):
            return self._json(400, {"error": "every criterion needs a boolean"})
        grade = {c: body[c] for c in CRITERIA}
        if body.get("note") is not None:
            if not isinstance(body["note"], str):
                return self._json(400, {"error": "note must be text"})
            grade["note"] = body["note"]
        with self.server.write_lock:
            grades = _load_grades()
            grades[tid] = grade
            _write_atomic(Path(GRADES_PATH), json.dumps(grades, indent=2, ensure_ascii=False) + "\n")
        self._json(200, grade)


def make_server(port: int = 8770) -> ThreadingHTTPServer:
    import threading
    srv = ThreadingHTTPServer((HOST, port), Handler)
    srv.write_lock = threading.Lock()
    return srv


def serve(port: int = 8770) -> None:
    srv = make_server(port)
    print(f"calibration page on http://{HOST}:{srv.server_address[1]}/ (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="calibration")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--n", type=int, default=20)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8770)
    sub.add_parser("report")
    a = p.parse_args(argv)
    if a.cmd == "export":
        export(a.n)
    elif a.cmd == "serve":
        serve(a.port)
    else:
        print(json.dumps(report(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
