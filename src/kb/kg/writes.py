"""Write verbs for the knowledge graph.

All writes are append-only or status/invalidation updates: nothing here issues a
hard ``DELETE``. Every claim and episode carries provenance (a ``source`` row),
nullable valid-time bounds, an access label (default ``private``) and confidence.
Supersession and invalidation close old claims without removing their history.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .embed import embed_text
from .importer import parse_dt, sha256_text, stable_id
from .schema import ACCESS_LEVELS, VALID_KINDS

ZERO_UUID = "00000000-0000-0000-0000-000000000000"
CLAIM_STATUSES = ("active", "candidate", "rejected", "superseded")


def _require_access(value: str | None) -> str:
    access = value or "private"
    if access not in ACCESS_LEVELS:
        raise ValueError(f"invalid access label: {access!r}")
    return access


def _require_kind(kind: str | None, default: str = "Topic") -> str:
    if kind is None:
        return default
    if kind not in VALID_KINDS:
        raise ValueError(f"unknown entity kind: {kind!r}")
    return kind


def _require_confidence(value: Any) -> float:
    conf = float(value)
    if not 0.0 <= conf <= 1.0:
        raise ValueError("confidence must be between 0 and 1")
    return conf


def _require_status(value: str | None) -> str:
    status = value or "active"
    if status not in CLAIM_STATUSES:
        raise ValueError(f"invalid claim status: {status!r}")
    return status


def _strict_access(a: str, b: str) -> str:
    rank = {"public": 0, "private": 1, "restricted": 2}
    return a if rank.get(a, 1) >= rank.get(b, 1) else b


def _norm(value: str) -> str:
    return (value or "").strip().casefold()


def _entity_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "kind": row["kind"],
        "name": row["name"],
        "aliases": list(row.get("aliases") or []),
        "props": row.get("props") or {},
        "access": row["access"],
    }


def upsert_alias(
    conn: psycopg.Connection,
    alias: str,
    entity_id: str | None,
    *,
    kind: str,
    source: str = "kg",
    ord: int = 0,
    status: str = "resolved",
    overwrite: bool = False,
) -> None:
    """Insert/refresh an alias row. Existing resolved aliases are kept unless overwrite."""
    alias = (alias or "").strip()
    if not alias:
        return
    norm = _norm(alias)
    if overwrite:
        conn.execute(
            """
            insert into alias (alias_norm, kind, alias, entity_id, source, ord, status)
            values (%s, %s, %s, %s, %s, %s, %s)
            on conflict (alias_norm, kind, source) do update set
              alias = excluded.alias,
              entity_id = excluded.entity_id,
              ord = excluded.ord,
              status = excluded.status,
              updated_at = now()
            """,
            (norm, kind, alias, entity_id, source, ord, status),
        )
        return
    conn.execute(
        """
        insert into alias (alias_norm, kind, alias, entity_id, source, ord, status)
        values (%s, %s, %s, %s, %s, %s, %s)
        on conflict (alias_norm, kind, source) do update set
          alias = excluded.alias,
          entity_id = excluded.entity_id,
          ord = excluded.ord,
          status = excluded.status,
          updated_at = now()
        where alias.entity_id is null
           or alias.status <> 'resolved'
           or alias.entity_id = excluded.entity_id
        """,
        (norm, kind, alias, entity_id, source, ord, status),
    )


def resolve_entity(
    conn: psycopg.Connection,
    ref: str,
    *,
    kind: str | None = None,
    scopes: set[str] | None = None,
) -> dict[str, Any] | None:
    """Resolve an entity reference by id, exact name, aliases array or alias table."""
    text = (ref or "").strip().strip('"')
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2]
    if "|" in text and text.startswith("[["):
        text = text.split("|", 1)[0]
    text = text.strip()
    if not text:
        return None
    row = None
    try:
        uuid.UUID(text)
    except ValueError:
        pass
    else:
        row = conn.execute(
            """
            select id, kind, name, aliases, props, access from entity
            where id = %s and (%s::text is null or kind = %s)
              and (%s::text[] is null or access = any(%s))
            """,
            (text, kind, kind, list(scopes) if scopes else None, list(scopes) if scopes else None),
        ).fetchone()
        if row:
            return _entity_dict(row)
    norm = _norm(text)
    row = conn.execute(
        """
        select e.id, e.kind, e.name, e.aliases, e.props, e.access
        from entity e
        where (%s::text is null or e.kind = %s)
          and (%s::text[] is null or e.access = any(%s))
          and (
            lower(e.name) = lower(%s)
            or exists (
              select 1 from unnest(e.aliases) a where lower(a) = lower(%s)
            )
            or exists (
              select 1 from alias al
              where al.alias_norm = %s and al.status = 'resolved'
                and al.entity_id = e.id
                and (al.kind = '' or al.kind = e.kind)
            )
          )
        order by
          (lower(e.name) = lower(%s)) desc,
          (case when %s::text is not null and e.kind = %s then 0 else 1 end),
          e.updated_at desc,
          e.name
        limit 1
        """,
        (
            kind,
            kind,
            list(scopes) if scopes else None,
            list(scopes) if scopes else None,
            text,
            text,
            norm,
            text,
            kind,
            kind,
        ),
    ).fetchone()
    return _entity_dict(row) if row else None


def resolve_or_create_entity(
    conn: psycopg.Connection,
    ref: str,
    *,
    kind: str | None = None,
    default_kind: str = "Topic",
    aliases: tuple[str, ...] | list[str] = (),
    props: dict[str, Any] | None = None,
    access: str = "private",
    scopes: set[str] | None = None,
) -> str:
    """Resolve an entity first (alias table included); create only when missing."""
    access = _require_access(access)
    text = (ref or "").strip().strip('"')
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2]
    if not text:
        raise ValueError("entity reference is required")
    existing = resolve_entity(conn, text, kind=kind, scopes=scopes)
    new_kind = _require_kind(kind, default_kind)
    if existing:
        eid = existing["id"]
        merged_access = _strict_access(existing["access"], access)
        merged_props = dict(existing.get("props") or {})
        merged_props.update(props or {})
        conn.execute(
            """
            update entity set props = %s, access = %s, updated_at = now()
            where id = %s
            """,
            (Jsonb(merged_props), merged_access, eid),
        )
        for idx, alias in enumerate(aliases or ()):
            upsert_alias(
                conn, str(alias), eid, kind=existing["kind"], source="kg", ord=idx
            )
        return eid
    # Do not create a new entity if a dangling alias row points at this name's kind.
    eid = stable_id("entity", new_kind, text)
    row = conn.execute(
        """
        insert into entity (id, kind, name, aliases, props, access)
        values (%s, %s, %s, %s, %s, %s)
        on conflict (kind, name) do update set
          aliases = (
            select coalesce(array_agg(distinct a order by a), '{}')
            from unnest(entity.aliases || excluded.aliases) as a
          ),
          props = entity.props || excluded.props,
          access = case
            when entity.access = 'restricted' or excluded.access = 'restricted' then 'restricted'
            when entity.access = 'private' or excluded.access = 'private' then 'private'
            else 'public'
          end,
          updated_at = now()
        returning id
        """,
        (
            eid,
            new_kind,
            text,
            sorted({str(a) for a in (aliases or ()) if a and a != text}),
            Jsonb(props or {}),
            access,
        ),
    ).fetchone()
    actual = str(row["id"])
    for idx, alias in enumerate(aliases or ()):
        upsert_alias(conn, str(alias), actual, kind=new_kind, source="kg", ord=idx)
    return actual


def _ensure_source(
    conn: psycopg.Connection,
    *,
    kind: str,
    uri: str,
    sha: str,
    access: str,
    locator: dict[str, Any] | None = None,
    file_uri: str = "",
) -> str:
    sid = stable_id("source", kind, uri, sha)
    conn.execute(
        """
        insert into source (id, kind, uri, file_uri, locator, sha256, access)
        values (%s, %s, %s, %s, %s, %s, %s)
        on conflict (kind, uri, sha256) do update set
          locator = excluded.locator, access = excluded.access, file_uri = excluded.file_uri
        """,
        (sid, kind, uri, file_uri, Jsonb(locator or {}), sha, access),
    )
    return sid


def _entity_name(conn: psycopg.Connection, eid: str | None) -> str | None:
    if not eid:
        return None
    row = conn.execute("select name from entity where id = %s", (eid,)).fetchone()
    return str(row["name"]) if row else None


def assert_claim(
    conn: psycopg.Connection,
    subject: str,
    predicate: str,
    *,
    obj: str | None = None,
    value: Any = None,
    statement: str | None = None,
    access: str = "private",
    confidence: float = 0.8,
    source_uri: str | None = None,
    source_kind: str = "kg_assert",
    source_locator: dict[str, Any] | None = None,
    quote: str | None = None,
    valid_from: str | datetime | None = None,
    valid_to: str | datetime | None = None,
    asserted_by: str = "agent:kg",
    status: str = "active",
    supersedes: str | list[str] | None = None,
    supersede: bool = False,
    subject_kind: str | None = None,
    object_kind: str | None = None,
    subject_aliases: list[str] | tuple[str, ...] = (),
    object_aliases: list[str] | tuple[str, ...] = (),
    subject_props: dict[str, Any] | None = None,
    object_props: dict[str, Any] | None = None,
    scopes: set[str] | None = None,
    file_uri: str = "",
) -> dict[str, Any]:
    """Assert a claim with provenance, dedupe, optional supersession and no deletes."""
    access = _require_access(access)
    confidence = _require_confidence(confidence)
    status = _require_status(status)
    predicate = (predicate or "").strip()
    if not predicate:
        raise ValueError("predicate is required")
    if not (subject or "").strip():
        raise ValueError("subject is required")
    valid_from_dt = parse_dt(valid_from) if valid_from is not None else None
    valid_to_dt = parse_dt(valid_to) if valid_to is not None else None
    if isinstance(valid_from, datetime) and valid_from_dt is None:
        valid_from_dt = valid_from
    if isinstance(valid_to, datetime) and valid_to_dt is None:
        valid_to_dt = valid_to
    if valid_from is not None and valid_from_dt is None:
        raise ValueError(f"invalid valid_from timestamp: {valid_from!r}")
    if valid_to is not None and valid_to_dt is None:
        raise ValueError(f"invalid valid_to timestamp: {valid_to!r}")

    subject_id = resolve_or_create_entity(
        conn,
        subject,
        kind=subject_kind,
        aliases=subject_aliases,
        props=subject_props,
        access=access,
        scopes=scopes,
    )
    object_id: str | None = None
    if obj is not None and str(obj).strip():
        object_id = resolve_or_create_entity(
            conn,
            str(obj),
            kind=object_kind,
            aliases=object_aliases,
            props=object_props,
            access=access,
            scopes=scopes,
        )
    subject_name = _entity_name(conn, subject_id) or subject
    object_name = _entity_name(conn, object_id)
    if statement is None:
        if object_name:
            tail = object_name
        elif value is not None:
            tail = json.dumps(value, sort_keys=True, default=str)
        else:
            tail = ""
        statement = f"{subject_name} {predicate.replace('_', ' ')}"
        if tail:
            statement += f" {tail}"
    statement = statement.strip()
    value_key = json.dumps(value, sort_keys=True, default=str) if value is not None else ""
    fact_id = stable_id(
        "claim",
        subject_id,
        predicate,
        object_id or "",
        value_key,
        statement,
        valid_from_dt.isoformat() if valid_from_dt else "",
    )
    source_uri = source_uri or f"kg://{source_kind}/{fact_id}"
    source_sha = sha256_text(statement + "|" + value_key)
    source_id = _ensure_source(
        conn,
        kind=source_kind,
        uri=source_uri,
        sha=source_sha,
        access=access,
        locator=source_locator,
        file_uri=file_uri,
    )
    cid = stable_id(
        "claim",
        subject_id,
        predicate,
        object_id or "",
        value_key,
        statement,
        source_id,
        valid_from_dt.isoformat() if valid_from_dt else "",
    )
    # Dedupe against the expression unique index before inserting.
    existing = conn.execute(
        """
        select id from claim
        where subject_id = %s and predicate = %s
          and coalesce(object_id, %s::uuid) = coalesce(%s::uuid, %s::uuid)
          and statement = %s
          and coalesce(source_id, %s::uuid) = coalesce(%s::uuid, %s::uuid)
        limit 1
        """,
        (
            subject_id,
            predicate,
            ZERO_UUID,
            object_id,
            ZERO_UUID,
            statement,
            ZERO_UUID,
            source_id,
            ZERO_UUID,
        ),
    ).fetchone()
    if existing:
        cid = str(existing["id"])
    conn.execute(
        """
        insert into claim (
          id, subject_id, predicate, object_id, value, statement,
          valid_from, valid_to, source_id, quote, confidence, asserted_by,
          status, superseded_by, access, invalidated_at
        ) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,null)
        on conflict (id) do update set
          object_id = excluded.object_id,
          value = excluded.value,
          statement = excluded.statement,
          valid_from = excluded.valid_from,
          valid_to = excluded.valid_to,
          source_id = excluded.source_id,
          quote = excluded.quote,
          confidence = excluded.confidence,
          asserted_by = excluded.asserted_by,
          status = excluded.status,
          superseded_by = excluded.superseded_by,
          access = excluded.access,
          invalidated_at = null
        """,
        (
            cid,
            subject_id,
            predicate,
            object_id,
            Jsonb(value) if value is not None else None,
            statement,
            valid_from_dt,
            valid_to_dt,
            source_id,
            quote,
            confidence,
            asserted_by,
            status,
            None,
            access,
        ),
    )
    closed: list[str] = []
    closing_at = valid_from_dt or datetime.now(UTC)
    targets: list[str] = []
    if supersedes:
        targets.extend([supersedes] if isinstance(supersedes, str) else list(supersedes))
    if supersede:
        rows = conn.execute(
            """
            select id, object_id, value from claim
            where subject_id = %s and predicate = %s and id <> %s
              and status = 'active' and valid_to is null and invalidated_at is null
            """,
            (subject_id, predicate, cid),
        ).fetchall()
        for row in rows:
            old_obj = str(row["object_id"]) if row["object_id"] else None
            old_val = row["value"]
            same_obj = (old_obj or "") == (object_id or "")
            old_val_key = (
                json.dumps(old_val, sort_keys=True, default=str)
                if old_val is not None
                else ""
            )
            if same_obj and old_val_key == value_key:
                continue
            targets.append(str(row["id"]))
    seen: set[str] = set()
    for old_id in targets:
        if old_id in seen or str(old_id) == cid:
            continue
        seen.add(str(old_id))
        row = conn.execute(
            "select id from claim where id = %s and access = %s",
            (old_id, access),
        ).fetchone()
        if not row:
            # Allow superseding a claim with different access as long as it is visible to caller.
            row = conn.execute("select id from claim where id = %s", (old_id,)).fetchone()
        if not row:
            raise ValueError(f"claim to supersede not found: {old_id}")
        conn.execute(
            """
            update claim
            set status = 'superseded', superseded_by = %s,
                valid_to = coalesce(valid_to, %s)
            where id = %s
            """,
            (cid, closing_at, str(row["id"])),
        )
        closed.append(str(row["id"]))
    result = conn.execute(
        """
        select c.*, s.name as subject_name,
               o.kind as object_kind, o.name as object_name,
               src.kind as source_kind, src.uri as uri, src.locator as locator,
               src.sha256 as sha256, src.access as source_access,
               src.retrieved_at as retrieved_at
        from claim c
        join entity s on s.id = c.subject_id
        left join entity o on o.id = c.object_id
        left join source src on src.id = c.source_id
        where c.id = %s
        """,
        (cid,),
    ).fetchone()
    from .queries import _claim_dict

    data = _claim_dict(result)
    data["superseded_claims"] = closed
    return data


def link(
    conn: psycopg.Connection,
    subject: str,
    predicate: str,
    obj: str,
    *,
    access: str = "private",
    confidence: float = 0.85,
    statement: str | None = None,
    source_uri: str | None = None,
    source_kind: str = "kg_link",
    source_locator: dict[str, Any] | None = None,
    quote: str | None = None,
    valid_from: str | datetime | None = None,
    valid_to: str | datetime | None = None,
    asserted_by: str = "agent:kg",
    status: str = "active",
    supersedes: str | list[str] | None = None,
    supersede: bool = False,
    subject_kind: str | None = None,
    object_kind: str | None = None,
    scopes: set[str] | None = None,
    file_uri: str = "",
) -> dict[str, Any]:
    """Assert an entity-to-entity edge (creates missing endpoints, never deletes)."""
    if not (obj or "").strip():
        raise ValueError("link object is required")
    subj_id = resolve_or_create_entity(
        conn, subject, kind=subject_kind, access=access, scopes=scopes
    )
    obj_id = resolve_or_create_entity(
        conn, obj, kind=object_kind, access=access, scopes=scopes
    )
    if subj_id == obj_id:
        raise ValueError("cannot link an entity to itself")
    return assert_claim(
        conn,
        subject,
        predicate,
        obj=obj,
        statement=statement,
        access=access,
        confidence=confidence,
        source_uri=source_uri,
        source_kind=source_kind,
        source_locator=source_locator,
        quote=quote,
        valid_from=valid_from,
        valid_to=valid_to,
        asserted_by=asserted_by,
        status=status,
        supersedes=supersedes,
        supersede=supersede,
        subject_kind=subject_kind,
        object_kind=object_kind,
        scopes=scopes,
        file_uri=file_uri,
    )


def remember(
    conn: psycopg.Connection,
    summary: str,
    *,
    session_key: str | None = None,
    desk: str | None = None,
    scope: str | None = None,
    at: str | datetime | None = None,
    access: str = "private",
    confidence: float = 0.7,
    source_uri: str | None = None,
    source_kind: str = "episode",
    locator: dict[str, Any] | None = None,
    asserted_by: str = "agent:kg",
    metadata: dict[str, Any] | None = None,
    file_uri: str = "",
) -> dict[str, Any]:
    """Append an episode (session/work summary) with a provenance source row."""
    access = _require_access(access)
    _require_confidence(confidence)
    summary = (summary or "").strip()
    if not summary:
        raise ValueError("summary is required")
    at_dt = at if isinstance(at, datetime) else parse_dt(at) if at is not None else None
    if at is not None and at_dt is None:
        raise ValueError(f"invalid 'at' timestamp: {at!r}")
    eid = stable_id(
        "episode",
        desk or "",
        session_key or "",
        summary,
        at_dt.isoformat() if at_dt else "",
    )
    source_uri = source_uri or f"kg://episode/{eid}"
    source_id = _ensure_source(
        conn,
        kind=source_kind,
        uri=source_uri,
        sha=sha256_text(summary),
        access=access,
        locator=locator or {"asserted_by": asserted_by, **(metadata or {})},
        file_uri=file_uri,
    )
    vec = embed_text(summary)
    conn.execute(
        """
        insert into episode (
          id, session_key, desk, scope, at, summary, embedding, source_id, file_uri, access
        ) values (%s,%s,%s,%s,%s,%s,%s::vector,%s,%s,%s)
        on conflict (id) do update set
          session_key = excluded.session_key,
          desk = excluded.desk,
          scope = excluded.scope,
          at = excluded.at,
          summary = excluded.summary,
          embedding = excluded.embedding,
          source_id = excluded.source_id,
          file_uri = excluded.file_uri,
          access = excluded.access
        """,
        (
            eid,
            session_key,
            desk,
            scope,
            at_dt,
            summary,
            str(vec),
            source_id,
            file_uri,
            access,
        ),
    )
    return {
        "episode_id": eid,
        "source_id": source_id,
        "session_key": session_key,
        "desk": desk,
        "scope": scope,
        "at": at_dt.isoformat() if at_dt else None,
        "summary": summary,
        "access": access,
        "confidence": float(confidence),
        "asserted_by": asserted_by,
        "source": {"id": source_id, "kind": source_kind, "uri": source_uri},
    }


def _claim_row(conn: psycopg.Connection, claim_id: str) -> dict[str, Any] | None:
    try:
        uuid.UUID(str(claim_id))
    except ValueError:
        return None
    return conn.execute(
        """
        select c.*, s.name as subject_name,
               o.kind as object_kind, o.name as object_name,
               src.kind as source_kind, src.uri as uri, src.locator as locator,
               src.sha256 as sha256, src.access as source_access,
               src.retrieved_at as retrieved_at
        from claim c
        join entity s on s.id = c.subject_id
        left join entity o on o.id = c.object_id
        left join source src on src.id = c.source_id
        where c.id = %s
        """,
        (claim_id,),
    ).fetchone()


def explain(
    conn: psycopg.Connection,
    ref: str,
    scopes: set[str],
    *,
    predicate: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Explain provenance for one claim id or all claims touching an entity."""
    from .queries import _claim_dict, facts

    row = _claim_row(conn, ref)
    if row is not None:
        if row["access"] not in scopes:
            raise PermissionError("claim is outside the caller access scope")
        claim = _claim_dict(row)
        cid = str(row["id"])
        forward: list[dict[str, Any]] = []
        seen: set[str] = {cid}
        nxt = row.get("superseded_by")
        while nxt and str(nxt) not in seen:
            seen.add(str(nxt))
            nrow = _claim_row(conn, str(nxt))
            if not nrow or nrow["access"] not in scopes:
                break
            forward.append(_claim_dict(nrow))
            nxt = nrow.get("superseded_by")
        backward_rows = conn.execute(
            """
            select c.*, s.name as subject_name,
                   o.kind as object_kind, o.name as object_name,
                   src.kind as source_kind, src.uri as uri, src.locator as locator,
                   src.sha256 as sha256, src.access as source_access,
                   src.retrieved_at as retrieved_at
            from claim c
            join entity s on s.id = c.subject_id
            left join entity o on o.id = c.object_id
            left join source src on src.id = c.source_id
            where c.superseded_by = %s and c.access = any(%s)
            order by c.valid_to desc nulls last
            """,
            (cid, list(scopes)),
        ).fetchall()
        conflicts_rows = conn.execute(
            """
            select c.*, s.name as subject_name,
                   o.kind as object_kind, o.name as object_name,
                   src.kind as source_kind, src.uri as uri, src.locator as locator,
                   src.sha256 as sha256, src.access as source_access,
                   src.retrieved_at as retrieved_at
            from claim c
            join entity s on s.id = c.subject_id
            left join entity o on o.id = c.object_id
            left join source src on src.id = c.source_id
            where c.subject_id = %s and c.predicate = %s and c.id <> %s
              and c.status = 'active' and c.valid_to is null
              and c.invalidated_at is null and c.access = any(%s)
              and coalesce(c.object_id, %s::uuid) is distinct from coalesce(%s::uuid, %s::uuid)
            limit 10
            """,
            (
                row["subject_id"],
                row["predicate"],
                cid,
                list(scopes),
                ZERO_UUID,
                row["object_id"],
                ZERO_UUID,
            ),
        ).fetchall()
        mention_rows = conn.execute(
            """
            select d.path, d.title, d.type, d.access, m.kind
            from mention m join document d on d.id = m.document_id
            where m.entity_id in (%s, %s) and d.access = any(%s)
              and d.invalidated_at is null
            order by d.updated_at desc
            limit 10
            """,
            (row["subject_id"], row["object_id"], list(scopes))
            if row.get("object_id")
            else (row["subject_id"], row["subject_id"], list(scopes)),
        ).fetchall()
        return {
            "claim": claim,
            "source": claim.get("source"),
            "superseded_by": forward,
            "supersedes": [_claim_dict(r) for r in backward_rows],
            "conflicts": [_claim_dict(r) for r in conflicts_rows],
            "documents": [dict(r) for r in mention_rows],
        }
    ent = resolve_entity(conn, ref, scopes=scopes)
    if ent is None:
        return {"found": False, "query": ref, "scopes": sorted(scopes)}
    result = facts(
        conn,
        ent["name"],
        scopes,
        predicate=predicate,
        include_history=True,
        limit=limit,
    )
    return {
        "found": True,
        "entity": ent,
        "scopes": sorted(scopes),
        "claims": result["claims"],
    }


def invalidate_claim(
    conn: psycopg.Connection,
    claim_id: str,
    *,
    reason: str | None = None,
    scopes: set[str] | None = None,
) -> dict[str, Any]:
    """Invalidate a claim (tombstone, no hard delete)."""
    row = _claim_row(conn, claim_id)
    if row is None:
        raise ValueError(f"claim not found: {claim_id}")
    if scopes is not None and row["access"] not in scopes:
        raise PermissionError("claim is outside the caller access scope")
    if row.get("invalidated_at") is None:
        conn.execute(
            """
            update claim
            set invalidated_at = now(),
                status = case when status = 'active' then 'rejected' else status end
            where id = %s
            """,
            (claim_id,),
        )
    updated = _claim_row(conn, claim_id)
    from .queries import _claim_dict

    data = _claim_dict(updated)
    if reason:
        data["reason"] = reason
    return data


def review(
    conn: psycopg.Connection,
    scopes: set[str],
    *,
    limit: int = 50,
    confidence_threshold: float = 0.55,
    include_dangling: bool = True,
) -> dict[str, Any]:
    """Review queue: candidate/low-confidence claims, open sync conflicts, dangling aliases."""
    from .queries import _claim_dict

    rows = conn.execute(
        """
        select c.*, s.name as subject_name,
               o.kind as object_kind, o.name as object_name,
               src.kind as source_kind, src.uri as uri, src.locator as locator,
               src.sha256 as sha256, src.access as source_access,
               src.retrieved_at as retrieved_at
        from claim c
        join entity s on s.id = c.subject_id
        left join entity o on o.id = c.object_id
        left join source src on src.id = c.source_id
        where c.access = any(%s)
          and c.invalidated_at is null
          and (
            c.status = 'candidate'
            or (c.status = 'active' and c.confidence < %s)
          )
        order by c.confidence asc, c.recorded_at desc
        limit %s
        """,
        (list(scopes), float(confidence_threshold), limit),
    ).fetchall()
    candidates = [_claim_dict(r) for r in rows]
    conflicts = conn.execute(
        """
        select sc.*, c.access as claim_access
        from sync_conflict sc
        left join claim c on c.id = sc.claim_id
        where sc.status = 'open'
          and (sc.claim_id is null or c.access = any(%s))
        order by sc.detected_at desc
        limit %s
        """,
        (list(scopes), limit),
    ).fetchall()
    conflict_items = []
    for row in conflicts:
        item = dict(row)
        for key in ("id", "claim_id"):
            if item.get(key) is not None:
                item[key] = str(item[key])
        item.pop("claim_access", None)
        conflict_items.append(item)
    dangling: list[dict[str, Any]] = []
    if include_dangling:
        rows = conn.execute(
            """
            select alias, kind, source, status, updated_at
            from alias
            where status = 'dangling'
            order by kind, alias_norm
            limit %s
            """,
            (limit,),
        ).fetchall()
        dangling = [
            {**dict(r), "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None}
            for r in rows
        ]
    return {
        "scopes": sorted(scopes),
        "confidence_threshold": float(confidence_threshold),
        "candidates": candidates,
        "conflicts": conflict_items,
        "dangling_aliases": dangling,
        "counts": {
            "candidates": len(candidates),
            "conflicts": len(conflict_items),
            "dangling_aliases": len(dangling),
        },
    }


__all__ = [
    "assert_claim",
    "explain",
    "invalidate_claim",
    "link",
    "remember",
    "resolve_entity",
    "resolve_or_create_entity",
    "review",
    "upsert_alias",
]
