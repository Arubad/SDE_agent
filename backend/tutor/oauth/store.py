"""The OAuth store (A3, P5-P7): consent requests, grants, authorization codes and tokens in Postgres.

- Every secret (request id, code, token) is `secrets.token_urlsafe(32)`, returned once to the caller and stored only
  as its sha256 hex digest. Every lookup is by that digest, so no raw value is ever compared or kept.
- Lifetimes (P7): pending consent requests 600 s, codes 300 s, access tokens 3600 s, refresh tokens 30 days.
  Expiry is checked in SQL against `now()` (the database clock).
- A grant is one client's consent for one MCP server URL (`resource`) and its scopes. Revoking it kills every code
  and token issued under it; codes and tokens go with it on delete.
- A refresh token rotates on every use. Presenting one that was rotated out (or otherwise revoked) revokes its whole
  grant (reuse detection), in `load_refresh` as well as `rotate_refresh`: the `mcp` SDK token endpoint loads the
  refresh token first and answers `invalid_grant` itself when the load returns None.
- Likewise an authorization code presented again after its exchange revokes its grant (`load_code`,
  `exchange_code`).
- `expires_at` values handed back are Unix seconds (int), the shape the `mcp` SDK's token models take.
- `purge_expired` (a retention step) deletes what can no longer be used. Used codes are kept a day for replay
  detection, rotated-out tokens until their own expiry (so refresh-token reuse is detected for a token's whole
  lifetime), and dead grants 30 days.
- Nothing here logs.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, exists, func, insert, or_, select, update
from sqlalchemy.engine import Connection, Engine

from backend.tutor.models import OAuthCode, OAuthGrant, OAuthRequest, OAuthToken

REQUEST_TTL_S = 600
CODE_TTL_S = 300
ACCESS_TTL_S = 3600
REFRESH_TTL_S = 30 * 86400
LAST_USED_EVERY_S = 60
PURGE_KEEP_USED = timedelta(days=1)  # used codes: replay detection
PURGE_KEEP_GRANT = timedelta(days=30)  # revoked or long-dead grants


class InvalidGrant(Exception):
    """The authorization code is unknown, used, expired, or its grant is revoked."""


def _new() -> str:
    return secrets.token_urlsafe(32)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def _usable(raw) -> bool:
    return isinstance(raw, str) and bool(raw)


def _after(seconds: int):
    return func.now() + timedelta(seconds=seconds)


def _epoch(when: datetime) -> int:
    return int(when.timestamp())


# ---- consent requests ----------------------------------------------------------------------------------------------
def create_request(engine: Engine, client_id: str, client_name: str | None, params: dict,
                   expires_at: int | None = None) -> str:
    """Keep an `/authorize` request while the learner logs in and consents. Returns the raw request id.

    `expires_at` (Unix seconds, from `take_request`) carries a taken request's deadline over to its re-created
    copy, so re-creating never extends its life; it is capped at the usual 600 s from now."""
    raw = _new()
    deadline = _after(REQUEST_TTL_S)
    if expires_at is not None:
        deadline = func.least(func.to_timestamp(int(expires_at)), deadline)
    with engine.begin() as conn:
        conn.execute(insert(OAuthRequest).values(id_hash=_hash(raw), client_id=client_id, client_name=client_name,
                                                 params=params, expires_at=deadline))
    return raw


def load_request(engine: Engine, raw_id: str) -> dict | None:
    """Read a live request without using it up (the consent page shows it). The shape `take_request` returns, or
    None if it is missing or expired."""
    if not _usable(raw_id):
        return None
    stmt = (select(OAuthRequest.client_id, OAuthRequest.client_name, OAuthRequest.params)
            .where(OAuthRequest.id_hash == _hash(raw_id), OAuthRequest.expires_at > func.now()))
    with engine.connect() as conn:
        row = conn.execute(stmt).one_or_none()
    if row is None:
        return None
    return {"client_id": row.client_id, "client_name": row.client_name, "params": row.params}


def take_request(engine: Engine, raw_id: str) -> dict | None:
    """Single use: the row is deleted whatever its age. `{"client_id", "client_name", "params", "expires_at"}`
    (`expires_at` in Unix seconds, for `create_request` to carry forward), or None if it is missing or expired."""
    if not _usable(raw_id):
        return None
    stmt = (delete(OAuthRequest).where(OAuthRequest.id_hash == _hash(raw_id))
            .returning(OAuthRequest.client_id, OAuthRequest.client_name, OAuthRequest.params,
                       OAuthRequest.expires_at, (OAuthRequest.expires_at > func.now()).label("live")))
    with engine.begin() as conn:
        row = conn.execute(stmt).one_or_none()
    if row is None or not row.live:
        return None
    return {"client_id": row.client_id, "client_name": row.client_name, "params": row.params,
            "expires_at": _epoch(row.expires_at)}


# ---- grants and codes ----------------------------------------------------------------------------------------------
def _insert_grant(conn: Connection, client_id: str, client_name: str | None, resource: str,
                  scopes: list[str]) -> uuid.UUID:
    grant_id = uuid.uuid4()
    conn.execute(insert(OAuthGrant).values(id=grant_id, client_id=client_id, client_name=client_name,
                                           resource=resource, scopes=list(scopes)))
    return grant_id


def _insert_code(conn: Connection, grant_id: uuid.UUID, code_challenge: str, redirect_uri: str,
                 redirect_uri_explicit: bool) -> str:
    raw = _new()
    conn.execute(insert(OAuthCode).values(
        code_hash=_hash(raw), grant_id=grant_id, code_challenge=code_challenge, redirect_uri=redirect_uri,
        redirect_uri_explicit=bool(redirect_uri_explicit), expires_at=_after(CODE_TTL_S)))
    return raw


def create_grant(engine: Engine, client_id: str, client_name: str | None, resource: str,
                 scopes: list[str]) -> uuid.UUID:
    with engine.begin() as conn:
        return _insert_grant(conn, client_id, client_name, resource, scopes)


def issue_code(engine: Engine, grant_id: uuid.UUID, code_challenge: str, redirect_uri: str,
               redirect_uri_explicit: bool) -> str:
    """A single-use authorization code for the grant. Returns the raw code."""
    with engine.begin() as conn:
        return _insert_code(conn, grant_id, code_challenge, redirect_uri, redirect_uri_explicit)


def create_grant_and_code(engine: Engine, client_id: str, client_name: str | None, resource: str, scopes: list[str],
                          code_challenge: str, redirect_uri: str, redirect_uri_explicit: bool) -> str:
    """A grant and its first code in one transaction (a failed code insert leaves no grant). Returns the raw code."""
    with engine.begin() as conn:
        grant_id = _insert_grant(conn, client_id, client_name, resource, scopes)
        return _insert_code(conn, grant_id, code_challenge, redirect_uri, redirect_uri_explicit)


def _revoke_if_replayed(conn: Connection, raw: str) -> None:
    """A code presented again after its exchange revokes its grant (OAuth 2.1: the tokens issued from it may be in
    the wrong hands)."""
    grant_id = conn.execute(select(OAuthCode.grant_id).where(OAuthCode.code_hash == _hash(raw),
                                                             OAuthCode.used_at.is_not(None))).scalar_one_or_none()
    if grant_id is not None:
        _revoke_grant(conn, grant_id)


def load_code(engine: Engine, raw: str) -> dict | None:
    """`{"grant_id", "client_id", "scopes", "resource", "code_challenge", "redirect_uri", "redirect_uri_explicit",
    "expires_at"}`, or None if the code is unknown, used, expired or its grant is revoked. A used code (a replay)
    also revokes its grant: the `mcp` SDK token endpoint loads the code first and answers `invalid_grant` itself."""
    if not _usable(raw):
        return None
    stmt = (select(OAuthCode.grant_id, OAuthCode.code_challenge, OAuthCode.redirect_uri,
                   OAuthCode.redirect_uri_explicit, OAuthCode.expires_at,
                   OAuthGrant.client_id, OAuthGrant.scopes, OAuthGrant.resource)
            .join(OAuthGrant, OAuthGrant.id == OAuthCode.grant_id)
            .where(OAuthCode.code_hash == _hash(raw), OAuthCode.used_at.is_(None),
                   OAuthCode.expires_at > func.now(), OAuthGrant.revoked_at.is_(None)))
    with engine.begin() as conn:
        row = conn.execute(stmt).one_or_none()
        if row is None:
            _revoke_if_replayed(conn, raw)
            return None
    return {"grant_id": row.grant_id, "client_id": row.client_id, "scopes": list(row.scopes),
            "resource": row.resource, "code_challenge": row.code_challenge, "redirect_uri": row.redirect_uri,
            "redirect_uri_explicit": row.redirect_uri_explicit, "expires_at": _epoch(row.expires_at)}


def exchange_code(engine: Engine, raw: str) -> dict:
    """Mark the code used and issue an access and a refresh token. Raises `InvalidGrant` when the code cannot be
    exchanged (unknown, used, expired, or its grant revoked). A used code (a replay) also revokes its grant; of two
    concurrent exchanges one wins and the other, a replay, then revokes the winner's grant."""
    if not _usable(raw):
        raise InvalidGrant()
    live_grants = select(OAuthGrant.id).where(OAuthGrant.revoked_at.is_(None))
    stmt = (update(OAuthCode)
            .where(OAuthCode.code_hash == _hash(raw), OAuthCode.used_at.is_(None),
                   OAuthCode.expires_at > func.now(), OAuthCode.grant_id.in_(live_grants))
            .values(used_at=func.now()).returning(OAuthCode.grant_id))
    with engine.begin() as conn:
        grant_id = conn.execute(stmt).scalar_one_or_none()
        if grant_id is not None:
            return _issue_pair(conn, grant_id)
        _revoke_if_replayed(conn, raw)  # committed with this block, before the refusal
    raise InvalidGrant()


def _issue_pair(conn: Connection, grant_id: uuid.UUID) -> dict:
    grant = conn.execute(select(OAuthGrant.scopes, OAuthGrant.resource).where(OAuthGrant.id == grant_id)).one()
    access, refresh = _new(), _new()
    conn.execute(insert(OAuthToken).values([
        {"token_hash": _hash(access), "grant_id": grant_id, "kind": "access", "expires_at": _after(ACCESS_TTL_S)},
        {"token_hash": _hash(refresh), "grant_id": grant_id, "kind": "refresh",
         "expires_at": _after(REFRESH_TTL_S)},
    ]))
    return {"access_token": access, "refresh_token": refresh, "expires_in": ACCESS_TTL_S,
            "scopes": list(grant.scopes), "resource": grant.resource, "grant_id": grant_id}


# ---- refresh tokens ------------------------------------------------------------------------------------------------
def _live_refresh(conn: Connection, raw: str):
    """The refresh token's row (locked) if it can be used. A revoked one revokes its whole grant (reuse
    detection); an unknown, expired or grant-revoked one is just refused."""
    if not _usable(raw):
        return None
    stmt = (select(OAuthToken.grant_id, OAuthToken.token_hash, OAuthToken.expires_at, OAuthToken.revoked_at,
                   (OAuthToken.expires_at > func.now()).label("live"),
                   OAuthGrant.client_id, OAuthGrant.scopes, OAuthGrant.resource,
                   OAuthGrant.revoked_at.label("grant_revoked_at"))
            .join(OAuthGrant, OAuthGrant.id == OAuthToken.grant_id)
            .where(OAuthToken.token_hash == _hash(raw), OAuthToken.kind == "refresh")
            .with_for_update(of=OAuthToken))
    row = conn.execute(stmt).one_or_none()
    if row is None or row.grant_revoked_at is not None:
        return None
    if row.revoked_at is not None:
        _revoke_grant(conn, row.grant_id)
        return None
    return row if row.live else None


def load_refresh(engine: Engine, raw: str) -> dict | None:
    """`{"grant_id", "client_id", "scopes", "resource", "expires_at"}` for a usable refresh token, else None.
    A rotated-out (revoked) token revokes the whole grant."""
    with engine.begin() as conn:
        row = _live_refresh(conn, raw)
    if row is None:
        return None
    return {"grant_id": row.grant_id, "client_id": row.client_id, "scopes": list(row.scopes),
            "resource": row.resource, "expires_at": _epoch(row.expires_at)}


def rotate_refresh(engine: Engine, raw: str) -> dict | None:
    """Revoke a usable refresh token and issue a new pair (the shape `exchange_code` returns). A rotated-out
    (revoked) token revokes the whole grant and gets None; so does an unknown or expired one (without revoking)."""
    with engine.begin() as conn:
        row = _live_refresh(conn, raw)
        if row is None:
            return None
        conn.execute(update(OAuthToken).where(OAuthToken.token_hash == row.token_hash)
                     .values(revoked_at=func.now()))
        return _issue_pair(conn, row.grant_id)


# ---- access tokens, revocation, listing ----------------------------------------------------------------------------
def verify_access(engine: Engine, raw: str) -> dict | None:
    """`{"grant_id", "client_id", "scopes", "resource", "expires_at"}`, or None if the token is unknown, not an
    access token, expired, revoked or its grant is revoked. Stamps the grant's `last_used_at`, at most once a
    minute."""
    if not _usable(raw):
        return None
    stmt = (select(OAuthToken.grant_id, OAuthToken.expires_at, OAuthGrant.client_id, OAuthGrant.scopes,
                   OAuthGrant.resource)
            .join(OAuthGrant, OAuthGrant.id == OAuthToken.grant_id)
            .where(OAuthToken.token_hash == _hash(raw), OAuthToken.kind == "access",
                   OAuthToken.revoked_at.is_(None), OAuthToken.expires_at > func.now(),
                   OAuthGrant.revoked_at.is_(None)))
    with engine.begin() as conn:
        row = conn.execute(stmt).one_or_none()
        if row is None:
            return None
        stale = func.now() - timedelta(seconds=LAST_USED_EVERY_S)
        conn.execute(update(OAuthGrant)
                     .where(OAuthGrant.id == row.grant_id,
                            or_(OAuthGrant.last_used_at.is_(None), OAuthGrant.last_used_at <= stale))
                     .values(last_used_at=func.now()))
    return {"grant_id": row.grant_id, "client_id": row.client_id, "scopes": list(row.scopes),
            "resource": row.resource, "expires_at": _epoch(row.expires_at)}


def _revoke_grant(conn: Connection, grant_id: uuid.UUID) -> bool:
    changed = conn.execute(update(OAuthGrant).where(OAuthGrant.id == grant_id, OAuthGrant.revoked_at.is_(None))
                           .values(revoked_at=func.now()).returning(OAuthGrant.id)).first() is not None
    conn.execute(update(OAuthToken).where(OAuthToken.grant_id == grant_id, OAuthToken.revoked_at.is_(None))
                 .values(revoked_at=func.now()))
    return changed


def revoke_token(engine: Engine, raw: str) -> None:
    """Revoke the token's whole grant: the access token and its refresh token together, whichever is given (as the
    `mcp` SDK's `revoke_token` asks). An unknown token does nothing."""
    if not _usable(raw):
        return
    with engine.begin() as conn:
        grant_id = conn.execute(select(OAuthToken.grant_id)
                                .where(OAuthToken.token_hash == _hash(raw))).scalar_one_or_none()
        if grant_id is not None:
            _revoke_grant(conn, grant_id)


def list_grants(engine: Engine) -> list[dict]:
    """Active grants, newest first: not revoked, and with a token or an unused code that still works.
    `{"id", "client_id", "client_name", "resource", "scopes", "created_at", "last_used_at"}`."""
    live_token = exists().where(OAuthToken.grant_id == OAuthGrant.id, OAuthToken.revoked_at.is_(None),
                                OAuthToken.expires_at > func.now())
    live_code = exists().where(OAuthCode.grant_id == OAuthGrant.id, OAuthCode.used_at.is_(None),
                               OAuthCode.expires_at > func.now())
    stmt = (select(OAuthGrant.id, OAuthGrant.client_id, OAuthGrant.client_name, OAuthGrant.resource,
                   OAuthGrant.scopes, OAuthGrant.created_at, OAuthGrant.last_used_at)
            .where(OAuthGrant.revoked_at.is_(None), or_(live_token, live_code))
            .order_by(OAuthGrant.created_at.desc()))
    with engine.connect() as conn:
        rows = conn.execute(stmt).all()
    return [{"id": r.id, "client_id": r.client_id, "client_name": r.client_name, "resource": r.resource,
             "scopes": list(r.scopes), "created_at": r.created_at, "last_used_at": r.last_used_at} for r in rows]


def purge_expired(engine: Engine) -> dict[str, int]:
    """Delete OAuth rows that can no longer be used (a retention step; database time only), in one transaction:

    - grants revoked over 30 days ago, or with no token and no unused code that was live in the last 30 days, and
      neither created nor used in the last 30 days (their codes and tokens go with them);
    - consent requests past `expires_at`;
    - codes expired or used over a day ago;
    - tokens past their own `expires_at`, revoked or not: a rotated-out refresh token is kept until then, so
      presenting it still revokes its grant (reuse detection).
    A live grant, token, code or request is never touched. Returns how many rows of each were deleted."""
    grant_cutoff, used_cutoff = func.now() - PURGE_KEEP_GRANT, func.now() - PURGE_KEEP_USED
    token_live_lately = exists().where(
        OAuthToken.grant_id == OAuthGrant.id, OAuthToken.expires_at > grant_cutoff,
        or_(OAuthToken.revoked_at.is_(None), OAuthToken.revoked_at > grant_cutoff))
    code_live_lately = exists().where(
        OAuthCode.grant_id == OAuthGrant.id, OAuthCode.expires_at > grant_cutoff,
        or_(OAuthCode.used_at.is_(None), OAuthCode.used_at > grant_cutoff))
    dead_grant = or_(
        OAuthGrant.revoked_at < grant_cutoff,
        and_(~token_live_lately, ~code_live_lately, OAuthGrant.created_at < grant_cutoff,
             or_(OAuthGrant.last_used_at.is_(None), OAuthGrant.last_used_at < grant_cutoff)))
    with engine.begin() as conn:
        counts = {"grants": conn.execute(delete(OAuthGrant).where(dead_grant)).rowcount}
        counts["requests"] = conn.execute(delete(OAuthRequest).where(OAuthRequest.expires_at <= func.now())).rowcount
        counts["codes"] = conn.execute(delete(OAuthCode).where(
            or_(OAuthCode.expires_at < used_cutoff, OAuthCode.used_at < used_cutoff))).rowcount
        counts["tokens"] = conn.execute(delete(OAuthToken).where(OAuthToken.expires_at <= func.now())).rowcount
    return counts


def revoke_grant(engine: Engine, grant_id: uuid.UUID | str) -> bool:
    """Revoke the grant and every token under it. True if it was active (not already revoked)."""
    try:
        gid = grant_id if isinstance(grant_id, uuid.UUID) else uuid.UUID(str(grant_id))
    except ValueError:
        return False
    with engine.begin() as conn:
        return _revoke_grant(conn, gid)
