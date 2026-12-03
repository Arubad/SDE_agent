"""Export a roadmap as a seed (gzip JSON lines) and import it into an empty demo database and Qdrant.

The stream: one `{"meta": {...}}` line, then `{"table", "row"}` lines for the roadmap, its resources, documents and
sections (original primary keys, so foreign keys hold), then `{"table": "qdrant", "point": {...}}` lines. Nothing else
is ever read: no sessions, learner data, caches, OAuth or job tables. Columns are (de)serialized from their SQL types."""
from __future__ import annotations

import gzip
import json
import uuid
from datetime import datetime, timezone
from typing import BinaryIO, Iterable, Iterator

from qdrant_client import models as qm
from sqlalchemy import JSON, DateTime, Engine, Table, insert, null, select, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session

from backend.tutor.ingest.index import DENSE, SPARSE, PlatformIndex, _eq
from backend.tutor.models import Document, Resource, Roadmap, Section

BATCH = 256
ROW_TABLES = (Roadmap, Resource, Document, Section)  # insertion order: parents first


class SeedRefused(Exception):
    """The import cannot proceed (non-empty database, other embedder, malformed stream)."""


def _table(model) -> Table:
    return model.__table__


def _dump(table: Table, row: dict) -> dict:
    out = {}
    for col in table.columns:
        v = row[col.name]
        if isinstance(col.type, UUID) and v is not None:
            v = str(v)
        elif isinstance(col.type, DateTime) and v is not None:
            v = v.isoformat()
        out[col.name] = v
    return out


def _load(table: Table, row: dict) -> dict:
    out = {}
    for col in table.columns:
        v = row.get(col.name)
        if isinstance(col.type, UUID) and v is not None:
            v = uuid.UUID(v)
        elif isinstance(col.type, DateTime) and v is not None:
            v = datetime.fromisoformat(v)
        elif isinstance(col.type, JSON) and v is None:
            v = null()  # SQL NULL, not the JSON value null
        out[col.name] = v
    return out


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _vector_json(vec: dict) -> dict:
    sp = vec[SPARSE]
    return {DENSE: [float(x) for x in vec[DENSE]],
            SPARSE: {"indices": [int(i) for i in sp.indices], "values": [float(v) for v in sp.values]}}


def _points(index: PlatformIndex, roadmap_id: str) -> Iterator:
    if not index.client.collection_exists(index.collection):  # read-only: never create the collection
        return
    flt = qm.Filter(must=[_eq("roadmap_id", roadmap_id)])
    offset = None
    while True:
        pts, offset = index.client.scroll(index.collection, scroll_filter=flt, limit=BATCH, offset=offset,
                                          with_payload=True, with_vectors=True)
        yield from pts
        if offset is None:
            return


def export_seed(engine: Engine, index: PlatformIndex, slug: str, out: BinaryIO, *, embedder: str,
                exclude_urls: Iterable[str] = (), now: datetime | None = None) -> dict:
    """Write the seed for `slug` to `out` (binary, not closed). Read-only. Returns the counts."""
    prefixes = tuple(exclude_urls)
    counts = {"roadmaps": 0, "resources": 0, "documents": 0, "sections": 0, "points": 0}
    with Session(engine) as s, gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz:
        s.execute(text("SET TRANSACTION READ ONLY"))  # the source is never written
        rm = s.execute(select(Roadmap.__table__).where(Roadmap.slug == slug)).mappings().first()
        if rm is None:
            raise SeedRefused(f"No roadmap '{slug}'")
        rid = rm["id"]
        gz.write(_line({"meta": {"embedder": embedder, "exported_at": (now or datetime.now(timezone.utc)).isoformat(),
                                 "slug": slug}}))
        dropped: set[str] = set()
        for model, key in ((Roadmap, "roadmaps"), (Resource, "resources"), (Document, "documents"),
                           (Section, "sections")):
            t = _table(model)
            where = t.c.id == rid if model is Roadmap else t.c.roadmap_id == rid
            for row in s.execute(select(t).where(where).order_by(*t.primary_key.columns)).mappings():
                if model is Document and prefixes and row["url"].startswith(prefixes):
                    dropped.add(str(row["id"]))
                    continue
                if model is Section and str(row["document_id"]) in dropped:
                    continue
                gz.write(_line({"table": t.name, "row": _dump(t, row)}))
                counts[key] += 1
        for p in _points(index, str(rid)):
            if (p.payload or {}).get("document_id") in dropped:
                continue
            gz.write(_line({"table": "qdrant", "point": {"id": str(p.id), "vector": _vector_json(p.vector),
                                                          "payload": p.payload}}))
            counts["points"] += 1
    return counts


def _point(d: dict) -> qm.PointStruct:
    sp = d["vector"][SPARSE]
    return qm.PointStruct(id=d["id"], payload=d["payload"], vector={
        DENSE: d["vector"][DENSE], SPARSE: qm.SparseVector(indices=sp["indices"], values=sp["values"])})


def import_seed(engine: Engine, index: PlatformIndex, inp: BinaryIO, *, embedder: str) -> dict:
    """Load a seed into an empty database and Qdrant. Raises SeedRefused if a roadmap exists or the embedder differs."""
    counts = {"roadmaps": 0, "resources": 0, "documents": 0, "sections": 0, "points": 0}
    tables = {_table(m).name: _table(m) for m in ROW_TABLES}
    with gzip.GzipFile(fileobj=inp, mode="rb") as gz:
        lines = (json.loads(raw) for raw in gz if raw.strip())
        first = next(lines, None)
        if not first or "meta" not in first:
            raise SeedRefused("The seed stream has no meta line")
        if first["meta"].get("embedder") != embedder:
            raise SeedRefused(f"The seed was built with embedder '{first['meta'].get('embedder')}', "
                              f"this app uses '{embedder}'")
        with Session(engine) as s:
            if s.execute(select(Roadmap.id).limit(1)).first() is not None:
                raise SeedRefused("The database already has a roadmap; the seed imports into an empty one only")
            batch: list = []
            try:
                for item in lines:
                    if item.get("table") == "qdrant":
                        if not batch:
                            s.flush()  # rows first, then vectors
                            index.ensure()
                        batch.append(_point(item["point"]))
                        if len(batch) >= BATCH:
                            index.client.upsert(index.collection, points=batch, wait=True)
                            counts["points"] += len(batch)
                            batch = []
                        continue
                    t = tables[item["table"]]
                    s.execute(insert(t).values(**_load(t, item["row"])))
                    counts[t.name] += 1
                if batch:
                    index.client.upsert(index.collection, points=batch, wait=True)
                    counts["points"] += len(batch)
                s.commit()
            except BaseException:
                s.rollback()
                raise
    return counts


def visitor_roadmaps(session: Session, seed_slug: str | None) -> list[dict]:
    """The roadmaps other than the seed, with their resource and chunk (section) counts."""
    from sqlalchemy import func

    res = dict(session.execute(select(Resource.roadmap_id, func.count()).group_by(Resource.roadmap_id)).all())
    chunks = dict(session.execute(select(Section.roadmap_id, func.count()).group_by(Section.roadmap_id)).all())
    stmt = select(Roadmap).order_by(Roadmap.created_at, Roadmap.slug)
    return [{"slug": r.slug, "title": r.title, "status": r.status, "resources": res.get(r.id, 0),
             "chunks": chunks.get(r.id, 0)}
            for r in session.scalars(stmt) if r.slug != seed_slug]
