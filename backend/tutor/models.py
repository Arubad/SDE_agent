"""SQLAlchemy models for the tutor platform."""
from __future__ import annotations

import uuid
from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Roadmap(Base):
    """`status`: draft -> parsed -> ingesting -> finalizing -> ready | ready_with_gaps | failed.
    `spec` holds the RoadmapSpec JSON."""

    __tablename__ = "roadmaps"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_text: Mapped[str] = mapped_column(Text, nullable=False)
    spec: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft", server_default="draft")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


def _roadmap_fk() -> ForeignKey:
    return ForeignKey("roadmaps.id", ondelete="CASCADE")


class Resource(Base):
    """A resource from the roadmap spec.

    `kind`: video|playlist|doc|article|course_site|interactive|pdf|repo|other.
    `status` is free text, no DB constraint; values include pending, ingesting, done, partial, linked_only,
    skipped, failed, and for suggestions `proposed` (awaiting the user) and `dismissed`.
    `proposed_by` is `agent` or `user` for suggested resources (None for the roadmap's own); `meta.replaced`
    lists URLs the recovery agent replaced.
    """

    __tablename__ = "resources"
    __table_args__ = (UniqueConstraint("roadmap_id", "key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)  # the resource id in the spec
    stage_id: Mapped[str] = mapped_column(Text, nullable=False)
    skill_ids: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    focus: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending", server_default="pending")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    stats: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")  # pages, videos, chunks
    meta: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    proposed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposal_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Job(Base):
    """A durable queue job. `status` (free text): queued|running|done|failed|dead|superseded (a dead job whose
    resource URL the recovery agent replaced; terminal, not reported). `key` is unique (idempotency)."""

    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_status_not_before", "status", "not_before"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    not_before: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    parent_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("jobs.id"), nullable=True)
    locked_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Document(Base):
    """A fetched document. `kind`: page|video|pdf|repo_file. `status` (free text): ok, skipped, failed,
    linked_only, ... (later tasks may add more); `reason` explains non-ok states."""

    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("roadmap_id", "url"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("resources.id", ondelete="CASCADE"), nullable=True
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    content_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    markdown: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    meta: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="ok", server_default="ok")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)  # a card summary (videos)


class Section(Base):
    """A retrievable chunk of a document. `id` is a stable text id; `path` is the heading breadcrumb;
    `start_s`/`end_s` are set for video transcripts."""

    __tablename__ = "sections"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    skill_ids: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    path: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    start_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    end_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    ord: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    quiz: Mapped[list | None] = mapped_column(JSONB, nullable=True)  # starter questions


class HttpCache(Base):
    __tablename__ = "http_cache"

    url: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[int] = mapped_column(Integer, nullable=False)
    headers: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    body: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_modified: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AgentAction(Base):
    """One ingestion-agent tool call (or, with `tool="run"`, one run: `args` = {stop, steps, actions}, `summary`
    = the final notes). `mode`: plan|recover; `outcome`: ok|refused|error. `cost_usd` holds the run's model cost on
    its `run` row, so the per-roadmap budget is the sum over the roadmap's rows."""

    __tablename__ = "agent_actions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    args: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class IngestEvent(Base):
    """One line of the live ingestion feed: what an ingestion step did, in plain words. `actor`: see
    `ingest.feed.ACTORS`; `level`: info|ok|warn|error. Append-only; rows go with their roadmap."""

    __tablename__ = "ingest_events"
    __table_args__ = (Index("ix_ingest_events_roadmap_id_id", "roadmap_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    level: Mapped[str] = mapped_column(Text, nullable=False, default="info", server_default="info")


class DemoState(Base):
    """The single row of a live demo; no row means this is not a demo. Only hashes of the ticket and pass are kept."""

    __tablename__ = "demo_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_demo_state_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    budget_usd: Mapped[float] = mapped_column(Numeric(8, 4), nullable=False)
    spent_usd: Mapped[float] = mapped_column(Numeric(10, 6), nullable=False, default=0, server_default="0")
    minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    signin_deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ticket_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    pass_sha256: Mapped[str | None] = mapped_column(Text)
    seed_slug: Mapped[str] = mapped_column(Text, nullable=False)


class McpServerState(Base):
    """A per-server on/off override; no row means the registry's `enabled_default` applies."""

    __tablename__ = "mcp_servers"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LearnerSettings(Base):
    """Singleton row (id=1). `consent_*` null means the learner has not been asked yet."""

    __tablename__ = "learner_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    consent_personal: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    consent_raw_messages: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False, default=90, server_default="90")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SkillProgress(Base):
    """Per-skill learning progress; always kept, whatever the consent."""

    __tablename__ = "skill_progress"
    __table_args__ = (CheckConstraint("mastery >= 0 AND mastery <= 1", name="ck_skill_progress_mastery"),)

    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), primary_key=True)
    skill_id: Mapped[str] = mapped_column(Text, primary_key=True)
    mastery: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    weak_spots: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    next_review_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unlock_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LearnerFact(Base):
    """A semantic fact about the learner. `roadmap_id` null = about the learner in general. `embedding` has no
    fixed dimension; `embedder` names the model that made it, and searches only compare the same embedder."""

    __tablename__ = "learner_facts"
    __table_args__ = (CheckConstraint("kind IN ('fact', 'preference', 'goal')", name="ck_learner_facts_kind"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    roadmap_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding = mapped_column(Vector(), nullable=False)
    embedder: Mapped[str] = mapped_column(Text, nullable=False)
    provenance: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class McpIdempotency(Base):
    """A claimed MCP write. `result` is null while the call runs; a failed call deletes its claim. `claim_token`
    names the current holder: only that holder may store a result or release the claim."""

    __tablename__ = "mcp_idempotency"

    tool: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    args_hash: Mapped[str] = mapped_column(Text, nullable=False)
    claim_token: Mapped[str] = mapped_column(Text, nullable=False)
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TutorSession(Base):
    """A tutor conversation. `mode`: tutor|qa. `status`: active|ended. `curated_at` is set once memory curation
    has run; `raw_kept` says the raw messages were kept (consent). `last_turn_at`: when the last turn finished (the
    retention loop ends sessions idle since then, or since `started_at`, R19)."""

    __tablename__ = "tutor_sessions"
    __table_args__ = (
        CheckConstraint("mode IN ('tutor', 'qa')", name="ck_tutor_sessions_mode"),
        CheckConstraint("status IN ('active', 'ended')", name="ck_tutor_sessions_status"),
        Index("uq_tutor_sessions_one_active", "roadmap_id", unique=True, postgresql_where=text("status = 'active'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active", server_default="active")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_turn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    curated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw_kept: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), nullable=False, default=0, server_default="0")
    skills: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    mastery_changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")


class Approval(Base):
    """One approval card the tutor showed (A1). `id` is the card id. `source`: ask_tool (the card names a gated
    tool) | replan. `payload` is the card payload redacted; `payload_sha256` is the hash of the payload as shown.
    `status`: pending -> approved | declined | expired (by age: outcome `{"reason": "timeout"}`; abandoned by a new
    turn: `{"reason": "abandoned"}`). `outcome` of a decided card: how the resumed turn ended."""

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint("source IN ('ask_tool', 'replan')", name="ck_approvals_source"),
        CheckConstraint("status IN ('pending', 'approved', 'declined', 'expired')", name="ck_approvals_status"),
        Index("ix_approvals_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tutor_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False, index=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    agent: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    tool: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending", server_default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class StudySettings(Base):
    """Per-roadmap study preferences. `weekly_hours` null means the spec's value, else 5. `study_days` are
    weekday numbers, Monday = 0."""

    __tablename__ = "study_settings"

    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), primary_key=True)
    weekly_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    session_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=45, server_default="45")
    study_days: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=lambda: [0, 1, 2, 3, 4], server_default="[0,1,2,3,4]"
    )
    deadline: Mapped[date | None] = mapped_column(Date, nullable=True)
    study_time: Mapped[str] = mapped_column(Text, nullable=False, default="19:00", server_default="19:00")
    timezone: Mapped[str] = mapped_column(Text, nullable=False, default="UTC", server_default="UTC")


class StudyPlan(Base):
    """A versioned study plan. `status`: active|proposed|superseded."""

    __tablename__ = "study_plans"
    __table_args__ = (
        UniqueConstraint("roadmap_id", "version"),
        CheckConstraint("status IN ('active', 'proposed', 'superseded')", name="ck_study_plans_status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    plan: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LlmMemo(Base):
    """A memoised deterministic model response, keyed by a hash of the model and the inputs."""

    __tablename__ = "llm_memo"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    response: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AnswerCache(Base):
    """A qa-mode answer kept for repeat questions (D12, `tutor/answer_cache.py`). The question itself is not kept
    (D3): `question_digest` is the sha256 hex of its normalized, redacted form and `embedding` (no fixed dimension)
    that form's vector, made by `embedder`. A lookup hits only a row of the same roadmap, mode, embedder and digest
    (exact repeats); the embedding is kept for a future semantic matcher and is not compared.
    `sources` are the answer's roadmap sources, as the reply event carries them."""

    __tablename__ = "answer_cache"
    __table_args__ = (Index("ix_answer_cache_scope", "roadmap_id", "mode", "embedder"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    roadmap_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _roadmap_fk(), nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    question_digest: Mapped[str] = mapped_column(Text, nullable=False)
    embedding = mapped_column(Vector(), nullable=False)
    embedder: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    sources: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


def _grant_fk() -> ForeignKey:
    return ForeignKey("oauth_grants.id", ondelete="CASCADE")


class OAuthRequest(Base):
    """A pending consent request (A3): the `/authorize` parameters kept while the learner logs in and consents.
    `id_hash` is the sha256 of the raw request id the consent page carries; single use, 600 s. `params`:
    redirect_uri, redirect_uri_provided_explicitly, code_challenge, state, scopes, resource."""

    __tablename__ = "oauth_requests"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    client_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OAuthGrant(Base):
    """What the learner consented to: one client, one MCP server URL (`resource`, RFC 8707), its `scopes`.
    Revoking it (`revoked_at`) kills every code and token issued under it."""

    __tablename__ = "oauth_grants"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    client_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    resource: Mapped[str] = mapped_column(Text, nullable=False)
    scopes: Mapped[list] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthCode(Base):
    """An authorization code (PKCE S256), stored as the sha256 of the raw code. Single use (`used_at`), 300 s."""

    __tablename__ = "oauth_codes"

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    grant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _grant_fk(), nullable=False, index=True)
    code_challenge: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri_explicit: Mapped[bool] = mapped_column(Boolean, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthToken(Base):
    """An access (3600 s) or refresh (30 days, rotated on every use) token, stored as the sha256 of the raw token.
    `kind`: access|refresh."""

    __tablename__ = "oauth_tokens"
    __table_args__ = (
        CheckConstraint("kind IN ('access', 'refresh')", name="ck_oauth_tokens_kind"),
        Index("ix_oauth_tokens_grant", "grant_id"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    grant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _grant_fk(), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
