"""The .ics study-plan export: the pure renderer, and its download route."""
from datetime import datetime, timezone

from backend.tutor.exports import ics
from backend.tutor.tests.test_tutor_api import _roadmap, _sse, _start, _turn, client, _clean  # noqa: F401 (fixtures)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
PLAN = {"sessions": [{"index": 0, "date": "2026-11-26", "skills": ["pods"], "minutes": 45},
                     {"index": 1, "date": "2026-11-27", "skills": ["pods", "svc"], "minutes": 60}]}
SET = {"study_time": "19:00", "timezone": "Asia/Kolkata"}


def _cal(**kw):
    args = dict(roadmap_id="r1", roadmap_title="Kubernetes", plan=PLAN, version=3,
                titles={"pods": "Pods", "svc": "Services"}, settings=SET, now=NOW)
    return ics.plan_calendar(**{**args, **kw})


def test_calendar_shape():
    text = _cal()
    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Roadmap Tutor//Study plan//EN\r\n")
    assert text.endswith("END:VCALENDAR\r\n") and "\n" not in text.replace("\r\n", "")
    assert "CALSCALE:GREGORIAN" in text and "METHOD:PUBLISH" in text
    assert text.count("BEGIN:VEVENT") == 2
    assert "UID:r1-0@roadmap-tutor" in text and "UID:r1-1@roadmap-tutor" in text and "SEQUENCE:3" in text
    assert "DTSTART:20261126T133000Z" in text and "DTEND:20261126T141500Z" in text  # 19:00 IST, 45 min
    assert "SUMMARY:Study: Pods\\, Services" in text and "DTSTAMP:20261125T120000Z" in text
    assert "X-WR-CALNAME:Kubernetes study plan" in text
    assert "DESCRIPTION:Roadmap: Kubernetes\\nSession 2 of 2\\nSkills: Pods\\, Services" in text


def test_unknown_skill_id_falls_back_to_the_id():
    assert "SUMMARY:Study: pods\\, Services" in _cal(titles={"svc": "Services"})


def test_dst_keeps_wall_clock():
    plan = {"sessions": [{"index": 0, "date": "2026-03-07", "skills": ["pods"], "minutes": 30},
                         {"index": 1, "date": "2026-03-09", "skills": ["pods"], "minutes": 30}]}
    text = _cal(plan=plan, titles={"pods": "Pods"}, settings={"study_time": "19:00", "timezone": "America/New_York"})
    assert "DTSTART:20260308T000000Z" in text and "DTSTART:20260309T230000Z" in text


def test_escape_and_fold_utf8():
    assert ics.escape("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    line = "SUMMARY:" + "Kubernetes — Pods, Services; Ingress " * 4
    folded = ics.fold(line)
    parts = folded.split("\r\n ")
    assert len(parts) > 1 and all(len(p.encode()) <= 75 for p in parts)
    assert "".join(parts) == line  # no character split or lost
    assert ics.fold("short") == "short"


def test_long_lines_are_folded_in_the_calendar():
    text = _cal(roadmap_title="Kubernetes — " * 20)
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))


def test_redacts_titles():
    text = _cal(roadmap_title="ask me@example.com", titles={"pods": "mail me@example.com", "svc": "S"})
    assert "me@example.com" not in text


def test_plan_ics_route(client, engine):
    _roadmap(engine)
    assert client.get("/api/roadmaps/rm/plan.ics").status_code == 404  # no active plan yet
    assert client.get("/api/roadmaps/rm/plan.ics").json() == {
        "error": "No active study plan yet. Start a tutor session to make one."}
    sid = _start(client)
    _sse(_turn(client, sid, {"action": "plan"}))
    r = client.get("/api/roadmaps/rm/plan.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    assert r.headers["content-disposition"] == 'attachment; filename="rm-study-plan.ics"'
    assert r.text.startswith("BEGIN:VCALENDAR\r\n") and "BEGIN:VEVENT" in r.text and "SUMMARY:Study: " in r.text
    assert client.get("/api/roadmaps/nope/plan.ics").json() == {"error": "No roadmap 'nope'"}
