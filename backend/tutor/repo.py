"""Roadmap persistence. ValueError messages are shown to users by the API."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.tutor.demo.state import DEMO_LIMIT_MESSAGE, DemoLimit
from backend.tutor.models import DemoState, Roadmap

SLUG_RE = r"^[a-z0-9][a-z0-9-]{1,62}$"
MAX_SOURCE_CHARS = 200_000


class DuplicateRoadmap(Exception):
    pass


def create_roadmap(session: Session, *, slug: str, title: str, source_text: str) -> Roadmap:
    if not re.fullmatch(SLUG_RE, slug):
        raise ValueError(
            "Slug must be 2-63 characters: lowercase letters, digits and hyphens, "
            "starting with a letter or digit."
        )
    if not title or not title.strip():
        raise ValueError("Title must not be empty.")
    if len(source_text) > MAX_SOURCE_CHARS:
        raise ValueError(
            f"Source text is too long: {len(source_text):,} characters (the limit is {MAX_SOURCE_CHARS:,})."
        )
    for label, value in (("Title", title), ("Source text", source_text)):
        if "\x00" in value:
            raise ValueError(f"{label} must not contain NUL (null) characters.")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"{label} contains characters that cannot be stored as valid text.") from None
    # In a demo, the row lock serialises concurrent creates so only one new roadmap gets in (no row: no lock).
    demo_seed = session.scalar(select(DemoState.seed_slug).where(DemoState.id == 1).with_for_update())
    if demo_seed is not None and session.scalar(select(Roadmap.id).where(Roadmap.slug != demo_seed).limit(1)):
        raise DemoLimit(DEMO_LIMIT_MESSAGE)
    roadmap = Roadmap(slug=slug, title=title.strip(), source_text=source_text)
    session.add(roadmap)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise DuplicateRoadmap(f"A roadmap with the slug '{slug}' already exists.") from exc
    return roadmap


def list_roadmaps(session: Session) -> list[Roadmap]:
    return list(session.scalars(select(Roadmap).order_by(Roadmap.created_at.desc(), Roadmap.id)))


def get_roadmap_by_slug(session: Session, slug: str, *, lock: bool = False) -> Roadmap | None:
    """Fetch by slug; `lock=True` takes a row lock (FOR UPDATE) so state transitions on one roadmap serialise."""
    stmt = select(Roadmap).where(Roadmap.slug == slug)
    if lock:
        stmt = stmt.with_for_update()
    return session.scalars(stmt).first()
