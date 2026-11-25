"""Learning notes as an Obsidian-friendly folder: a hub, one note per skill and one per curated session.

Layout under `<root>/<safe slug>/` (wikilinks resolve by file name, so every note name is unique in the folder):
`<Roadmap title>.md`, `skills/<Skill title>.md`, `sessions/<YYYY-MM-DD> <Session title>.md` and the manifest
`.roadmap-tutor.json` listing the files this exporter wrote.

The folder may be the learner's own vault, so the writer is conservative: it removes only files its manifest lists,
never overwrites a file that is not in the manifest (the new file is skipped and counted), and never leaves
`<root>/<safe slug>/`. A missing or corrupt manifest counts as empty. Notes hold learning progress only: no learner
facts and no raw messages; every database string goes through `redact`.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import tempfile
import threading
import unicodedata
import zipfile
from datetime import timezone
from itertools import chain
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo

from sqlalchemy import select

from backend.core.redact import redact
from backend.tutor.db import session_scope
from backend.tutor.learner import store
from backend.tutor.models import Resource, TutorSession
from backend.tutor.repo import get_roadmap_by_slug
from backend.tutor.tutor import planner

log = logging.getLogger(__name__)

MANIFEST = ".roadmap-tutor.json"
MAX_NAME = 80
_UNSAFE = re.compile(r'[/\\:*?"<>|#^\[\]\x00-\x1f\x7f]')
_DIRS = ("skills", "sessions")


def safe_name(text: str) -> str:
    """A file-name stem safe on every platform and as a wikilink target (NFC, <= 80 characters)."""
    name = unicodedata.normalize("NFC", text or "")
    name = " ".join(_UNSAFE.sub(" ", name).split()).strip(". ")
    return name[:MAX_NAME].strip(". ") or "untitled"


def _unique(base: str, taken: set[str], suffixes) -> str:
    """`base`, or the first `base + suffix` (from the endless `suffixes`) not yet `taken`, compared case-folded."""
    name = base
    for suffix in suffixes:
        if name.casefold() not in taken:
            break
        name = f"{base}{suffix}"
    taken.add(name.casefold())
    return name


def _counter():
    n = 2
    while True:
        yield f" ({n})"
        n += 1


def _s(value) -> str:
    return redact(str(value or ""))


def _q(value) -> str:
    """A frontmatter scalar: a JSON string is a valid YAML double-quoted scalar."""
    return json.dumps(value, ensure_ascii=False)


def _pct(value) -> str:
    return f"{round(float(value) * 100)}%"


def _link(stem: str) -> str:
    return f"[[{stem}]]"


def _frontmatter(fields: list[tuple[str, object]]) -> str:
    lines = ["---"]
    for key, value in fields:
        if isinstance(value, list):
            lines.append(f"{key}:" if value else f"{key}: []")
            lines += [f"  - {_q(v)}" for v in value]
        else:
            lines.append(f"{key}: {_q(value)}")
    return "\n".join([*lines, "---"]) + "\n"


def _md_url(url: str) -> str | None:
    if not re.match(r"https?://", url or "", re.I):
        return None
    return url.strip().replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _zone(name: str) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(name)
    except Exception:  # an unknown zone name must not stop the export
        return timezone.utc


def _load(engine, slug: str) -> dict:
    with session_scope(engine) as s:
        rm = get_roadmap_by_slug(s, slug)
        if rm is None:
            raise LookupError(f"No roadmap '{slug}'")
        if not (rm.spec or {}).get("stages"):
            raise ValueError(f"Roadmap '{slug}' has no approved spec")
        sessions = [{"title": t.title, "summary": t.summary, "started_at": t.started_at, "skills": list(t.skills or []),
                     "changes": list(t.mastery_changes or [])}
                    for t in s.scalars(select(TutorSession).where(
                        TutorSession.roadmap_id == rm.id, TutorSession.status == "ended",
                        TutorSession.curated_at.is_not(None)).order_by(TutorSession.started_at, TutorSession.id))]
        resources = [{"title": r.title, "url": r.url, "skill_ids": list(r.skill_ids or [])}
                     for r in s.scalars(select(Resource).where(Resource.roadmap_id == rm.id, Resource.status == "done")
                                        .order_by(Resource.key))]
        data = {"title": rm.title, "spec": rm.spec, "sessions": sessions, "resources": resources}
    data["progress"] = {e["skill_id"]: e for e in store.get_progress(engine, slug)}
    data["timezone"] = planner.get_study_settings(engine, slug)["timezone"]
    return data


def render_notes(engine, slug: str) -> dict[str, str]:
    """Relative POSIX path -> note content, rooted at the slug folder. Only ended and curated sessions appear."""
    d = _load(engine, slug)
    spec, progress = d["spec"], d["progress"]
    skills = store.skills(spec)
    by_id = {sk["id"]: sk for sk in skills}
    hub = safe_name(_s(d["title"]))
    taken = {hub.casefold()}

    stem: dict[str, str] = {}
    for sk in skills:
        stem[sk["id"]] = _unique(safe_name(_s(sk["title"])), taken, chain([f" ({safe_name(sk['id'])})"], _counter()))
    zone = _zone(d["timezone"])
    sessions = []  # (stem, session, date), oldest first
    for t in d["sessions"]:
        date = t["started_at"].astimezone(zone).strftime("%Y-%m-%d")
        base = f"{date} {safe_name(_s(t['title']) or 'Session')}"[:MAX_NAME].strip(". ")
        sessions.append((_unique(base, taken, _counter()), t, date))

    files: dict[str, str] = {}
    unlocks: dict[str, list[str]] = {}
    for sk in skills:
        for p in sk.get("prerequisites") or []:
            if p in by_id:
                unlocks.setdefault(p, []).append(sk["id"])

    # sessions
    for name, t, date in sessions:
        known = [i for i in t["skills"] if i in by_id]
        changes = {c.get("skill_id"): c for c in t["changes"] if isinstance(c, dict)}
        title = _s(t["title"]) or "Session"
        out = [_frontmatter([("title", title), ("date", date), ("roadmap", _link(hub)),
                             ("skills", [_link(stem[i]) for i in known])]),
               f"\n# {title}\n\nRoadmap: {_link(hub)}\n\n## Summary\n\n{_s(t['summary']).strip() or 'No summary.'}\n"]
        if known:
            out.append("\n## Skills\n")
            for i in known:
                c = changes.get(i) or {}
                moved = ""
                if c.get("before") is not None and c.get("after") is not None:
                    moved = f": {_pct(c['before'])} → {_pct(c['after'])}"
                out.append(f"- {_link(stem[i])}{moved}\n")
        files[f"sessions/{name}.md"] = "".join(out)

    # skills
    for sk in skills:
        i, entry = sk["id"], progress.get(sk["id"]) or {}
        title = _s(sk["title"])
        mine = [(n, d_) for n, t, d_ in reversed(sessions) if i in t["skills"]]  # newest first
        out = [_frontmatter([("title", title), ("roadmap", _link(hub)), ("mastery", _pct(entry.get("mastery") or 0))]),
               f"\n# {title}\n\nRoadmap: {_link(hub)} · Mastery: {_pct(entry.get('mastery') or 0)}\n"]

        def section(heading: str, lines: list[str]) -> None:
            if lines:
                out.append(f"\n## {heading}\n" + "".join(f"- {line}\n" for line in lines))

        section("Objectives", [_s(o) for o in sk.get("objectives") or []])
        section("Prerequisites", [_link(stem[p]) for p in sk.get("prerequisites") or [] if p in by_id])
        section("Unlocks", [_link(stem[u]) for u in unlocks.get(i, [])])
        section("Weak spots", [_s(w) for w in entry.get("weak_spots") or []])
        section("Sessions", [_link(n) for n, _ in mine])
        links = []
        for r in d["resources"]:
            if i in r["skill_ids"]:
                label = " ".join(re.sub(r"[\[\]]", " ", _s(r["title"])).split()) or "Resource"
                url = _md_url(_s(r["url"]))
                links.append(f"[{label}]({url})" if url else label)
        section("Resources", links)
        files[f"skills/{stem[i]}.md"] = "".join(out)

    # hub
    out = [_frontmatter([("title", _s(d["title"])), ("type", "roadmap")]), f"\n# {_s(d['title'])}\n"]
    for stage in spec["stages"]:
        out.append(f"\n## {_s(stage.get('title'))}\n")
        for sk in stage.get("skills", []):
            out.append(f"- {_link(stem[sk['id']])}: {_pct((progress.get(sk['id']) or {}).get('mastery') or 0)}\n")
    if sessions:
        out.append("\n## Sessions\n" + "".join(f"- {_link(n)}\n" for n, _, _ in reversed(sessions)))
    files[f"{hub}.md"] = "".join(out)
    return files


# -- writing ----------------------------------------------------------------------------------------------
def _owned(manifest: Path) -> set[str]:
    """The relative paths the manifest lists; anything unreadable, malformed or not a plain `.md` path inside the
    folder is ignored, so a corrupt manifest means "we own nothing"."""
    try:
        listed = json.loads(manifest.read_text(encoding="utf-8")).get("files")
    except (OSError, ValueError, AttributeError):
        return set()
    if not isinstance(listed, list):
        return set()
    out = set()
    for rel in listed:
        p = PurePosixPath(rel) if isinstance(rel, str) else None
        if p and not p.is_absolute() and p.suffix == ".md" and ".." not in p.parts and len(p.parts) <= 2:
            out.add(str(p))
    return out


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _inside(folder: Path, target: Path) -> bool:
    return target.resolve().is_relative_to(folder)


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _folder_lock(base: Path) -> threading.Lock:
    """One lock per resolved folder: the curator job and the routes of this process never sync a folder at once."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(base), threading.Lock())


def _present(target: Path) -> bool:
    """Something answers to this path (on a case-insensitive file system, to any spelling of it)."""
    return target.exists() or target.is_symlink()


def _exact(target: Path) -> bool:
    """The directory lists this exact name. On a case-insensitive file system `pods.md` answers to `Pods.md`, but
    it is the learner's file, not ours: only an exact match may be overwritten or removed."""
    try:
        return target.name in os.listdir(target.parent)
    except OSError:
        return False


def _save_manifest(manifest: Path, names) -> None:
    body = json.dumps({"files": sorted(names)}, indent=2) + "\n"
    try:
        if manifest.read_text(encoding="utf-8") == body:
            return
    except (OSError, ValueError):
        pass
    _atomic_write(manifest, body)


def write_notes(root: Path, slug: str, files: dict[str, str]) -> dict:
    """Sync `files` into `<root>/<safe slug>/`. Returns `{"dir", "written", "removed", "skipped"}`: files created or
    changed, stale files removed (only ones the previous manifest lists) and files left alone because a file that
    is not ours already has that name (a name that differs only in case counts as not ours). Raises OSError when
    the folder cannot be written.

    Claim before writing: the manifest is first saved as `old + planned`, so a failure or a crash half way leaves
    every file this run may have written claimed (the next sync updates or removes them); the final manifest is
    exactly the files now owned. A claimed file missing on disk is simply rewritten. Syncs of one folder are
    serialised by a per-folder lock."""
    root = Path(root)
    folder = root / safe_name(slug)
    root.mkdir(parents=True, exist_ok=True)
    base = folder.resolve()
    if not base.is_relative_to(root.resolve()):
        raise OSError("the notes folder resolves outside the export folder")
    with _folder_lock(base):
        folder.mkdir(exist_ok=True)
        manifest = folder / MANIFEST
        old = _owned(manifest)
        mine: dict[str, Path] = {}
        skipped = 0
        for rel in files:
            target = folder / rel
            if not _inside(base, target):
                raise OSError(f"refusing to write outside the notes folder: {rel}")
            if _present(target) and not (rel in old and _exact(target)):
                skipped += 1  # not ours (or only spelled like ours): never overwritten, never claimed
                continue
            mine[rel] = target
        _save_manifest(manifest, old | mine.keys())
        written = 0
        for rel, target in mine.items():
            try:
                same = target.read_text(encoding="utf-8") == files[rel]
            except (OSError, ValueError):
                same = False
            if not same:
                _atomic_write(target, files[rel])
                written += 1
        removed = 0
        for rel in sorted(old - mine.keys()):
            target = folder / rel
            if _inside(base, target.parent) and _present(target) and _exact(target):
                target.unlink()
                removed += 1
        for name in _DIRS:  # empty leftovers only; rmdir refuses a directory that still holds anything
            try:
                (folder / name).rmdir()
            except OSError:
                pass
        _save_manifest(manifest, mine.keys())
    return {"dir": str(folder), "written": written, "removed": removed, "skipped": skipped}


def export_roadmap(engine, settings, slug: str) -> dict | None:
    """Render and write the roadmap's notes; None when `settings.notes_export` is off."""
    if not settings.notes_export:
        return None
    return write_notes(settings.notes_dir, slug, render_notes(engine, slug))


def export_quietly(engine, settings, slug: str) -> None:
    """`export_roadmap` for callers that must never fail because of it: only the folder and the exception type are
    logged (an exception message can carry content)."""
    try:
        export_roadmap(engine, settings, slug)
    except Exception as exc:
        log.warning("notes export failed (%s): %s", settings.notes_dir, type(exc).__name__)


def zip_notes(slug: str, files: dict[str, str]) -> bytes:
    """The notes as a zip under `<safe slug>/`, without the manifest."""
    folder = safe_name(slug)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, content in sorted(files.items()):
            z.writestr(f"{folder}/{rel}", content)
    return buf.getvalue()
