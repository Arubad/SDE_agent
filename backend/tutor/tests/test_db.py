import pytest
from sqlalchemy import inspect, text

from backend.tutor.db import downgrade, migrate, session_scope
from backend.tutor.repo import DuplicateRoadmap, create_roadmap, list_roadmaps


@pytest.fixture
def session(engine):
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM roadmaps"))
    with session_scope(engine) as s:
        yield s


def test_migration_creates_schema(db_url, engine):
    with engine.connect() as c:
        assert c.execute(text("SELECT 1 FROM pg_extension WHERE extname='vector'")).scalar() == 1
    assert inspect(engine).has_table("roadmaps")
    downgrade(db_url, "base")
    assert not inspect(engine).has_table("roadmaps")
    migrate(db_url)
    assert inspect(engine).has_table("roadmaps")


def test_create_and_list_roadmaps(session):
    a = create_roadmap(session, slug="first", title="First", source_text="a")
    session.commit()  # now() is per-transaction, so commit to get distinct timestamps
    b = create_roadmap(session, slug="second", title="Second", source_text="b")
    session.commit()
    assert [r.slug for r in list_roadmaps(session)] == ["second", "first"]
    assert a.status == "draft" and b.id != a.id


def test_duplicate_slug(session):
    create_roadmap(session, slug="dup", title="One", source_text="a")
    session.commit()
    with pytest.raises(DuplicateRoadmap):
        create_roadmap(session, slug="dup", title="Two", source_text="b")
    assert len(list_roadmaps(session)) == 1  # session still usable


@pytest.mark.parametrize(
    "kwargs",
    [
        {"slug": "Bad Slug"},
        {"slug": "a"},
        {"title": "  "},
        {"source_text": "x" * 200_001},
    ],
)
def test_validation(session, kwargs):
    args = {"slug": "ok-slug", "title": "T", "source_text": "s"} | kwargs
    with pytest.raises(ValueError):
        create_roadmap(session, **args)


def test_large_emoji_source_accepted(session):
    r = create_roadmap(session, slug="emoji", title="E", source_text="😀" * 200_000)
    assert len(r.source_text) == 200_000


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "bad\x00title"},
        {"source_text": "bad\x00text"},
        {"title": "lone \ud800 surrogate"},
        {"source_text": "lone \ud800 surrogate"},
    ],
)
def test_unstorable_characters_rejected_and_session_usable(session, kwargs):
    args = {"slug": "ok-slug", "title": "T", "source_text": "s"} | kwargs
    with pytest.raises(ValueError):
        create_roadmap(session, **args)
    r = create_roadmap(session, slug="after-bad", title="Fine", source_text="fine")
    assert r.slug == "after-bad"


def test_create_database_if_missing(db_url):
    import uuid

    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    from backend.tutor.db import create_database_if_missing

    name = f"tutor_create_{uuid.uuid4().hex[:8]}"
    url = make_url(db_url).set(database=name).render_as_string(hide_password=False)
    admin = create_engine(make_url(db_url).set(database="postgres"), isolation_level="AUTOCOMMIT")
    exists = text("SELECT 1 FROM pg_database WHERE datname = :n")
    try:
        assert create_database_if_missing(url) is True
        assert create_database_if_missing(url) is False  # idempotent
        with admin.connect() as c:
            assert c.execute(exists, {"n": name}).scalar() == 1
        probe = create_engine(url)
        with probe.connect() as c:
            assert c.execute(text("SELECT 1")).scalar() == 1
        probe.dispose()
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


DOWN_URL = "postgresql+psycopg://x:y@127.0.0.1:9/z"


def test_engine_has_connect_timeout():
    from sqlalchemy import event

    from backend.tutor.db import make_engine

    eng = make_engine(DOWN_URL)
    seen = {}

    @event.listens_for(eng, "do_connect")
    def _capture(dialect, conn_rec, cargs, cparams):
        seen.update(cparams)
        raise RuntimeError("stop before connecting")

    try:
        with pytest.raises(Exception):
            eng.connect()
    finally:
        eng.dispose()
    assert seen.get("connect_timeout") == 5
    assert eng.pool._pre_ping is True


def test_migration_engine_has_connect_timeout(monkeypatch):
    import sqlalchemy

    from backend.tutor import db

    captured = []
    real = sqlalchemy.create_engine

    def spy(url, **kw):
        captured.append(kw)
        return real(url, **kw)

    monkeypatch.setattr(sqlalchemy, "create_engine", spy)
    monkeypatch.setattr(db, "create_engine", spy)
    with pytest.raises(Exception):
        migrate(DOWN_URL)
    assert captured and all(kw.get("connect_args", {}).get("connect_timeout") == 5 for kw in captured)


def test_migration_0002_round_trip(db_url):
    import uuid

    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    tables = {"resources", "jobs", "documents", "sections", "http_cache"}
    name = f"tutor_mig_{uuid.uuid4().hex[:8]}"
    admin = create_engine(make_url(db_url).set(database="postgres"), isolation_level="AUTOCOMMIT")
    url = make_url(db_url).set(database=name).render_as_string(hide_password=False)
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    eng = create_engine(url)
    try:
        migrate(url)
        assert tables <= set(inspect(eng).get_table_names())
        downgrade(url, "0001")
        names = set(inspect(eng).get_table_names())
        assert not tables & names and "roadmaps" in names
        migrate(url)
        assert tables <= set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


def test_migration_0003_round_trip(db_url):
    import uuid

    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    name = f"tutor_mig_{uuid.uuid4().hex[:8]}"
    admin = create_engine(make_url(db_url).set(database="postgres"), isolation_level="AUTOCOMMIT")
    url = make_url(db_url).set(database=name).render_as_string(hide_password=False)
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    eng = create_engine(url)
    cols = lambda: {c["name"] for c in inspect(eng).get_columns("resources")}  # noqa: E731
    try:
        migrate(url)
        assert "agent_actions" in inspect(eng).get_table_names()
        assert {"meta", "proposed_by", "proposal_reason"} <= cols()
        downgrade(url, "0002")
        assert "agent_actions" not in inspect(eng).get_table_names() and "resources" in inspect(eng).get_table_names()
        assert not {"meta", "proposed_by", "proposal_reason"} & cols()
        migrate(url)
        assert "agent_actions" in inspect(eng).get_table_names()
    finally:
        eng.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))


def test_migration_0008_schema(engine):
    tables = set(inspect(engine).get_table_names())
    assert {"tutor_sessions", "study_settings", "study_plans", "llm_memo"} <= tables
    assert "summary" in {c["name"] for c in inspect(engine).get_columns("documents")}
    assert {"summary", "quiz"} <= {c["name"] for c in inspect(engine).get_columns("sections")}


def test_migration_0009_one_active_session(fresh_db_url):
    from sqlalchemy import create_engine

    def index():
        return {i["name"]: i for i in inspect(eng).get_indexes("tutor_sessions")}.get("uq_tutor_sessions_one_active")

    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        assert index()["unique"] and index()["column_names"] == ["roadmap_id"]
        downgrade(fresh_db_url, "0008")
        assert index() is None
        migrate(fresh_db_url)
        assert index() is not None
    finally:
        eng.dispose()


def test_migration_0010_memo_cleanup_and_last_turn_at(fresh_db_url):
    from sqlalchemy import create_engine

    eng = create_engine(fresh_db_url)
    cols = lambda: {c["name"] for c in inspect(eng).get_columns("tutor_sessions")}  # noqa: E731
    try:
        migrate(fresh_db_url, "0009")
        with eng.begin() as c:
            c.execute(text("INSERT INTO llm_memo (key, response) VALUES "
                           "('curator', CAST(:a AS jsonb)), ('route', CAST(:b AS jsonb))"),
                      {"a": '{"title": "t", "summary": "s", "facts": [{"text": "x"}], "resolved_weak_spots": []}',
                       "b": '{"route": "teach", "topic": null}'})
        assert "last_turn_at" not in cols()
        migrate(fresh_db_url)
        with eng.connect() as c:
            assert c.execute(text("SELECT key FROM llm_memo")).scalars().all() == ["route"]
        assert "last_turn_at" in cols()
        downgrade(fresh_db_url, "0009")
        assert "last_turn_at" not in cols()
        migrate(fresh_db_url)
        assert "last_turn_at" in cols()
    finally:
        eng.dispose()


@pytest.fixture
def fresh_db_url(db_url):
    import uuid

    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    name = f"tutor_down_{uuid.uuid4().hex[:8]}"
    admin = create_engine(make_url(db_url).set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(db_url).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :n"), {"n": name})
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


def test_downgrade_drops_checkpoint_tables(fresh_db_url):
    import asyncio

    from sqlalchemy import create_engine

    from backend.tutor.tutor.checkpoint import open_saver

    async def setup_saver():
        async with open_saver(fresh_db_url):
            pass

    checkpoint = {"checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"}
    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        asyncio.run(setup_saver())
        assert checkpoint <= set(inspect(eng).get_table_names())
        downgrade(fresh_db_url, "base")
        assert set(inspect(eng).get_table_names()) == {"alembic_version"}
    finally:
        eng.dispose()


def test_migration_0011_columns(fresh_db_url):
    from sqlalchemy import create_engine

    eng = create_engine(fresh_db_url)
    cols = lambda table: {c["name"] for c in inspect(eng).get_columns(table)}  # noqa: E731
    try:
        migrate(fresh_db_url)
        assert {"study_time", "timezone"} <= cols("study_settings")
        assert {"skills", "mastery_changes"} <= cols("tutor_sessions")
        downgrade(fresh_db_url, "0010")
        assert not {"study_time", "timezone"} & cols("study_settings")
        assert not {"skills", "mastery_changes"} & cols("tutor_sessions")
    finally:
        eng.dispose()


def test_migration_0012_approvals(fresh_db_url):
    from sqlalchemy import create_engine

    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        insp = inspect(eng)
        assert {c["name"] for c in insp.get_columns("approvals")} == {
            "id", "session_id", "roadmap_id", "source", "agent", "action", "tool", "summary", "payload",
            "payload_sha256", "status", "created_at", "decided_at", "expires_at", "outcome"}
        assert {c["name"] for c in insp.get_check_constraints("approvals")} == {"ck_approvals_source",
                                                                               "ck_approvals_status"}
        indexes = {i["name"]: i["column_names"] for i in insp.get_indexes("approvals")}
        assert indexes == {"ix_approvals_session_id": ["session_id"], "ix_approvals_roadmap_id": ["roadmap_id"],
                           "ix_approvals_status_created": ["status", "created_at"]}
        fks = {fk["referred_table"]: fk["options"].get("ondelete") for fk in insp.get_foreign_keys("approvals")}
        assert fks == {"tutor_sessions": "CASCADE", "roadmaps": "CASCADE"}
        downgrade(fresh_db_url, "0011")
        assert not inspect(eng).has_table("approvals")
    finally:
        eng.dispose()


def test_migration_0013_oauth(fresh_db_url):
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    from backend.tutor.db import _config

    assert "0013" in {r.revision for r in ScriptDirectory.from_config(_config(fresh_db_url)).walk_revisions()}
    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        insp = inspect(eng)
        cols = lambda table: {c["name"] for c in insp.get_columns(table)}  # noqa: E731
        assert cols("oauth_requests") == {"id_hash", "client_id", "client_name", "params", "expires_at"}
        assert cols("oauth_grants") == {"id", "client_id", "client_name", "resource", "scopes", "created_at",
                                        "last_used_at", "revoked_at"}
        assert cols("oauth_codes") == {"code_hash", "grant_id", "code_challenge", "redirect_uri",
                                       "redirect_uri_explicit", "expires_at", "used_at"}
        assert cols("oauth_tokens") == {"token_hash", "grant_id", "kind", "expires_at", "revoked_at"}
        assert {c["name"] for c in insp.get_check_constraints("oauth_tokens")} == {"ck_oauth_tokens_kind"}
        assert {i["name"]: i["column_names"] for i in insp.get_indexes("oauth_tokens")} == {
            "ix_oauth_tokens_grant": ["grant_id"]}
        for table in ("oauth_codes", "oauth_tokens"):
            fks = {fk["referred_table"]: fk["options"].get("ondelete") for fk in insp.get_foreign_keys(table)}
            assert fks == {"oauth_grants": "CASCADE"}, table
        assert insp.get_foreign_keys("oauth_requests") == []
        stamps = [c for t in ("oauth_requests", "oauth_grants", "oauth_codes", "oauth_tokens")
                  for c in insp.get_columns(t) if c["name"].endswith("_at")]
        assert len(stamps) == 8 and all(c["type"].timezone for c in stamps)  # timestamptz everywhere
        downgrade(fresh_db_url, "0012")
        assert not {"oauth_requests", "oauth_grants", "oauth_codes", "oauth_tokens"} & set(
            inspect(eng).get_table_names())
    finally:
        eng.dispose()


def test_migration_0013_creates_code_grant_index(fresh_db_url):
    from sqlalchemy import create_engine

    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        indexes = {i["name"]: i["column_names"] for i in inspect(eng).get_indexes("oauth_codes")}
        assert indexes.get("ix_oauth_codes_grant_id") == ["grant_id"]
    finally:
        eng.dispose()


def test_migration_0014_round_trip(fresh_db_url):
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    from backend.tutor.db import _config

    assert "0014" in {r.revision for r in ScriptDirectory.from_config(_config(fresh_db_url)).walk_revisions()}
    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        insp = inspect(eng)
        assert {c["name"] for c in insp.get_columns("answer_cache")} == {
            "id", "roadmap_id", "mode", "question_digest", "embedding", "embedder", "answer", "sources", "created_at"}
        assert {i["name"]: i["column_names"] for i in insp.get_indexes("answer_cache")} == {
            "ix_answer_cache_scope": ["roadmap_id", "mode", "embedder"]}
        fks = {fk["referred_table"]: fk["options"].get("ondelete") for fk in insp.get_foreign_keys("answer_cache")}
        assert fks == {"roadmaps": "CASCADE"}
        [created] = [c for c in insp.get_columns("answer_cache") if c["name"] == "created_at"]
        assert created["type"].timezone and created["default"] is not None
        downgrade(fresh_db_url, "0013")
        assert not inspect(eng).has_table("answer_cache")
        migrate(fresh_db_url)
        assert inspect(eng).has_table("answer_cache")
    finally:
        eng.dispose()


def test_migration_0015_round_trip(fresh_db_url):
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    from backend.tutor.db import _config

    script = ScriptDirectory.from_config(_config(fresh_db_url))
    assert "0015" in {r.revision for r in script.walk_revisions()}
    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        insp = inspect(eng)
        assert {c["name"] for c in insp.get_columns("ingest_events")} == {
            "id", "roadmap_id", "at", "actor", "text", "level"}
        assert {i["name"]: i["column_names"] for i in insp.get_indexes("ingest_events")} == {
            "ix_ingest_events_roadmap_id_id": ["roadmap_id", "id"]}
        fks = {fk["referred_table"]: fk["options"].get("ondelete") for fk in insp.get_foreign_keys("ingest_events")}
        assert fks == {"roadmaps": "CASCADE"}
        downgrade(fresh_db_url, "0014")
        assert not inspect(eng).has_table("ingest_events")
        migrate(fresh_db_url)
        assert inspect(eng).has_table("ingest_events")
    finally:
        eng.dispose()


def test_migration_0016_round_trip(fresh_db_url):
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    from backend.tutor.db import _config

    assert ScriptDirectory.from_config(_config(fresh_db_url)).get_current_head() == "0016"
    eng = create_engine(fresh_db_url)
    try:
        migrate(fresh_db_url)
        insp = inspect(eng)
        assert {c["name"] for c in insp.get_columns("demo_state")} == {
            "id", "budget_usd", "spent_usd", "minutes", "signin_deadline", "redeemed_at", "ends_at",
            "ticket_sha256", "pass_sha256", "seed_slug"}
        downgrade(fresh_db_url, "0015")
        assert not inspect(eng).has_table("demo_state")
        migrate(fresh_db_url)
        assert inspect(eng).has_table("demo_state")
    finally:
        eng.dispose()
