import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@pytest.fixture(autouse=True)
def _fake_llm_provider(monkeypatch):
    """No network in tests: force the fake LLM provider whatever the shell or backend/.env says.

    Also clears the fake client's scripted queue and recorded requests so nothing leaks between tests.
    A test that needs another provider (e.g. replay-mode eval) can override it with its own
    monkeypatch.setattr(config, "LLM_PROVIDER", ...) inside the test.
    """
    from backend.core import config, fake_llm

    monkeypatch.setattr(config, "LLM_PROVIDER", "fake")
    fake_llm.reset()
    yield
    fake_llm.reset()


@pytest.fixture(scope="session")
def db_url():
    server_url = os.environ.get("DATABASE_URL")
    if not server_url:
        if os.environ.get("REQUIRE_DB") == "1":
            pytest.fail("REQUIRE_DB=1 but DATABASE_URL is not set")
        pytest.skip("DATABASE_URL is not set")
    from backend.tutor.db import migrate

    name = f"tutor_test_{uuid.uuid4().hex[:8]}"
    admin_url = make_url(server_url).set(database="postgres")
    test_url = admin_url.set(database=name).render_as_string(hide_password=False)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            migrate(test_url)
            yield test_url
        finally:
            with admin.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :n AND pid <> pg_backend_pid()"
                    ),
                    {"n": name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
    finally:
        admin.dispose()


@pytest.fixture(scope="session")
def engine(db_url):
    from backend.tutor.db import make_engine

    eng = make_engine(db_url)
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def _never_write_the_default_notes_dir(monkeypatch):
    """Tests write notes only under tmp paths. Record every write root (an exception inside the code under test may
    be swallowed on purpose) and fail the test that touches the repo's `exports/` directory or the default notes
    folder (`~/RoadmapTutor`)."""
    from backend.tutor.exports import notes
    from backend.tutor.settings import REPO_ROOT

    forbidden = (str(REPO_ROOT / "exports"), str(Path.home() / "RoadmapTutor"))
    roots, real = [], notes.write_notes

    def spy(root, slug, files):
        roots.append(os.path.abspath(root))
        if os.path.abspath(root).startswith(forbidden):
            raise AssertionError("a test would write into the repo's exports/ or the default ~/RoadmapTutor folder")
        return real(root, slug, files)

    monkeypatch.setattr(notes, "write_notes", spy)
    yield
    assert not [r for r in roots if r.startswith(forbidden)], roots
