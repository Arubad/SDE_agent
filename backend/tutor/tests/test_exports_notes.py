"""Session notes: rendering, the manifest-guarded folder sync, the zip and the routes."""
import io
import json
import os
import re
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import PurePosixPath

import pytest
from sqlalchemy import text

from backend.tutor.api import create_app
from backend.tutor.db import session_scope
from backend.tutor.exports import notes
from backend.tutor.models import Resource, SkillProgress, StudySettings, TutorSession
from backend.tutor.repo import create_roadmap
from backend.tutor.settings import Settings
from backend.tutor.tests.clients import local_client

FACT_TEXT = "I am afraid of YAML"
STARTED = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def _spec(titles=("Pods", "Services")):
    def sk(i, title, pre=()):
        return {"id": i, "title": title, "objectives": [f"know {title}"], "prerequisites": list(pre)}

    return {"title": "Kubernetes", "goals": [], "weekly_hours": 3, "stages": [
        {"id": "s1", "title": "Core", "timeframe": None, "summary": "", "resources": [], "practice_goals": [],
         "skills": [sk("pods", titles[0]), sk("svc", titles[1], ["pods"])]}]}


def _seed(engine, slug="k8s", spec=None, title="Kubernetes") -> uuid.UUID:
    with session_scope(engine) as s:
        rm = create_roadmap(s, slug=slug, title=title, source_text="x")
        rm.spec, rm.status = spec or _spec(), "ready"
        s.flush()
        return rm.id


def _session(engine, rm, *, title="Pods basics", summary="We covered pods.", status="ended", curated=True,
             started=STARTED, skills=("pods",), changes=({"skill_id": "pods", "before": 0.0, "after": 0.5},)):
    with session_scope(engine) as s:
        row = TutorSession(roadmap_id=rm, mode="tutor", status=status, started_at=started, title=title,
                           summary=summary, skills=list(skills), mastery_changes=list(changes),
                           curated_at=datetime.now(timezone.utc) if curated else None,
                           ended_at=started if status == "ended" else None)
        s.add(row)
        s.flush()
        return str(row.id)


@pytest.fixture(autouse=True)
def _clean(engine):
    def wipe():  # also after the test: other modules count ended sessions and facts
        with session_scope(engine) as s:
            s.execute(text("DELETE FROM roadmaps"))
            s.execute(text("DELETE FROM learner_facts"))

    wipe()
    yield
    wipe()


@pytest.fixture
def curated(engine):
    rm = _seed(engine)
    _session(engine, rm)
    with session_scope(engine) as s:
        s.add(SkillProgress(roadmap_id=rm, skill_id="pods", mastery=0.5, weak_spots=["probes"]))
        s.add(Resource(roadmap_id=rm, key="r1", stage_id="s1", skill_ids=["pods"], title="Pods [intro]",
                       kind="doc", url="https://example.com/a (b)", status="done"))
        s.add(Resource(roadmap_id=rm, key="r2", stage_id="s1", skill_ids=["pods"], title="Pending one",
                       kind="doc", url="https://example.com/p", status="pending"))
    return rm


# --- names and rendering --------------------------------------------------------------------------------

def test_safe_name():
    assert notes.safe_name("CI/CD: Pipelines") == "CI CD Pipelines"
    assert notes.safe_name("[Advanced] C#") == "Advanced C"
    assert notes.safe_name("..") == "untitled" and notes.safe_name("") == "untitled"
    assert len(notes.safe_name("x" * 300)) == 80
    assert notes.safe_name("é") == "é"  # NFC
    assert notes.safe_name("a\x00b\nc") == "a b c"


def test_names_are_capped_in_bytes_too_and_cut_on_a_character():
    name = notes.safe_name("😀" * 70)  # 70 characters but 280 bytes
    assert len(name.encode()) <= 200 and set(name) == {"😀"} and name.encode().decode() == name
    assert notes.safe_name("é" * 150).encode().decode() and len(notes.safe_name("é" * 150).encode()) <= 200


def test_emoji_titles_stay_under_the_file_name_limit(tmp_path, engine):
    rm = _seed(engine, spec=_spec(("😀" * 90, "😀" * 90)))
    for hour in range(3):
        _session(engine, rm, title="🎉" * 90, started=STARTED.replace(hour=hour), skills=("pods", "svc"), changes=())
    files = notes.render_notes(engine, "k8s")
    assert all(len(PurePosixPath(p).name.encode()) <= 240 for p in files), [len(p.encode()) for p in files]
    assert len({p.casefold() for p in files}) == len(files)
    notes.write_notes(tmp_path, "k8s", files)  # a name over the OS limit would raise OSError


def test_render_session_and_skill_notes(engine, curated):
    files = notes.render_notes(engine, "k8s")
    assert set(files) == {"Kubernetes.md", "sessions/2026-11-25 Pods basics.md", "skills/Pods.md",
                          "skills/Services.md"}
    assert "[[Pods]]" in files["Kubernetes.md"] and "## Core" in files["Kubernetes.md"]
    body = files["sessions/2026-11-25 Pods basics.md"]
    assert body.startswith('---\ntitle: "Pods basics"\n') and '"[[Pods]]"' in body
    assert "## Summary" in body and "[[Pods]]: 0% → 50%" in body and "[[Kubernetes]]" in body
    assert "## Prerequisites\n- [[Pods]]" in files["skills/Services.md"]
    pods = files["skills/Pods.md"]
    assert "## Unlocks\n- [[Services]]" in pods and "- [[2026-11-25 Pods basics]]" in pods
    assert "## Weak spots\n- probes" in pods and "Mastery: 50%" in pods
    assert "- [Pods intro](https://example.com/a%20%28b%29)" in pods and "Pending one" not in pods


def test_session_date_uses_the_study_timezone(engine, curated):
    with session_scope(engine) as s:
        s.add(StudySettings(roadmap_id=curated, timezone="Pacific/Auckland"))
        s.execute(text("UPDATE tutor_sessions SET started_at = '2026-11-25 23:30+00'"))
    assert "sessions/2026-11-26 Pods basics.md" in notes.render_notes(engine, "k8s")


def test_excludes_facts_raw_messages_and_unended(engine, curated):
    with session_scope(engine) as s:
        s.execute(text("INSERT INTO learner_facts (id, kind, text, embedding, embedder) "
                       "VALUES (gen_random_uuid(), 'fact', :t, '[0.1,0.2]', 'hash')"), {"t": FACT_TEXT})
    _session(engine, curated, title="ACTIVE-SESSION-TITLE", status="active", skills=(), changes=())
    _session(engine, curated, title="UNCURATED-TITLE", curated=False, skills=(), changes=())
    files = notes.render_notes(engine, "k8s")
    joined = "\n".join(files.values())
    assert FACT_TEXT not in joined and "ACTIVE-SESSION-TITLE" not in joined and "UNCURATED-TITLE" not in joined
    assert len([p for p in files if p.startswith("sessions/")]) == 1


def test_body_fields_cannot_inject_html_headings_or_wikilinks(engine):
    rm = _seed(engine, title="Hub <img src=x>", spec=_spec(("Pods <img src=https://t.example/p.png>",
                                                          "Services\n## Injected heading [[Injected]]")))
    _session(engine, rm, title="Sess <b>x</b>\n# Evil", summary="Line one <img src=y>\n\nline [[Two]]",
             skills=("pods", "svc"), changes=())
    with session_scope(engine) as s:
        s.add(SkillProgress(roadmap_id=rm, skill_id="pods", mastery=0.1, weak_spots=["probe\n## Sneaky <script>"]))
        s.add(Resource(roadmap_id=rm, key="r1", stage_id="s1", skill_ids=["pods"], title="R <img src=z>\n# T",
                       kind="doc", url="https://example.com/a", status="done"))
    files = notes.render_notes(engine, "k8s")
    for path, text_ in files.items():
        body = text_.split("\n---\n", 1)[1]  # the frontmatter is a quoted scalar and keeps the title as is
        assert "<img" not in body and "<b>" not in body and "<script" not in body, path
        assert "\n## Injected" not in body and "\n## Sneaky" not in body and "\n# Evil" not in body, path
        assert "[[Injected]]" not in body and "[[Two]]" not in body and "\n# T" not in body, path
    hub = files["Hub img src=x.md"]
    assert "# Hub &lt;img src=x&gt;" in hub and "## Core" in hub
    session = next(b for p, b in files.items() if p.startswith("sessions/"))
    assert "# Sess &lt;b&gt;x&lt;/b&gt; # Evil" in session  # one line, escaped
    assert "Line one &lt;img src=y&gt;\n\nline" in session  # the summary keeps its line breaks
    assert "\\[\\[Two\\]\\]" in session
    assert "\\[\\[Injected\\]\\]" in files["skills/Services Injected heading Injected.md"]


def test_redacts_every_database_string(engine):
    rm = _seed(engine, title="Notes for me@example.com")
    _session(engine, rm, title="mail jane.doe@example.com", summary="key sk-ant-abcdefgh12345678", changes=())
    joined = "\n".join(notes.render_notes(engine, "k8s").values())
    assert "example.com" not in joined and "sk-ant-abcdefgh" not in joined


def test_session_names_collide_with_counters_and_skills_with_ids(engine):
    rm = _seed(engine, spec=_spec(("CI/CD: Pipelines", "ci cd pipelines")))
    _session(engine, rm, title="Same", started=STARTED)
    _session(engine, rm, title="same", started=STARTED.replace(hour=13))
    _session(engine, rm, title=None, started=STARTED.replace(hour=14))
    files = notes.render_notes(engine, "k8s")
    assert {"skills/CI CD Pipelines.md", "skills/ci cd pipelines (svc).md"} <= set(files)
    assert {"sessions/2026-11-25 Same.md", "sessions/2026-11-25 same (2).md", "sessions/2026-11-25 Session.md"} \
        <= set(files)


def test_hostile_titles_stay_inside_and_links_resolve(tmp_path, engine):
    rm = _seed(engine, slug="evil-slug", spec=_spec(("../../etc", "[x]")), title="Kubernetes")
    _session(engine, rm, title="../../escape", skills=("pods", "svc"), changes=())
    out = notes.write_notes(tmp_path / "vault", "../evil", notes.render_notes(engine, "evil-slug"))
    vault = (tmp_path / "vault").resolve()
    written = list((tmp_path / "vault").rglob("*.md"))
    assert len(written) == 4 and out["written"] == 4
    assert all(p.resolve().is_relative_to(vault) for p in written)
    assert not (tmp_path / "evil").exists() and not (tmp_path / "etc.md").exists()
    names = {p.stem for p in written}
    for p in written:
        for link in re.findall(r"\[\[([^\]|]+)", p.read_text()):
            assert link in names


def test_a_skill_named_like_the_roadmap_does_not_hide_the_hub(engine):
    _seed(engine, spec=_spec(("Kubernetes", "Services")))
    files = notes.render_notes(engine, "k8s")
    assert "Kubernetes.md" in files and "skills/Kubernetes (pods).md" in files


def test_unknown_roadmap_and_missing_spec(engine):
    with pytest.raises(LookupError):
        notes.render_notes(engine, "nope")
    with session_scope(engine) as s:
        create_roadmap(s, slug="bare", title="Bare", source_text="x")
    with pytest.raises(notes.NoApprovedSpec):
        notes.render_notes(engine, "bare")


# --- the writer -------------------------------------------------------------------------------------------

FILES = {"Hub.md": "hub", "skills/A.md": "a", "sessions/2026-11-25 S.md": "s"}


def _manifest(folder):
    return json.loads((folder / ".roadmap-tutor.json").read_text())["files"]


def test_rebuild_keeps_foreign_files(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    mine = tmp_path / "k8s" / "sessions" / "my own note.md"
    mine.write_text("mine")
    v2 = {k: v for k, v in FILES.items() if not k.startswith("sessions/")}
    out = notes.write_notes(tmp_path, "k8s", v2)
    assert mine.read_text() == "mine" and out["removed"] == 1
    assert _manifest(tmp_path / "k8s") == sorted(v2)
    assert not (tmp_path / "k8s" / "sessions" / "2026-11-25 S.md").exists()


def test_empty_dirs_are_removed_but_never_a_dir_with_foreign_files(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub"})
    assert not (tmp_path / "k8s" / "skills").exists() and not (tmp_path / "k8s" / "sessions").exists()


def test_a_foreign_file_with_our_name_is_never_overwritten(tmp_path):
    folder = tmp_path / "k8s"
    (folder / "skills").mkdir(parents=True)
    (folder / "skills" / "A.md").write_text("the learner's own A")
    out = notes.write_notes(tmp_path, "k8s", FILES)
    assert (folder / "skills" / "A.md").read_text() == "the learner's own A"
    assert out["skipped"] == 1 and out["written"] == 2
    assert _manifest(folder) == ["Hub.md", "sessions/2026-11-25 S.md"]  # never claimed, so never removed later
    notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub"})
    assert (folder / "skills" / "A.md").read_text() == "the learner's own A"


def test_missing_or_corrupt_manifest_means_remove_nothing(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    folder = tmp_path / "k8s"
    for broken in ("{not json", '{"files": "x"}', '{"files": ["../../x.md", "/etc/passwd.md", 5]}'):
        (folder / ".roadmap-tutor.json").write_text(broken)
        out = notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub"})
        assert out["removed"] == 0 and (folder / "skills" / "A.md").exists()
    (folder / ".roadmap-tutor.json").unlink()
    assert notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub"})["removed"] == 0
    assert (folder / "skills" / "A.md").read_text() == "a"


def test_manifest_cannot_make_us_delete_outside_the_folder(tmp_path):
    victim = tmp_path / "victim.md"
    victim.write_text("keep")
    notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub"})
    (tmp_path / "k8s" / ".roadmap-tutor.json").write_text(json.dumps({"files": ["../victim.md", "Hub.md"]}))
    notes.write_notes(tmp_path, "k8s", {"Other.md": "o"})
    assert victim.read_text() == "keep"


def test_symlink_escape_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    folder = tmp_path / "root" / "k8s"
    folder.mkdir(parents=True)
    (folder / "skills").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        notes.write_notes(tmp_path / "root", "k8s", {"skills/A.md": "a"})
    assert list(outside.iterdir()) == []


def test_unchanged_files_are_not_rewritten_and_writes_are_atomic(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    target = tmp_path / "k8s" / "Hub.md"
    before = os.stat(target).st_ino
    out = notes.write_notes(tmp_path, "k8s", FILES)
    assert out["written"] == 0 and os.stat(target).st_ino == before
    assert notes.write_notes(tmp_path, "k8s", {**FILES, "Hub.md": "new"})["written"] == 1
    assert target.read_text() == "new"
    assert not [p for p in (tmp_path / "k8s").rglob("*") if p.name.startswith(".tmp-")]


def test_failed_write_leaves_no_temp_file_and_keeps_the_old_content(tmp_path, monkeypatch):
    notes.write_notes(tmp_path, "k8s", FILES)

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(notes.os, "replace", boom)
    with pytest.raises(OSError):
        notes.write_notes(tmp_path, "k8s", {**FILES, "Hub.md": "new"})
    assert (tmp_path / "k8s" / "Hub.md").read_text() == "hub"
    assert not [p for p in (tmp_path / "k8s").rglob("*") if p.name.startswith(".tmp-")]


def test_a_failure_mid_sync_keeps_every_written_file_claimed(tmp_path, monkeypatch):
    real = notes._atomic_write

    def flaky(target, content):
        if target.name == "B.md":
            raise OSError("disk full")
        real(target, content)

    monkeypatch.setattr(notes, "_atomic_write", flaky)
    with pytest.raises(OSError):
        notes.write_notes(tmp_path, "k8s", {"A.md": "a1", "B.md": "b1"})
    folder = tmp_path / "k8s"
    assert (folder / "A.md").read_text() == "a1" and {"A.md", "B.md"} <= set(_manifest(folder))
    monkeypatch.setattr(notes, "_atomic_write", real)
    out = notes.write_notes(tmp_path, "k8s", {"A.md": "a2", "B.md": "b2"})
    assert out["skipped"] == 0 and (folder / "A.md").read_text() == "a2" and _manifest(folder) == ["A.md", "B.md"]
    out = notes.write_notes(tmp_path, "k8s", {"B.md": "b2"})  # A.md was claimed, so it is removed normally
    assert out["removed"] == 1 and not (folder / "A.md").exists()


def test_a_claimed_file_missing_on_disk_is_rewritten(tmp_path):
    notes.write_notes(tmp_path, "k8s", {"A.md": "a"})
    (tmp_path / "k8s" / "A.md").unlink()
    out = notes.write_notes(tmp_path, "k8s", {"A.md": "a"})
    assert out["written"] == 1 and out["skipped"] == 0


def _hashes(folder):
    return json.loads((folder / ".roadmap-tutor.json").read_text())["sha256"]


def test_manifest_records_the_hash_of_every_file_it_owns(tmp_path):
    import hashlib

    notes.write_notes(tmp_path, "k8s", FILES)
    folder = tmp_path / "k8s"
    assert _manifest(folder) == sorted(FILES)
    assert _hashes(folder) == {k: hashlib.sha256(v.encode()).hexdigest() for k, v in FILES.items()}
    assert "pending" not in json.loads((folder / ".roadmap-tutor.json").read_text())


def test_an_edited_note_survives_the_next_sync_and_is_released(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    folder = tmp_path / "k8s"
    (folder / "skills" / "A.md").write_text("a\nmy annotation")
    out = notes.write_notes(tmp_path, "k8s", {**FILES, "skills/A.md": "a, new render", "Hub.md": "hub2"})
    assert (folder / "skills" / "A.md").read_text() == "a\nmy annotation"
    assert out["skipped"] == 1 and out["written"] == 1 and (folder / "Hub.md").read_text() == "hub2"
    assert "skills/A.md" not in _manifest(folder) and "skills/A.md" not in _hashes(folder)
    out = notes.write_notes(tmp_path, "k8s", {**FILES, "skills/A.md": "again"})  # the foreign-file rule from now on
    assert (folder / "skills" / "A.md").read_text() == "a\nmy annotation" and out["skipped"] == 1


def test_an_edited_note_is_not_deleted_when_it_goes_stale(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    folder = tmp_path / "k8s"
    edited = folder / "sessions" / "2026-11-25 S.md"
    edited.write_text("s plus my thoughts")
    out = notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub"})
    assert edited.read_text() == "s plus my thoughts"
    assert out["removed"] == 1 and out["skipped"] == 1  # skills/A.md went, the edited note stayed
    assert _manifest(folder) == ["Hub.md"] and (folder / "sessions").is_dir()


def test_an_unedited_note_is_still_updated_and_removed(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    folder = tmp_path / "k8s"
    out = notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub v2", "skills/A.md": "a v2"})
    assert out == {"dir": str(folder), "written": 2, "removed": 1, "skipped": 0}
    assert (folder / "Hub.md").read_text() == "hub v2" and (folder / "skills" / "A.md").read_text() == "a v2"
    assert not (folder / "sessions").exists()


def test_a_legacy_manifest_without_hashes_is_updated_then_hashed(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    folder = tmp_path / "k8s"
    (folder / ".roadmap-tutor.json").write_text(json.dumps({"files": sorted(FILES)}))  # the old format
    (folder / "Hub.md").write_text("anything: no hash recorded, so not treated as edited")
    out = notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub v2", "skills/A.md": "a"})
    assert out["skipped"] == 0 and out["removed"] == 1 and (folder / "Hub.md").read_text() == "hub v2"
    assert sorted(_hashes(folder)) == ["Hub.md", "skills/A.md"]


def test_a_crash_between_claim_and_write_does_not_look_like_an_edit(tmp_path, monkeypatch):
    notes.write_notes(tmp_path, "k8s", {"A.md": "a1", "B.md": "b1"})
    folder = tmp_path / "k8s"
    real = notes._atomic_write

    def flaky(target, content):
        if target.name == "B.md":
            raise OSError("disk full")
        real(target, content)

    monkeypatch.setattr(notes, "_atomic_write", flaky)
    with pytest.raises(OSError):  # A.md was rewritten (a2), B.md still holds b1; both planned hashes are pending
        notes.write_notes(tmp_path, "k8s", {"A.md": "a2", "B.md": "b2"})
    monkeypatch.setattr(notes, "_atomic_write", real)
    out = notes.write_notes(tmp_path, "k8s", {"A.md": "a3", "B.md": "b3"})
    assert out["skipped"] == 0 and out["written"] == 2
    assert (folder / "A.md").read_text() == "a3" and (folder / "B.md").read_text() == "b3"


def test_a_claimed_file_that_matches_neither_hash_counts_as_edited(tmp_path, monkeypatch):
    notes.write_notes(tmp_path, "k8s", {"A.md": "a1"})
    folder = tmp_path / "k8s"
    monkeypatch.setattr(notes, "_atomic_write", lambda t, c: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError):
        notes.write_notes(tmp_path, "k8s", {"A.md": "a2"})  # claimed with a pending hash, never written
    monkeypatch.undo()
    (folder / "A.md").write_text("a1 edited meanwhile")
    out = notes.write_notes(tmp_path, "k8s", {"A.md": "a3"})
    assert out["skipped"] == 1 and (folder / "A.md").read_text() == "a1 edited meanwhile"


def test_a_delete_between_another_callers_render_and_write_cannot_be_undone(engine, curated, tmp_path):
    settings = Settings(notes_dir=tmp_path / "n")
    notes.export_roadmap(engine, settings, "k8s")
    note = tmp_path / "n" / "k8s" / "sessions" / "2026-11-25 Pods basics.md"
    assert note.exists()
    real, rendered, other_done, first = notes.render_notes, threading.Event(), threading.Event(), []

    def render_then_wait(eng, slug):
        files = real(eng, slug)  # the stale render: it still holds the session note
        if not first:
            first.append(1)
            rendered.set()
            other_done.wait(0.5)  # the window in which a delete lands; bounded because a correct lock blocks it
        return files

    notes.render_notes = render_then_wait
    try:
        curator = threading.Thread(target=notes.export_roadmap, args=(engine, settings, "k8s"))
        curator.start()
        assert rendered.wait(5)
        with session_scope(engine) as s:
            s.execute(text("DELETE FROM tutor_sessions"))

        def delete_route():
            notes.export_roadmap(engine, settings, "k8s")
            other_done.set()

        deleter = threading.Thread(target=delete_route)
        deleter.start()
        curator.join(10)
        deleter.join(10)
    finally:
        notes.render_notes = real
    assert not note.exists()


def test_concurrent_syncs_of_one_folder_end_consistent(tmp_path):
    sets = [{f"S{n}-{i}.md": f"{n}{i}" for i in range(15)} for n in range(4)]
    threads = [threading.Thread(target=notes.write_notes, args=(tmp_path, "k8s", s)) for s in sets for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    folder = tmp_path / "k8s"
    on_disk = sorted(p.name for p in folder.glob("*.md"))
    assert _manifest(folder) == on_disk and on_disk in [sorted(s) for s in sets]


def _case_insensitive(monkeypatch):
    """Make `exists()` answer for any spelling, like APFS or NTFS do."""
    def present(target):
        names = os.listdir(target.parent) if target.parent.is_dir() else []
        return target.name.casefold() in {n.casefold() for n in names}

    monkeypatch.setattr(notes, "_present", present)


def test_case_insensitive_fs_never_removes_the_learners_look_alike_file(tmp_path, monkeypatch):
    folder = tmp_path / "k8s"
    notes.write_notes(tmp_path, "k8s", {"skills/Pods.md": "ours"})
    (folder / "skills" / "Pods.md").unlink()  # the learner replaced our note with their own spelling
    (folder / "skills" / "pods.md").write_text("learner's")
    _case_insensitive(monkeypatch)
    out = notes.write_notes(tmp_path, "k8s", {"Hub.md": "h"})  # Pods.md is stale now
    assert (folder / "skills" / "pods.md").read_text() == "learner's" and out["removed"] == 0


def test_case_insensitive_fs_never_overwrites_the_learners_look_alike_file(tmp_path, monkeypatch):
    folder = tmp_path / "k8s"
    notes.write_notes(tmp_path, "k8s", {"skills/Pods.md": "ours"})
    (folder / "skills" / "Pods.md").unlink()
    (folder / "skills" / "pods.md").write_text("learner's")
    _case_insensitive(monkeypatch)
    out = notes.write_notes(tmp_path, "k8s", {"skills/Pods.md": "new"})
    assert (folder / "skills" / "pods.md").read_text() == "learner's" and out["skipped"] == 1
    assert os.listdir(folder / "skills") == ["pods.md"] and "skills/Pods.md" not in _manifest(folder)


def test_export_roadmap_honours_notes_export(engine, curated, tmp_path):
    off = Settings(notes_dir=tmp_path / "n", notes_export=False)
    assert notes.export_roadmap(engine, off, "k8s") is None and not (tmp_path / "n").exists()
    out = notes.export_roadmap(engine, Settings(notes_dir=tmp_path / "n"), "k8s")
    assert out["written"] == 4 and (tmp_path / "n" / "k8s" / "Kubernetes.md").exists()


def test_export_quietly_logs_only_the_path_and_exception_type(engine, curated, tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    notes.export_quietly(engine, Settings(notes_dir=blocker), "k8s")
    assert re.search(r"notes export failed \(.*file\): (NotADirectoryError|FileExistsError)", caplog.text)


def test_zip_has_the_slug_folder_and_no_manifest(engine, curated):
    files = notes.render_notes(engine, "k8s")
    z = zipfile.ZipFile(io.BytesIO(notes.zip_notes("k8s", files)))
    assert sorted(z.namelist()) == sorted(f"k8s/{p}" for p in files)
    assert not any(n.endswith(".roadmap-tutor.json") for n in z.namelist())


# --- routes ---------------------------------------------------------------------------------------------

@pytest.fixture
def client(engine, tmp_path):
    app = create_app(Settings(web_dist=tmp_path / "no-dist", embedder="hash", notes_dir=tmp_path / "notes"),
                     engine=engine)
    with local_client(app) as c:
        yield c


def test_notes_routes(client, engine, curated, tmp_path):
    r = client.post("/api/roadmaps/k8s/notes")
    assert r.status_code == 200 and r.json()["written"] == 4 and r.json()["dir"] == str(tmp_path / "notes" / "k8s")
    assert (tmp_path / "notes" / "k8s" / "Kubernetes.md").exists()
    r = client.get("/api/roadmaps/k8s/notes.zip")
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["content-disposition"] == 'attachment; filename="k8s-notes.zip"'
    assert "k8s/Kubernetes.md" in zipfile.ZipFile(io.BytesIO(r.content)).namelist()


def test_notes_routes_errors(client, engine, tmp_path):
    assert client.post("/api/roadmaps/nope/notes").json() == {"error": "No roadmap 'nope'"}
    assert client.get("/api/roadmaps/nope/notes.zip").json() == {"error": "No roadmap 'nope'"}
    with session_scope(engine) as s:
        create_roadmap(s, slug="bare", title="Bare", source_text="x")
    assert client.post("/api/roadmaps/bare/notes").status_code == 409
    assert client.get("/api/roadmaps/bare/notes.zip").status_code == 409


def test_notes_post_503_when_the_folder_is_unwritable(engine, curated, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    app = create_app(Settings(web_dist=tmp_path / "no-dist", embedder="hash", notes_dir=blocker), engine=engine)
    with local_client(app) as c:
        r = c.post("/api/roadmaps/k8s/notes")
    assert r.status_code == 503
    assert re.fullmatch(rf"Couldn't write notes to {re.escape(str(blocker))}: \w+Error", r.json()["error"])


def test_notes_export_off_blocks_post_but_not_the_zip(engine, curated, tmp_path):
    app = create_app(Settings(web_dist=tmp_path / "no-dist", embedder="hash", notes_dir=tmp_path / "n",
                              notes_export=False), engine=engine)
    with local_client(app) as c:
        assert c.post("/api/roadmaps/k8s/notes").status_code == 409
        assert c.get("/api/roadmaps/k8s/notes.zip").status_code == 200
    assert not (tmp_path / "n").exists()


# --- Phase 6a follow-ups ----------------------------------------------------------------------------------

def test_no_spec_raises_no_approved_spec(engine):
    with session_scope(engine) as s:
        create_roadmap(s, slug="bare", title="Bare", source_text="x")
    with pytest.raises(notes.NoApprovedSpec):
        notes.render_notes(engine, "bare")
    assert not issubclass(notes.NoApprovedSpec, ValueError)


def test_notes_routes_map_only_no_spec_to_409(client, engine, monkeypatch, tmp_path):
    with session_scope(engine) as s:
        create_roadmap(s, slug="bare", title="Bare", source_text="x")
    for r in (client.post("/api/roadmaps/bare/notes"), client.get("/api/roadmaps/bare/notes.zip")):
        assert r.status_code == 409 and r.json() == {"error": "Roadmap 'bare' has no approved spec yet."}
    _seed(engine)

    def boom(*a, **k):
        raise ValueError("boom")

    monkeypatch.setattr(notes, "render_notes", boom)
    app = create_app(Settings(web_dist=tmp_path / "no-dist", embedder="hash", notes_dir=tmp_path / "n"), engine=engine)
    with local_client(app, raise_server_exceptions=False) as c:
        assert c.get("/api/roadmaps/k8s/notes.zip").status_code == 500


def test_frontmatter_title_is_not_body_escaped(engine):
    rm = _seed(engine)
    _session(engine, rm, title="a <b> [[c]]")
    files = notes.render_notes(engine, "k8s")
    session = next(v for k, v in files.items() if k.startswith("sessions/"))
    assert 'title: "a <b> [[c]]"' in session
    assert "# a &lt;b&gt; \\[\\[c\\]\\]" in session


def test_resource_url_control_chars_are_percent_encoded():
    assert notes._md_url("https://x.example/a\tb\nc\x7f<d>") == "https://x.example/a%09b%0Ac%7F%3Cd%3E"


def test_symlinked_note_is_skipped_not_fatal(tmp_path):
    notes.write_notes(tmp_path, "k8s", FILES)
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    note = tmp_path / "k8s" / "skills" / "A.md"
    note.unlink()
    note.symlink_to(outside)
    out = notes.write_notes(tmp_path, "k8s", {"Hub.md": "hub2", "skills/A.md": "a2", "sessions/2026-11-25 S.md": "s2"})
    assert out["skipped"] >= 1
    assert outside.read_text() == "secret"
    assert (tmp_path / "k8s" / "Hub.md").read_text() == "hub2"
    assert (tmp_path / "k8s" / "sessions" / "2026-11-25 S.md").read_text() == "s2"


def test_rel_escaping_the_folder_still_raises(tmp_path):
    with pytest.raises(OSError):
        notes.write_notes(tmp_path, "k8s", {"../x.md": "y"})
