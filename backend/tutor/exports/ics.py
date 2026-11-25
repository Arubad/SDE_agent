"""The active study plan as an RFC 5545 calendar. A pure renderer: events are written in UTC, converted from the
learner's local wall-clock study time, so no VTIMEZONE block is needed and daylight saving is right per date."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from backend.core.redact import redact

CRLF = "\r\n"
MAX_OCTETS = 75
PRODID = "-//Roadmap Tutor//Study plan//EN"


def escape(text: str) -> str:
    """RFC 5545 TEXT escaping: backslash first, then `;`, `,` and newlines."""
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n"))


def fold(line: str) -> str:
    """Break `line` into physical lines of at most 75 octets, only at UTF-8 character boundaries. A continuation
    line starts with one space, which counts toward its 75."""
    out, current, size, limit = [], [], 0, MAX_OCTETS
    for ch in line:
        n = len(ch.encode())
        if size + n > limit:
            out.append("".join(current))
            current, size, limit = [], 1, MAX_OCTETS  # the leading space of the continuation line
        current.append(ch)
        size += n
    out.append("".join(current))
    return (CRLF + " ").join(out)


def _text(value: str) -> str:
    return escape(redact(value))


def _utc(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def plan_calendar(*, roadmap_id: str, roadmap_title: str, plan: dict, version: int, titles: dict[str, str],
                  settings: dict, now: datetime) -> str:
    """The calendar text (CRLF line ends) for `plan`'s sessions. `titles` maps skill id to title (an unknown id is
    shown as itself); `settings` gives `study_time` ("HH:MM") and `timezone` (IANA). UIDs are stable across plan
    versions, with SEQUENCE = `version`, so a re-import updates events in place."""
    zone = ZoneInfo(settings["timezone"])
    hour, minute = (int(p) for p in settings["study_time"].split(":"))
    sessions = plan["sessions"]
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             f"X-WR-CALNAME:{_text(f'{roadmap_title} study plan')}"]
    for i, session in enumerate(sessions):
        day = datetime.strptime(session["date"], "%Y-%m-%d")
        start = day.replace(hour=hour, minute=minute, tzinfo=zone)
        end = start.astimezone(timezone.utc) + timedelta(minutes=session["minutes"])
        names = ", ".join(titles.get(sid, sid) for sid in session["skills"])
        lines += ["BEGIN:VEVENT",
                  f"UID:{roadmap_id}-{session['index']}@roadmap-tutor",
                  f"DTSTAMP:{_utc(now)}",
                  f"DTSTART:{_utc(start)}",
                  f"DTEND:{_utc(end)}",
                  f"SEQUENCE:{version}",
                  f"SUMMARY:{_text(f'Study: {names}')}",
                  f"DESCRIPTION:{_text(f'Roadmap: {roadmap_title}')}\\n{_text(f'Session {i + 1} of {len(sessions)}')}"
                  f"\\n{_text(f'Skills: {names}')}",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + CRLF for line in lines)
