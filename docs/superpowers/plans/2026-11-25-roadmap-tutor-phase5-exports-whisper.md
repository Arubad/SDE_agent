# Roadmap Tutor Phase 5 (exports and local Whisper) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** export the study plan as an `.ics` calendar and each tutor session as an Obsidian-friendly Markdown note, and add the opt-in local Whisper transcript route.

**Architecture:**
- **Exports** are pure renderers in a new `backend/tutor/exports/` package: `ics.py` for the plan and `notes.py` for the notes, which read the database and return text.
- **Notes writing:** a writer syncs the rendered notes into an export folder through a manifest, so files it didn't write are never touched. The curator calls it after each session, and two API routes rebuild the notes or download them as a zip.
- **Whisper** is one more route in the existing `TranscriptRouter`. It downloads audio only, transcribes it with `faster-whisper` on CPU, and deletes the audio afterwards. It is off unless `TRANSCRIPT_ROUTES` names it.
- **Job heartbeat:** a heartbeat keeps a long job's lease alive.

**Tech Stack:** Python 3.12, SQLAlchemy and Alembic, FastAPI, `zoneinfo` + `tzdata`, `faster-whisper` (optional extra), `yt-dlp`, React 19 + Vite + TS, vitest and Playwright.

**Spec:** `docs/superpowers/specs/2026-11-19-roadmap-tutor-design.md`. The sections that bind this plan:
- §Flashcards, calendar, notes;
- §Ingestion `transcript`;
- §Anti-goals;
- "Phase 2 amendments" (Whisper deferred here);
- "Phase 4 amendments".

**Scope cut (owner, 2026-11-25):** code exercises, the code sandbox (Docker and Colab backends, escape tests, Colab MCP) and flashcards (FSRS, flashcard mode) are **dropped**. Phase 5 is only:
- the `.ics` export;
- the notes export;
- the local Whisper route.

Task 7 records the cut in the spec.

## Global Constraints

- **The HF Space stays unchanged.** Never modify `app.py`, `deploy_to_hf.py`, `requirements.txt`, `backend/server.py`, `backend/mcp_server.py` or `backend/agent/*`.
- **Dependencies:**
  - `requirements-platform.txt` gains only `tzdata==2026.6`.
  - `faster-whisper==1.2.1` goes in a new `requirements-whisper.txt` (`-r requirements-platform.txt` plus that line). It is never imported at module top level, and tests never import it.
  - `fastmcp>=3.4,<4` and `mcp<2` stay as they are.
- **Whisper is opt-in** (spec anti-goal: "audio download for Whisper switched on by default"). The default `TRANSCRIPT_ROUTES` stays `("captions",)`. The audio download never uses browser cookies. The audio file never outlives the transcription.
- **Tests never call a model and never touch the network:**
  - `LLM_PROVIDER=fake`;
  - Whisper and yt-dlp are injected fakes;
  - no model weights are downloaded.
- **Redaction:** every string that goes into an `.ics` or a note passes through `backend.core.redact.redact` (spec anti-goal: "exported notes unredacted").
- **Exports never contain learner facts or raw chat messages**, only learning progress: plan, mastery, weak spots, session titles and summaries.
- **The notes writer never deletes or overwrites a file it did not write** (the manifest decides). It never writes outside `NOTES_DIR/<slug folder>/`.
- **The ingest-agent eval recordings must still replay unchanged:** `test_ingest_agent_eval.py` passes, and the agent's prompt shape is not changed.
- **Database:** new columns come in migration `0011`, which revises `0010`. Tests use the throwaway DB from `conftest.db_url`. Never migrate or write the `postgres` database outside the test fixtures.
- **Commits:**
  - each commit message ends with
    ```
    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_012CjL2SfMh9e3KnGiD6H8Xc
    ```
  - never read or print `backend/.env`; never run `docker compose config` without `-q`;
  - never modify `backend/tutor/tests/fixtures/roadmaps/kubernetes.txt`;
  - do not push.
- **Test commands:**
  - Backend: `DATABASE_URL=postgresql+psycopg://tutor:tutor@localhost:5432/postgres backend/venv/bin/python -m pytest -q -p no:cacheprovider`.
  - Web: `cd web && npx vitest run` and `npm run build`.
  - E2E: `cd web && npm run e2e`.

## Decisions taken in this plan (each a ruling; the spec is silent or defers to the builder)

- **E1, time and zone:** the spec's ".ics using the user's study days, times and minutes per day" needs a time of day and a time zone, which `study_settings` lacks.
  - Add `study_time` (`"HH:MM"`, 24 h, default `"19:00"`) and `timezone` (IANA name, default `"UTC"`).
  - The web app offers the device's zone (`Intl.DateTimeFormat().resolvedOptions().timeZone`).
  - Events are written in UTC (`DTSTART:…Z`), converted from local wall-clock time with `zoneinfo`, so no `VTIMEZONE` block is needed and DST is right per date.
- **E2, stable UIDs:** the UID is `{roadmap_id}-{session index}@roadmap-tutor`, with `SEQUENCE` = plan version.
  - Re-importing after a replan updates the events in place instead of duplicating them.
  - A plan with fewer sessions leaves the extra old events behind. This is a documented known limit (no `METHOD:CANCEL` handling).
- **E3, what a session covered:** the checkpoint thread is deleted after curation (Phase 4 D3), so the curator persists two new `tutor_sessions` columns:
  - `skills`: ordered unique ids from `state.today.session.skills`, then `state.mastery_log`, limited to the roadmap's skill ids;
  - `mastery_changes`: one entry per skill, `{"skill_id", "before", "after"}`, the first `before` and the last `after` from `mastery_log`.

  Sessions curated before 0011 have `[]` for both.
- **E4, notes layout** (an Obsidian vault folder; wikilinks resolve by file name). Under `NOTES_DIR/<safe slug>/`:
  - `<Roadmap title>.md`: the hub. Stages, then a wikilink to each skill.
  - `skills/<Skill title>.md`: one per skill. Frontmatter, objectives, prerequisites and unlocks as wikilinks, weak spots, sessions as wikilinks, resources as Markdown links.
  - `sessions/<YYYY-MM-DD> <Session title>.md`: one per **ended and curated** session. Frontmatter, the hub link, the summary, and skills with their mastery change.
  - `.roadmap-tutor.json`: the manifest of files this exporter wrote.
- **E5, file names:** `safe_name(text)` does the following:
  - applies NFC;
  - replaces `/ \ : * ? " < > | # ^ [ ]` and control characters with a space;
  - collapses whitespace and strips leading and trailing dots and spaces;
  - caps the result at 80 characters;
  - returns `"untitled"` when nothing is left.

  Within one folder, names that collide case-insensitively get a suffix: ` (<skill id>)` for skills, ` (2)`, ` (3)` and so on for sessions, in `started_at` order.
- **E6, frontmatter scalars** are written with `json.dumps`: a JSON string is a valid YAML double-quoted scalar, so no YAML library is needed. Wikilinks in frontmatter are quoted strings (`"[[Pods]]"`).
- **E7, when notes are written:**
  - by the curator, after it commits (a full rebuild of that roadmap's folder);
  - by `DELETE /api/sessions/{id}` and `DELETE /api/roadmaps/{slug}/progress/{skill_id}`;
  - by `POST /api/roadmaps/{slug}/notes`.

  A write failure in the curator or the delete routes is logged (path and exception type only) and never fails them. `NOTES_EXPORT=false` turns off all folder writes. The zip download still works.
- **E8, Whisper runs inline in the `video` job** (no new job type), as route `"whisper"`.
  - Concurrency is one transcription per process (a module semaphore). The model is loaded once per process.
  - Long jobs are covered by E9.
  - Defaults:
    - `WHISPER_MODEL=base`; allowed: `tiny`, `base`, `small`, `medium`, `large-v3`, `turbo`;
    - `device="cpu"`, `compute_type="int8"`;
    - `vad_filter=True`, language auto-detected;
    - `WHISPER_MAX_DURATION_S=3600`;
    - yt-dlp `max_filesize` 200 MB, format `bestaudio[ext=m4a]/bestaudio`, no post-processing, so no ffmpeg is needed (PyAV decodes).
  - Failure reasons:
    - `whisper_too_long` (when `meta.duration_s` > cap; nothing is downloaded);
    - `whisper_download_failed`;
    - `whisper_empty`;
    - `whisper_error` (the router's existing generic path).
- **E9, job heartbeat:** while a handler runs, the worker refreshes the job's `locked_at` every `HEARTBEAT_S = 120` s, fenced on `locked_by`. So the 600 s lease reaper only requeues jobs whose worker died. This is general, not Whisper-only.
- **E10, Whisper installation:**
  - The api image installs `requirements-whisper.txt` only with build arg `INSTALL_WHISPER=true`. `compose.yaml` passes `${INSTALL_WHISPER:-false}` and mounts a `whisper_models` volume at `/home/tutor/.cache/huggingface`.
  - `Settings.validate()` raises `SettingsError` when `"whisper"` is in `TRANSCRIPT_ROUTES` but `importlib.util.find_spec("faster_whisper")` is None. The message is: `TRANSCRIPT_ROUTES=whisper needs faster-whisper: pip install -r requirements-whisper.txt, or build the image with INSTALL_WHISPER=true`.
- **E11, the `exercise` route stays** in the coordinator's enum, so the routing behaviour is unchanged. Its fixed reply becomes `This tutor doesn't run code exercises; here is the concept instead.` `SkillProgress.next_review_at` stays, unused.

## Review Focus

1. **A plan that crosses a DST change in the learner's zone.** Every event stays at the learner's wall-clock `study_time`, so the UTC offset differs before and after the change. *Test: Task 2, `test_dst_keeps_wall_clock`.*
2. **Skill or session titles with path or wikilink characters** (`CI/CD: Pipelines`, `C#`, `[Advanced] Pods`, `..`), and two skills whose names collide case-insensitively. Notes stay inside the roadmap folder and every wikilink resolves to an existing note. *Test: Task 3, `test_hostile_titles_stay_inside_and_links_resolve`.*
3. **The export folder is the learner's Obsidian vault with their own notes in it.** A rebuild, and a rebuild after a session was deleted, removes only files listed in the old manifest. *Test: Task 3, `test_rebuild_keeps_foreign_files`.*
4. **A Whisper video longer than the cap, or a job running past the 600 s lease.**
   - The long video is reported `whisper_too_long` without any download.
   - A live job is never requeued while its heartbeat runs.

   *Tests: Task 5, `test_whisper_too_long_skips_download`; Task 4, `test_heartbeat_keeps_lease`.*
5. **`.ics` text with commas, semicolons, backslashes, newlines and non-ASCII** (`Kubernetes — Pods, Services; Ingress`). It is escaped per RFC 5545, and lines over 75 octets are folded without splitting a UTF-8 character. *Test: Task 2, `test_escape_and_fold_utf8`.*

---

### Task 1: Study time, zone and session coverage (migration 0011)

**Files:**
- Create: `backend/tutor/migrations/versions/0011_exports.py`
- Modify:
  - `backend/tutor/models.py` (`StudySettings`, `TutorSession`)
  - `backend/tutor/tutor/planner.py:40-121` (`_FIELDS`, `_view`, `_clean_field`)
  - `backend/tutor/tutor/curator.py` (`_commit` and its call)
- Test:
  - `backend/tutor/tests/test_tutor_planner.py`
  - `backend/tutor/tests/test_tutor_curator.py`
  - `backend/tutor/tests/test_db.py`

**Interfaces:**
- Produces:
  - `StudySettings.study_time: str` (server default `'19:00'`) and `StudySettings.timezone: str` (server default `'UTC'`);
  - `TutorSession.skills: list[str]` and `TutorSession.mastery_changes: list[dict]` (JSONB, server default `'[]'`);
  - `get_study_settings()` and `put_study_settings()` views gain `"study_time"` and `"timezone"`;
  - `curator.session_coverage(state: dict, known: set[str]) -> tuple[list[str], list[dict]]`.

- [ ] **Step 1: Write the failing tests**

```python
def test_study_time_and_zone_defaults_and_validation(engine, roadmap_slug):
    v = planner.get_study_settings(engine, roadmap_slug)
    assert (v["study_time"], v["timezone"]) == ("19:00", "UTC")
    v = planner.put_study_settings(engine, roadmap_slug, study_time="07:30", timezone="Asia/Kolkata")
    assert (v["study_time"], v["timezone"]) == ("07:30", "Asia/Kolkata")
    for bad in ("7:30", "24:00", "19:60", "", 1930):
        with pytest.raises(ValueError, match="study_time must be HH:MM"):
            planner.put_study_settings(engine, roadmap_slug, study_time=bad)
    for bad in ("Mars/Olympus", "../etc/passwd", "", None):
        with pytest.raises(ValueError, match="timezone must be an IANA time zone"):
            planner.put_study_settings(engine, roadmap_slug, timezone=bad)

def test_session_coverage():
    state = {"today": {"session": {"skills": ["pods", "svc"]}},
             "mastery_log": [{"skill_id": "svc", "before": 0.2, "after": 0.4},
                             {"skill_id": "svc", "before": 0.4, "after": 0.6},
                             {"skill_id": "ghost", "before": 0, "after": 1}]}
    assert curator.session_coverage(state, {"pods", "svc"}) == (
        ["pods", "svc"], [{"skill_id": "svc", "before": 0.2, "after": 0.6}])
    assert curator.session_coverage({}, {"pods"}) == ([], [])

def test_curator_persists_coverage(...):  # extend the existing happy-path curator test
    assert row.skills == ["pods"] and row.mastery_changes == [{"skill_id": "pods", "before": 0.0, "after": 0.5}]
```

Add to `test_db.py`: the head revision is `0011`, and downgrading to `0010` drops the four columns.

- [ ] **Step 2: Run them and confirm they fail.** Expected: KeyError on `study_time` and AttributeError on `session_coverage`.
- [ ] **Step 3: Implement.**
  - Migration 0011 adds the four columns with server defaults (`downgrade` drops them).
  - `study_time` is validated with `^([01]\d|2[0-3]):[0-5]\d$`.
  - `timezone` must be a `str` matching `^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+)*$` for which `zoneinfo.ZoneInfo(tz)` does not raise.
  - `_commit` takes and writes `skills` and `mastery_changes`. `known` is the roadmap spec's skill ids (`store.skills(spec)`).
- [ ] **Step 4: Run the three test files, then the full suite.** Expected: PASS.
- [ ] **Step 5: Commit** `Study time, zone and session coverage (migration 0011)`.

### Task 2: The `.ics` study-plan export

**Files:**
- Create: `backend/tutor/exports/__init__.py`, `backend/tutor/exports/ics.py`
- Modify: `backend/tutor/tutor_api.py` (new route)
- Test: `backend/tutor/tests/test_exports_ics.py`

**Interfaces:**
- Consumes:
  - `planner.active_plan(engine, slug) -> dict | None` and `planner.active_version`;
  - `planner.get_study_settings` (with Task 1's `study_time` and `timezone`);
  - `store.skills(spec)`.
- Produces:
  - `ics.plan_calendar(*, roadmap_id: str, roadmap_title: str, plan: dict, version: int, titles: dict[str, str], settings: dict, now: datetime) -> str`;
  - `ics.escape(text: str) -> str`;
  - `ics.fold(line: str) -> str`;
  - `GET /api/roadmaps/{slug}/plan.ics`.

- [ ] **Step 1: Write the failing tests**

```python
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
PLAN = {"sessions": [{"index": 0, "date": "2026-11-26", "skills": ["pods"], "minutes": 45},
                     {"index": 1, "date": "2026-11-27", "skills": ["pods", "svc"], "minutes": 60}]}
SET = {"study_time": "19:00", "timezone": "Asia/Kolkata"}

def test_calendar_shape():
    text = ics.plan_calendar(roadmap_id="r1", roadmap_title="Kubernetes", plan=PLAN, version=3,
                             titles={"pods": "Pods", "svc": "Services"}, settings=SET, now=NOW)
    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Roadmap Tutor//Study plan//EN\r\n")
    assert text.endswith("END:VCALENDAR\r\n") and "\n" not in text.replace("\r\n", "")
    assert text.count("BEGIN:VEVENT") == 2
    assert "UID:r1-0@roadmap-tutor" in text and "SEQUENCE:3" in text
    assert "DTSTART:20261126T133000Z" in text and "DTEND:20261126T141500Z" in text  # 19:00 IST, 45 min
    assert "SUMMARY:Study: Pods\\, Services" in text and "DTSTAMP:20261125T120000Z" in text
    assert "X-WR-CALNAME:Kubernetes study plan" in text

def test_dst_keeps_wall_clock():
    plan = {"sessions": [{"index": 0, "date": "2026-03-07", "skills": ["pods"], "minutes": 30},
                         {"index": 1, "date": "2026-03-09", "skills": ["pods"], "minutes": 30}]}
    text = ics.plan_calendar(roadmap_id="r", roadmap_title="K", plan=plan, version=1, titles={"pods": "Pods"},
                             settings={"study_time": "19:00", "timezone": "America/New_York"}, now=NOW)
    assert "DTSTART:20260308T000000Z" in text and "DTSTART:20260309T230000Z" in text

def test_escape_and_fold_utf8():
    assert ics.escape("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    line = "SUMMARY:" + "Kubernetes — Pods, Services; Ingress " * 4
    folded = ics.fold(line)
    parts = folded.split("\r\n ")
    assert all(len(p.encode()) <= 75 for p in parts)
    assert "".join(parts) == line  # no character split or lost

def test_redacts_titles():
    text = ics.plan_calendar(roadmap_id="r", roadmap_title="ask me@example.com", plan=PLAN, version=1,
                             titles={"pods": "Pods", "svc": "S"}, settings=SET, now=NOW)
    assert "me@example.com" not in text

def test_plan_ics_route(client, roadmap_with_plan):     # api test
    r = client.get(f"/api/roadmaps/{slug}/plan.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    assert r.headers["content-disposition"] == f'attachment; filename="{slug}-study-plan.ics"'
    assert client.get("/api/roadmaps/no-plan/plan.ics").status_code == 404   # no active plan
```

- [ ] **Step 2: Run them and confirm they fail.** Expected: ImportError.
- [ ] **Step 3: Implement.**
  - `escape` handles backslash, then `;`, then `,`, then newline.
  - `fold` breaks before the 76th octet at a UTF-8 character boundary. Continuation lines start with one space, and a continuation line's 75 octets include that space.
  - Each event holds UID, DTSTAMP, DTSTART, DTEND, SEQUENCE, SUMMARY (`Study: ` + titles joined `, `) and DESCRIPTION (`Roadmap: …\nSession {i+1} of {n}\nSkills: …`).
  - The calendar adds `CALSCALE:GREGORIAN` and `METHOD:PUBLISH`.
  - Every text value goes through `redact`, then `escape`.
  - The route returns 404 with `No active study plan yet. Start a tutor session to make one.` when there is no active plan, and the existing unknown-roadmap 404 otherwise.
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit** `Calendar: the active study plan as an .ics download`.

### Task 3: Session notes (render, sync to the export folder, zip)

**Files:**
- Create: `backend/tutor/exports/notes.py`
- Modify:
  - `backend/tutor/settings.py` (`notes_dir: Path = REPO_ROOT / "exports" / "notes"`, `notes_export: bool = True`, env `NOTES_DIR` and `NOTES_EXPORT`)
  - `backend/tutor/tutor/curator.py` (call the writer after `_commit`)
  - `backend/tutor/memory_api.py` (delete-session and reset-progress call the writer)
  - `backend/tutor/tutor_api.py` (two routes)
  - `.gitignore` (`exports/`)
  - `compose.yaml` (api: `NOTES_DIR: /app/exports/notes`, volume `./exports:/app/exports`)
- Test: `backend/tutor/tests/test_exports_notes.py`, plus additions to `test_tutor_curator.py` and `test_memory_api.py`

**Interfaces:**
- Consumes:
  - Task 1's `TutorSession.skills`, `mastery_changes` and `StudySettings.timezone`;
  - `store.get_progress(engine, slug)`;
  - `store.skills(spec)`;
  - `Resource` rows with `status == "done"`.
- Produces:
  - `notes.safe_name(text: str) -> str`;
  - `notes.render_notes(engine, slug: str) -> dict[str, str]`, mapping relative POSIX paths to content, rooted at the slug folder;
  - `notes.write_notes(root: Path, slug: str, files: dict[str, str]) -> dict`, returning `{"dir": str, "written": int, "removed": int}`;
  - `notes.export_roadmap(engine, settings, slug) -> dict | None`, which renders and writes; it returns None when `notes_export` is false;
  - `notes.zip_notes(slug: str, files: dict[str, str]) -> bytes`;
  - routes `POST /api/roadmaps/{slug}/notes` (rebuild the folder) and `GET /api/roadmaps/{slug}/notes.zip`.

- [ ] **Step 1: Write the failing tests**

```python
def test_safe_name():
    assert notes.safe_name("CI/CD: Pipelines") == "CI CD Pipelines"
    assert notes.safe_name("[Advanced] C#") == "Advanced C"
    assert notes.safe_name("..") == "untitled" and len(notes.safe_name("x" * 300)) == 80

def test_render_session_and_skill_notes(engine, curated_session):   # roadmap "k8s", skills pods -> svc (prereq)
    files = notes.render_notes(engine, "k8s")
    hub = "Kubernetes.md"
    assert hub in files and "[[Pods]]" in files[hub]
    sess = next(p for p in files if p.startswith("sessions/"))
    assert sess == "sessions/2026-11-25 Pods basics.md"           # date in the study timezone
    body = files[sess]
    assert body.startswith('---\ntitle: "Pods basics"\n') and '"[[Pods]]"' in body
    assert "## Summary" in body and "[[Pods]]: 0% → 50%" in body and "[[Kubernetes]]" in body
    svc = files["skills/Services.md"]
    assert "## Prerequisites\n- [[Pods]]" in svc and "## Unlocks" in files["skills/Pods.md"]
    assert "[[2026-11-25 Pods basics]]" in files["skills/Pods.md"]

def test_excludes_facts_raw_messages_and_unended(engine, ...):
    # a fact row, an active session, an ended-but-uncurated session exist
    joined = "\n".join(notes.render_notes(engine, "k8s").values())
    assert FACT_TEXT not in joined and "ACTIVE-SESSION-TITLE" not in joined and len(session_files) == 1

def test_hostile_titles_stay_inside_and_links_resolve(tmp_path, engine, ...):
    # skills titled "CI/CD: Pipelines", "ci cd pipelines", "../../etc", "[x]"
    out = notes.write_notes(tmp_path, "../evil", notes.render_notes(engine, slug))
    written = [p for p in tmp_path.rglob("*.md")]
    assert all(p.resolve().is_relative_to(tmp_path.resolve()) for p in written)
    names = {p.stem for p in written}
    for p in written:
        for link in re.findall(r"\[\[([^\]|]+)", p.read_text()):
            assert link in names

def test_rebuild_keeps_foreign_files(tmp_path, engine, ...):
    notes.write_notes(tmp_path, "k8s", files_v1)
    mine = tmp_path / "k8s" / "sessions" / "my own note.md"; mine.write_text("mine")
    files_v2 = {k: v for k, v in files_v1.items() if not k.startswith("sessions/")}  # session deleted
    out = notes.write_notes(tmp_path, "k8s", files_v2)
    assert mine.read_text() == "mine" and out["removed"] == 1
    assert json.loads((tmp_path / "k8s" / ".roadmap-tutor.json").read_text())["files"] == sorted(files_v2)

def test_curation_survives_unwritable_notes_dir(...):   # NOTES_DIR is a file -> curator still commits
    assert row.curated_at is not None

def test_delete_session_rebuilds_notes(...): ...
def test_notes_routes(client, ...):
    assert client.post(f"/api/roadmaps/{slug}/notes").json()["written"] >= 2
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/api/roadmaps/{slug}/notes.zip").content))
    assert f"{slug}/Kubernetes.md" in z.namelist()
```

- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
  - **Rendering (E4–E6):**
    - every DB string goes through `redact`;
    - mastery is shown as a whole percent;
    - the session date is `started_at` in the roadmap's study `timezone`;
    - sessions are ordered newest first in skill notes.
  - **Writing:**
    - the slug folder is `safe_name(slug)`;
    - every target path is checked with `resolve().is_relative_to(folder)`;
    - each file is written atomically (temp file in the same dir, then `os.replace`) only when its content changed;
    - stale files are removed only if listed in the previous manifest, and empty `skills/` and `sessions/` dirs are removed after that.
  - **The POST route** returns 503 `Couldn't write notes to {dir}: {exception type}` on `OSError`.
  - **The zip** contains `{slug folder}/` + each path and no manifest.
- [ ] **Step 4: Run the tests and the full suite.** Expected: PASS.
- [ ] **Step 5: Commit** `Notes: one Obsidian-friendly note per session, skill notes and a hub, synced to NOTES_DIR`.

### Task 4: Job heartbeat

**Files:**
- Modify: `backend/tutor/jobs/queue.py`, `backend/tutor/jobs/worker.py` (`run_one`)
- Test: `backend/tutor/tests/test_queue.py`

**Interfaces:**
- Produces:
  - `queue.heartbeat(engine, job_id: int, *, worker_id: str) -> bool`: sets `locked_at = clock()` where `status == 'running'` and `locked_by == worker_id`, and returns whether a row matched;
  - `worker.HEARTBEAT_S = 120`;
  - `run_one(..., heartbeat_s: float = HEARTBEAT_S)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_heartbeat_is_fenced(engine):
    job = enqueue_and_claim(engine, worker_id="w1")
    assert queue.heartbeat(engine, job.id, worker_id="w1") is True
    assert queue.heartbeat(engine, job.id, worker_id="w2") is False

def test_heartbeat_keeps_lease(engine, monkeypatch):
    # handler blocks on an Event; heartbeat_s=0.05; the test clock jumps 700 s, waits for >= 2 heartbeats,
    # then reap_expired(lease_s=600) requeues nothing; the handler finishes and the job is done.
    ...
    assert requeued == 0 and job_status == "done"

def test_heartbeat_stops_after_handler(engine): ...   # no heartbeat thread left alive after run_one returns
```

- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.** A daemon thread loops on `stop.wait(heartbeat_s)` and calls `queue.heartbeat`. It stops in `finally`, and is joined with a 1 s timeout. A heartbeat exception is logged and the loop continues.
- [ ] **Step 4: Run `test_queue.py` and the full suite.** Expected: PASS.
- [ ] **Step 5: Commit** `Jobs: a heartbeat keeps a running job's lease alive`.

### Task 5: The local Whisper transcript route

**Files:**
- Create: `requirements-whisper.txt`
- Modify:
  - `backend/tutor/settings.py` (`TRANSCRIPT_ROUTES` gains `"whisper"`; `whisper_model`, `whisper_max_duration_s`; `validate()`)
  - `backend/tutor/ingest/video.py` (`whisper_transcribe`, router route)
  - `backend/tutor/ingest/report.py` (`ROUTES` gains `("whisper", "Whisper")`)
  - `docker/api.Dockerfile` (`ARG INSTALL_WHISPER=false`)
  - `compose.yaml` (build arg, `whisper_models` volume)
  - `.env.example`
- Test: `backend/tutor/tests/test_video.py`, `backend/tutor/tests/test_settings.py`

**Interfaces:**
- Consumes: `Settings`; `VideoMeta.duration_s`; `Cue(start, dur, text)`; `NoCaptions`.
- Produces:
  - `video.WhisperDownloadError(Exception)`;
  - `video.whisper_transcribe(video_id: str, settings: Settings) -> list[Cue]`, which raises `WhisperDownloadError` or `NoCaptions`;
  - `TranscriptRouter(..., whisper_fn=whisper_transcribe)`;
  - `WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3", "turbo")`;
  - settings: `whisper_model: str = "base"` (env `WHISPER_MODEL`) and `whisper_max_duration_s: int = 3600` (env `WHISPER_MAX_DURATION_S`, minimum 60).

- [ ] **Step 1: Write the failing tests**

```python
def test_whisper_route_used_after_captions_fail(settings_with_routes):
    s = settings_with_routes(("captions", "whisper"))
    calls = []
    router = TranscriptRouter(s, FakeYouTube(captions=NoCaptions()), whisper_fn=lambda v, st: calls.append(v) or
                              [Cue(0, 2, "hello")], breaker=CircuitBreaker(), throttle=Throttle(0))
    assert router.get("vid", meta(duration_s=600)) == ("whisper", [Cue(0, 2, "hello")], None)
    assert calls == ["vid"]

def test_whisper_too_long_skips_download(...):
    router = ...whisper_fn=boom  # raises if called
    assert router.get("vid", meta(duration_s=3601)) == (None, [], "whisper_too_long")

def test_whisper_reasons(...):  # WhisperDownloadError -> "whisper_download_failed"; NoCaptions -> "whisper_empty";
                                # RuntimeError -> "whisper_error"

def test_whisper_transcribe_cleans_up_and_uses_no_cookies(monkeypatch, tmp_path):
    # fake yt_dlp.YoutubeDL records opts and writes an audio file; fake WhisperModel yields two segments
    cues = video.whisper_transcribe("vid", Settings(transcript_routes=("whisper",)))
    assert [c.text for c in cues] == ["one", "two"]
    assert "cookiesfrombrowser" not in recorded_opts and recorded_opts["max_filesize"] == 200 * 1024 * 1024
    assert recorded_opts["format"] == "bestaudio[ext=m4a]/bestaudio" and not audio_path.exists()

def test_whisper_not_default_and_requires_package(monkeypatch):
    assert load_settings({}).transcript_routes == ("captions",)
    s = load_settings({"TRANSCRIPT_ROUTES": "captions,whisper"})
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: None)
    with pytest.raises(SettingsError, match="needs faster-whisper"):
        s.validate()
    with pytest.raises(SettingsError, match="WHISPER_MODEL"):
        load_settings({"WHISPER_MODEL": "huge"})

def test_report_counts_whisper(...):  # "transcripts 2/2 (captions 1, Whisper 1)"
```

- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement (E8, E10).**
  - `_try` gets `meta`.
  - The duration check runs before calling `whisper_fn`; a `meta.duration_s` of None or 0 means unknown, and the call proceeds.
  - `whisper_transcribe`:
    - imports `yt_dlp` and `faster_whisper` lazily;
    - downloads into a `TemporaryDirectory` and maps a yt-dlp error to `WhisperDownloadError`;
    - runs under module `_WHISPER_SEM = threading.Semaphore(1)`;
    - caches the model in a module dict keyed by model name, behind a lock.
  - A cue is `Cue(seg.start, seg.end - seg.start, seg.text.strip())` for each non-empty segment; none means `NoCaptions`.
  - The Dockerfile has `RUN if [ "$INSTALL_WHISPER" = "true" ]; then pip install -r requirements-whisper.txt; fi`, after copying that file.
- [ ] **Step 4: Run `test_video.py`, `test_settings.py`, `test_ingest_agent_eval.py` and the full suite.** Expected: PASS, and the recordings still replay.
- [ ] **Step 5: Commit** `Ingestion: the opt-in local Whisper transcript route`.

### Task 6: Web: study time and zone, calendar and notes downloads

**Files:**
- Create: `web/src/Exports.tsx`, `web/src/Exports.test.tsx`
- Modify:
  - `web/src/api.ts` (`downloadFile(path: string, filename: string): Promise<void>`, the blob fetch with the access-code header, moved from `memoryApi.downloadExport`, which now calls it)
  - `web/src/StudySettings.tsx` (time input, zone select)
  - `web/src/tutorApi.ts` (`rebuildNotes(slug)`)
  - `web/src/RoadmapDetail.tsx` (render `<Exports>` under `<StudySettings>` on the tutor tab)
  - `web/e2e/tutor.spec.ts`
- Test: vitest and the E2E above.

**Interfaces:**
- Consumes:
  - Task 1's `study_time` and `timezone` in the study-settings API;
  - Task 2's `/api/roadmaps/{slug}/plan.ics`;
  - Task 3's `POST /api/roadmaps/{slug}/notes` and `GET /api/roadmaps/{slug}/notes.zip`.
- Produces: `<Exports slug onUnauthorized />` with three buttons:
  - `Download calendar (.ics)`;
  - `Download notes (.zip)`;
  - `Update notes folder`, which shows `Notes written to {dir}` or the API's error message.

- [ ] **Step 1: Write the failing tests**
  - **vitest, StudySettings:**
    - the save body includes `study_time` and `timezone`;
    - the zone select lists the stored zone and the device zone even when `Intl.supportedValuesOf` is missing.
  - **vitest, Exports:**
    - each download button calls `downloadFile` with `/api/roadmaps/k8s/plan.ics` and `k8s-study-plan.ics`, or `/api/roadmaps/k8s/notes.zip` and `k8s-notes.zip`;
    - a 404 on the `.ics` shows the API's message;
    - "Update notes folder" shows the returned `dir`.
  - **E2E:** in the existing tutor test, once a plan exists, click `Download calendar (.ics)`. Assert the download's suggested filename, and that the file contains `BEGIN:VEVENT`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
  - Follow the existing patterns: no UI libraries, the existing CSS classes.
  - `downloadFile` throws `ApiError` on a non-2xx response, with the JSON `error` message.
- [ ] **Step 4: Run `cd web && npx vitest run && npm run build && npm run e2e`.** Expected: PASS.
- [ ] **Step 5: Commit** `Web: study time and zone, calendar and notes downloads`.

### Task 7: Docs, spec amendment and the exercise copy

**Files:**
- Modify:
  - `backend/tutor/tutor/graph.py:38` (`EXERCISE_TEXT`, E11), plus the tests and E2E that assert the old text
  - the spec (new section "## Phase 5 amendments (owner's scope cut and the Phase 5 build, 2026-11-25)")
  - `docs/platform/tutor.md` (the exercise copy; "No exercises or flashcards" becomes "dropped"; exports)
  - `docs/platform/running-locally.md` (Whisper setup, `NOTES_DIR`, `.ics`)
  - `README.md` (remove "Still to come: code exercises and flashcards"; add Whisper to the transcript routes and to the YouTube-terms line; list the exports)
  - `.env.example` (if Task 5 didn't cover every new variable)
- Test: `test_tutor_graph.py` (exercise reply text)

- [ ] **Step 1: Update the tests asserting `EXERCISE_TEXT` to the new copy. Run them and confirm they fail.**
- [ ] **Step 2: Change the constant. Run them and confirm they pass.**
- [ ] **Step 3: Write the spec amendment.** One bullet each for:
  - the owner's scope cut: exercises, sandbox, Colab MCP and flashcards dropped; the anti-goal on flashcard mode and the `PUBLIC_MODE` sandbox line are moot; Phase 4's D1 is superseded;
  - E1–E11 in one line each;
  - known limits:
    - shrinking plans leave stale calendar events;
    - Whisper is CPU-bound and runs one at a time;
    - an export folder bind-mounted on Linux needs to be writable by uid 10001.
- [ ] **Step 4: Run the full backend suite, vitest and the build.** Expected: PASS.
- [ ] **Step 5: Commit** `Docs: Phase 5 amendments (scope cut, exports, Whisper)`.
