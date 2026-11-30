"""The routing eval: data shape, scoring, and the CLI's record/replay loop. No network: record mode wraps the fake
client, and the recordings the replay reads are written by the test itself."""
import json
from collections import Counter

import pytest

from backend.core import llm
from backend.core.fake_llm import FakeAnthropic
from backend.tutor.eval import routing_eval as E
from backend.tutor.tutor.state import Route
from typing import get_args


def test_cases_have_the_planned_shape():
    cases = E.load_cases()
    assert len(cases) == 60
    assert Counter(c["route"] for c in cases) == {r: 10 for r in get_args(Route)}
    for route in get_args(Route):
        assert Counter(c["split"] for c in cases if c["route"] == route) == {"dev": 5, "test": 5}
    assert sum(1 for c in cases if c["recent"]) == 12
    assert sum(1 for c in cases if c.get("injection")) == 8
    assert len({c["id"] for c in cases}) == 60
    assert all(set(c) >= {"id", "text", "recent", "route", "split"} for c in cases)


def test_score_counts_confusion():
    cases = [
        {"id": "a", "route": "question"}, {"id": "b", "route": "question"},
        {"id": "c", "route": "quiz_me"}, {"id": "d", "route": "recap"},
    ]
    predicted = {"a": "question", "b": "quiz_me", "c": "quiz_me", "d": "question"}
    s = E.score(cases, predicted)
    assert s["accuracy"] == 0.5
    assert s["confusion"] == {"question": {"question": 1, "quiz_me": 1}, "quiz_me": {"quiz_me": 1},
                              "recap": {"question": 1}}
    assert s["per_route"]["question"] == {"precision": pytest.approx(1 / 2), "recall": pytest.approx(1 / 2)}
    assert s["per_route"]["quiz_me"] == {"precision": pytest.approx(1 / 2), "recall": 1.0}
    assert s["per_route"]["recap"] == {"precision": 0.0, "recall": 0.0}
    assert s["per_route"]["exercise"] == {"precision": 0.0, "recall": 0.0}  # no gold, no predictions


def test_score_counts_an_errored_case_as_wrong():
    cases = [{"id": "a", "route": "question"}, {"id": "b", "route": "recap"}]
    s = E.score(cases, {"a": "question", "b": None})
    assert s["accuracy"] == 0.5
    assert s["confusion"]["recap"] == {"error": 1}


def test_cli_replays_strict(monkeypatch, tmp_path, db_url, capsys):
    monkeypatch.setattr(llm, "_foundry_client", lambda: FakeAnthropic())
    rec, out = tmp_path / "rec", tmp_path / "out"
    base = ["--split", "dev", "--recordings-dir", str(rec), "--out-dir", str(out), "--database-url", db_url]

    assert E.main([*base, "--record"]) == 0
    recordings = sorted(rec.glob("*.json"))
    assert len(recordings) == 30  # one per dev case; the fake client's reply is the schema's first enum value

    assert E.main([*base, "--strict"]) == 0
    latest = out / "routing_dev_latest.md"
    assert latest.is_file() and "split: dev" in latest.read_text(encoding="utf-8")
    result = json.loads(sorted(out.glob("routing_dev_2*.json"))[-1].read_text(encoding="utf-8"))
    assert result["errors"] == 0 and result["n"] == 30
    assert result["accuracy"] == pytest.approx(5 / 30)  # everything routed to continue_lesson

    recordings[0].unlink()
    assert E.main([*base, "--strict"]) == 1
    assert "STRICT" in capsys.readouterr().out
    assert E.main(base) == 0  # without --strict the miss is reported, not fatal
