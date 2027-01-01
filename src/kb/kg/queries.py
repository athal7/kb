"""Read-only query layer for the knowledge graph and context pack."""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import psycopg

from .embed import embed_text
from .schema import ACCESS_LEVELS

DEFAULT_SCOPE = "public"
PR_REF = re.compile(r"(?:([A-Za-z0-9_.-]+)/)?([A-Za-z0-9_.-]+)#(\d+)")


def parse_scopes(value: Any = None) -> set[str]:
    """Return an allowed-access set. Default is public-only (default deny)."""
    if value is None or value == "":
        raw = os.environ.get("KG_SCOPES", DEFAULT_SCOPE)
        items = [s.strip() for s in raw.split(",")] if isinstance(raw, str) else list(raw)
    elif isinstance(value, str):
        items = [s.strip() for s in value.split(",")]
    else:
        items = [str(s).strip() for s in value]
    items = [i for i in items if i]
    unknown = [i for i in items if i not in ACCESS_LEVELS]
    if unknown:
        raise ValueError(f"unknown access scope(s): {', '.join(unknown)}")
    if not items:
        raise ValueError("at least one access scope is required")
    return set(items)


def narrow_scopes(requested: Any, server_scopes: set[str]) -> set[str]:
    if requested is None or requested == "":
        return set(server_scopes)
    asked = parse_scopes(requested)
    if not asked.issubset(server_scopes):
        extra = sorted(asked - server_scopes)
        raise PermissionError(
            f"requested scope(s) {', '.join(extra)} exceed server scope "
            f"({', '.join(sorted(server_scopes))})"
        )
    return asked


def _ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _entity_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "kind": row["kind"],
        "name": row["name"],
        "aliases": list(row.get("aliases") or []),
        "props": _json(row.get("props") or {}),
        "access": row["access"],
    }


def _source_dict(row: dict[str, Any]) -> dict[str, Any] | None:
    if not row.get("source_id") and not row.get("uri"):
        return None
    return {
        "id": str(row["source_id"]) if row.get("source_id") else None,
        "kind": row.get("source_kind"),
        "uri": row.get("uri"),
        "locator": _json(row.get("locator") or {}),
        "sha256": row.get("sha256"),
        "access": row.get("source_access"),
        "retrieved_at": _ts(row.get("retrieved_at")),
    }


def _claim_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "subject_id": str(row["subject_id"]),
        "subject": row.get("subject_name"),
        "predicate": row["predicate"],
        "object": (
            {
                "id": str(row["object_id"]),
                "kind": row.get("object_kind"),
                "name": row.get("object_name"),
            }
            if row.get("object_id")
            else None
        ),
        "value": _json(row.get("value")),
        "statement": row["statement"],
        "valid_from": _ts(row.get("valid_from")),
        "valid_to": _ts(row.get("valid_to")),
        "recorded_at": _ts(row.get("recorded_at")),
        "status": row["status"],
        "superseded_by": str(row["superseded_by"]) if row.get("superseded_by") else None,
        "confidence": row["confidence"],
        "asserted_by": row["asserted_by"],
        "quote": row.get("quote"),
        "access": row["access"],
        "source": _source_dict(row),
    }


def _exact_entity(conn: psycopg.Connection, ref: str, scopes: set[str]) -> dict[str, Any] | None:
    row = conn.execute(
        """
        select id, kind, name, aliases, props, access from entity
        where access = ANY(%s)
          and (id::text = %s or lower(name) = lower(%s)
               or exists (select 1 from unnest(aliases) a where lower(a) = lower(%s)))
        order by (lower(name) = lower(%s)) desc,
                 (exists (select 1 from unnest(aliases) a where lower(a)=lower(%s))) desc
        limit 1
        """,
        (list(scopes), ref, ref, ref, ref, ref),
    ).fetchone()
    return _entity_row(row) if row else None


def resolve(
    conn: psycopg.Connection,
    q: str,
    scopes: set[str],
    *,
    kinds: Iterable[str] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    q = (q or "").strip()
    if not q:
        return {"query": q, "scopes": sorted(scopes), "results": []}
    kind_list = list(kinds) if kinds else None
    rows = conn.execute(
        """
        select id, kind, name, aliases, props, access,
          greatest(
            case when lower(name) = lower(%s) then 1.0 else 0 end,
            case when exists (
              select 1 from unnest(aliases) a where lower(a) = lower(%s)
            ) then 0.95 else 0 end,
            similarity(name, %s),
            coalesce((select max(similarity(a, %s)) from unnest(aliases) a), 0)
          ) as score
        from entity e
        where e.access = ANY(%s)
          and (%s::text[] is null or e.kind = ANY(%s))
          and (
            lower(e.name) like '%%' || lower(%s) || '%%'
            or exists (
              select 1 from unnest(e.aliases) a
              where lower(a) like '%%' || lower(%s) || '%%'
            )
            or similarity(e.name, %s) > 0.15
            or exists (
              select 1 from unnest(e.aliases) a where similarity(a, %s) > 0.15
            )
          )
        order by score desc, e.name
        limit %s
        """,
        (
            q,
            q,
            q,
            q,
            list(scopes),
            kind_list,
            kind_list,
            q,
            q,
            q,
            q,
            limit,
        ),
    ).fetchall()
    results = []
    for row in rows:
        item = _entity_row(row)
        item["score"] = round(float(row["score"]), 4)
        results.append(item)
    return {"query": q, "scopes": sorted(scopes), "results": results}


def facts(
    conn: psycopg.Connection,
    entity: str,
    scopes: set[str],
    *,
    predicate: str | None = None,
    as_of: str | datetime | None = None,
    include_history: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    ent = _exact_entity(conn, entity, scopes)
    if ent is None:
        found = resolve(conn, entity, scopes, limit=1)["results"]
        ent = found[0] if found else None
    if ent is None:
        return {"entity": None, "query": entity, "scopes": sorted(scopes), "claims": []}
    as_of_dt = as_of if isinstance(as_of, datetime) else None
    if isinstance(as_of, str) and as_of:
        from .importer import parse_dt

        as_of_dt = parse_dt(as_of)
        if as_of_dt is None:
            raise ValueError(f"invalid as_of timestamp: {as_of}")
    clause = "true"
    params: list[Any] = [ent["id"], list(scopes)]
    if predicate:
        clause = "c.predicate = %s"
        params.append(predicate)
    if as_of_dt is not None:
        time_clause = """
          (c.valid_from is null or c.valid_from <= %s)
          and (c.valid_to is null or c.valid_to > %s)
          and (c.invalidated_at is null or c.invalidated_at > %s)
        """
        params.extend([as_of_dt, as_of_dt, as_of_dt])
    elif include_history:
        time_clause = "true"
    else:
        time_clause = "c.status = 'active' and c.valid_to is null and c.invalidated_at is null"
    params.append(limit)
    rows = conn.execute(
        f"""
        select c.*,
               s.name as subject_name,
               o.kind as object_kind, o.name as object_name,
               src.kind as source_kind, src.uri as uri, src.locator as locator,
               src.sha256 as sha256, src.access as source_access,
               src.retrieved_at as retrieved_at
        from claim c
        join entity s on s.id = c.subject_id
        left join entity o on o.id = c.object_id
        left join source src on src.id = c.source_id
        where c.subject_id = %s and c.access = ANY(%s) and {clause} and {time_clause}
        order by c.predicate, c.valid_from desc nulls last, c.recorded_at desc
        limit %s
        """,
        tuple(params),
    ).fetchall()
    claims = [_claim_dict(r) for r in rows]
    return {
        "entity": ent,
        "scopes": sorted(scopes),
        "predicate": predicate,
        "as_of": _ts(as_of_dt),
        "include_history": include_history,
        "claims": claims,
    }


def traverse(
    conn: psycopg.Connection,
    start: str,
    scopes: set[str],
    *,
    pattern: str | None = None,
    direction: str = "both",
    depth: int = 2,
    as_of: str | datetime | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    ent = _exact_entity(conn, start, scopes)
    if ent is None:
        found = resolve(conn, start, scopes, limit=1)["results"]
        ent = found[0] if found else None
    if ent is None:
        return {"start": None, "query": start, "scopes": sorted(scopes), "results": []}
    if direction not in ("in", "out", "both"):
        raise ValueError("direction must be in, out, or both")
    depth = max(1, min(int(depth), 3))
    predicates: list[str] | None = None
    if pattern:
        predicates = [p for p in re.split(r"[\s,>]+", pattern.strip()) if p]
        if not predicates:
            predicates = None
    as_of_dt = as_of if isinstance(as_of, datetime) else None
    if isinstance(as_of, str) and as_of:
        from .importer import parse_dt

        as_of_dt = parse_dt(as_of)
        if as_of_dt is None:
            raise ValueError(f"invalid as_of timestamp: {as_of}")
    rows = conn.execute(
        """
        with recursive walk(node_id, depth, path, preds, edges) as (
          select %s::uuid, 0, array[%s::uuid], array[]::text[], array[]::uuid[]
          union all
          select nxt.nid, w.depth + 1,
                 w.path || nxt.nid, w.preds || c.predicate, w.edges || c.id
          from walk w
          join claim c on (
            (%s in ('out','both') and c.subject_id = w.node_id and c.object_id is not null)
            or (%s in ('in','both') and c.object_id = w.node_id and c.subject_id is not null)
          )
          cross join lateral (
            select case
              when (%s in ('out','both') and c.subject_id = w.node_id) then c.object_id
              else c.subject_id
            end as nid
          ) nxt
          where w.depth < %s
            and not (nxt.nid = any(w.path))
            and c.access = any(%s)
            and c.status = 'active'
            and (
              (%s::timestamptz is null and c.valid_to is null and c.invalidated_at is null)
              or (%s::timestamptz is not null
                  and (c.valid_from is null or c.valid_from <= %s)
                  and (c.valid_to is null or c.valid_to > %s))
            )
            and (%s::text[] is null or c.predicate = any(%s))
        )
        select w.node_id, e.kind, e.name, e.aliases, e.props, e.access,
               w.depth, w.preds, w.edges, w.path
        from walk w
        join entity e on e.id = w.node_id
        where e.access = any(%s)
        order by w.depth, e.name
        limit %s
        """,
        (
            ent["id"],
            ent["id"],
            direction,
            direction,
            direction,
            depth,
            list(scopes),
            as_of_dt,
            as_of_dt,
            as_of_dt,
            as_of_dt,
            predicates,
            predicates,
            list(scopes),
            limit,
        ),
    ).fetchall()
    all_edge_ids = sorted({str(e) for row in rows for e in (row["edges"] or [])})
    edge_map: dict[str, dict[str, Any]] = {}
    if all_edge_ids:
        edge_rows = conn.execute(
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
            where c.id = any(%s::uuid[])
            """,
            (all_edge_ids,),
        ).fetchall()
        edge_map = {str(r["id"]): _claim_dict(r) for r in edge_rows}
    results = []
    for row in rows:
        item = {
            "id": str(row["node_id"]),
            "kind": row["kind"],
            "name": row["name"],
            "aliases": list(row.get("aliases") or []),
            "props": _json(row.get("props") or {}),
            "access": row["access"],
            "depth": row["depth"],
            "predicates": list(row["preds"] or []),
            "path": [str(p) for p in (row["path"] or [])],
            "edges": [edge_map[str(e)] for e in (row["edges"] or []) if str(e) in edge_map],
        }
        results.append(item)
    return {
        "start": ent,
        "pattern": pattern,
        "direction": direction,
        "depth": depth,
        "as_of": _ts(as_of_dt),
        "scopes": sorted(scopes),
        "results": results,
    }


def search(
    conn: psycopg.Connection,
    q: str,
    scopes: set[str],
    *,
    kinds: Iterable[str] | None = None,
    limit: int = 10,
    include_claims: bool = True,
) -> dict[str, Any]:
    q = (q or "").strip()
    if not q:
        return {"query": q, "scopes": sorted(scopes), "results": []}
    kind_list = list(kinds) if kinds else None
    vec = str(embed_text(q))
    terms = re.findall(r"[A-Za-z0-9_]+", q)
    ts_query = " | ".join(t.lower() for t in terms) if terms else q.lower()
    rows = conn.execute(
        """
        with q as (
          select to_tsquery('english', %s) as query, %s::vector as vec
        )
        select c.id as chunk_id, d.id as document_id, d.path, d.type, d.title,
               d.access, d.file_uri, c.ord, c.text,
               ts_rank_cd(c.tsv, q.query, 32) as lex,
               case
                 when c.embedding is not null then 1 - (c.embedding <=> q.vec)
                 else 0
               end as vec_score,
               case
                 when q.query != ''::tsquery and c.tsv @@ q.query
                   then ts_headline('english', c.text, q.query,
                                    'MaxWords=40, MinWords=12')
                 else left(c.text, 320)
               end as snippet
        from chunk c
        join document d on d.id = c.document_id
        cross join q
        where d.access = any(%s)
          and (%s::text[] is null or d.type = any(%s))
          and (
            (q.query != ''::tsquery and c.tsv @@ q.query)
            or (c.embedding is not null and (1 - (c.embedding <=> q.vec)) > 0.25)
            or similarity(c.text, %s) > 0.1
          )
        order by (0.55 * ts_rank_cd(c.tsv, q.query, 32)
                  + 0.45 * greatest(0, 1 - (c.embedding <=> q.vec))) desc,
                 d.title
        limit %s
        """,
        (ts_query, vec, list(scopes), kind_list, kind_list, q, limit),
    ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        results.append(
            {
                "kind": "chunk",
                "score": round(float(row["lex"]) * 0.55 + float(row["vec_score"]) * 0.45, 4),
                "document_id": str(row["document_id"]),
                "path": row["path"],
                "type": row["type"],
                "title": row["title"],
                "ord": row["ord"],
                "text": row["text"],
                "snippet": row["snippet"],
                "access": row["access"],
                "source": {"uri": row["file_uri"]},
            }
        )
    if include_claims and (kind_list is None or "claim" in kind_list):
        claim_rows = conn.execute(
            """
            with q as (select to_tsquery('english', %s) as query)
            select c.*, s.name as subject_name,
                   o.kind as object_kind, o.name as object_name,
                   src.kind as source_kind, src.uri as uri, src.locator as locator,
                   src.sha256 as sha256, src.access as source_access,
                   src.retrieved_at as retrieved_at,
                   greatest(
                     ts_rank_cd(to_tsvector('english', c.statement), q.query, 32),
                     similarity(c.statement, %s)
                   ) as score
            from claim c
            join entity s on s.id = c.subject_id
            left join entity o on o.id = c.object_id
            left join source src on src.id = c.source_id
            cross join q
            where c.access = any(%s)
              and c.status = 'active' and c.valid_to is null
              and (
                to_tsvector('english', c.statement) @@ q.query
                or similarity(c.statement, %s) > 0.18
                or lower(c.statement) like '%%' || lower(%s) || '%%'
              )
            order by score desc
            limit %s
            """,
            (ts_query, q, list(scopes), q, q, max(3, limit // 2)),
        ).fetchall()
        for row in claim_rows:
            item = _claim_dict(row)
            item["kind"] = "claim"
            item["score"] = round(float(row["score"]) * 0.5, 4)
            results.append(item)
    results.sort(key=lambda r: r.get("score", 0), reverse=True)
    return {
        "query": q,
        "scopes": sorted(scopes),
        "results": results[:limit],
    }


def _line(
    text: str,
    *,
    kind: str,
    source: dict[str, Any] | None = None,
    access: str | None = None,
    confidence: float | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "kind": kind,
        "source": source,
        "access": access,
        "confidence": confidence,
        "when": when,
    }


def _claim_line(claim: dict[str, Any], *, max_statement: int = 420) -> dict[str, Any]:
    src = claim.get("source") or {}
    when = claim.get("valid_from") or ""
    src_txt = src.get("uri") or ""
    if src.get("locator"):
        src_txt += " " + json.dumps(src["locator"], sort_keys=True)
    statement = claim["statement"]
    if len(statement) > max_statement:
        statement = statement[: max_statement - 1].rstrip() + "…"
    text = (
        f"{statement} [conf={claim['confidence']:.2f}; "
        f"access={claim['access']}; {src_txt}]"
    )
    return _line(
        text,
        kind="claim",
        source=src or None,
        access=claim["access"],
        confidence=claim["confidence"],
        when=when,
    )


def _anchor_entities(
    conn: psycopg.Connection, task: str, scopes: set[str], extra: Iterable[str]
) -> list[dict[str, Any]]:
    anchors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in [*(extra or []), task]:
        # PR references like odin#1627 or 0din-ai/odin#1627.
        for m in PR_REF.finditer(ref or ""):
            short, num = m.group(2), m.group(3)
            name = f"{short}#{num}"
            ent = _exact_entity(conn, name, scopes)
            if ent and ent["id"] not in seen:
                seen.add(ent["id"])
                anchors.append(ent)
    # Resolve phrases from the task against entity names and aliases.
    low = (task or "").lower()
    rows = conn.execute(
        """
        select id, kind, name, aliases, props, access from entity
        where access = any(%s)
          and (
            lower(name) = any(%s)
            or exists (
              select 1 from unnest(aliases) a
              where lower(a) = any(%s) or lower(%s) like '%%' || lower(a) || '%%'
            )
            or position(lower(name) in %s) > 0
          )
        order by length(name) desc
        limit 20
        """,
        (list(scopes), _chunks(low), _chunks(low), low, low),
    ).fetchall()
    for row in rows:
        ent = _entity_row(row)
        if ent["id"] in seen:
            continue
        if len(ent["name"]) < 3 or ent["kind"] in ("Team", "Person"):
            continue
        seen.add(ent["id"])
        anchors.append(ent)
    return anchors[:5]


def _chunks(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9_.-]+", text)
    out = [text.strip()]
    for size in (2, 3):
        for i in range(max(0, len(words) - size + 1)):
            out.append(" ".join(words[i : i + size]))
    return [o for o in out if o]


def _estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def context(
    conn: psycopg.Connection,
    task: str,
    scopes: set[str],
    *,
    anchors: Iterable[str] | None = None,
    max_tokens: int = 1200,
) -> dict[str, Any]:
    start_time = time.perf_counter()
    max_tokens = max(200, int(max_tokens))
    anchor_entities = _anchor_entities(conn, task, scopes, anchors or [])
    sections: list[dict[str, Any]] = []

    anchor_lines: list[dict[str, Any]] = []
    for ent in anchor_entities:
        props = ent.get("props") or {}
        bits = [f"{ent['kind']} {ent['name']}"]
        for key in ("status", "state", "head_sha", "repo", "url", "title", "team"):
            if props.get(key):
                bits.append(f"{key}={props[key]}")
        if ent.get("aliases"):
            bits.append("aliases=" + ", ".join(ent["aliases"][:6]))
        anchor_lines.append(
            _line(
                " | ".join(bits),
                kind="anchor",
                access=ent["access"],
                source={"uri": f"kg://entity/{ent['id']}"},
            )
        )
    if anchor_lines:
        sections.append({"name": "Anchors", "lines": anchor_lines})

    predicate_priority = {
        "state": 0,
        "head_sha": 1,
        "reviewed": 2,
        "requested_review": 3,
        "authored_by": 4,
        "owns": 5,
        "has_repo": 6,
        "has_status": 7,
        "member_of": 8,
        "works_on": 9,
    }
    fact_lines: list[dict[str, Any]] = []
    decision_map: dict[str, dict[str, Any]] = {}
    neighbor_lines: list[dict[str, Any]] = []
    for ent in anchor_entities:
        f = facts(conn, ent["id"], scopes, limit=30)
        subject_claims = [c for c in f["claims"] if c["predicate"] not in ("about", "tagged")]
        subject_claims.sort(
            key=lambda c: (predicate_priority.get(c["predicate"], 20), c["predicate"])
        )
        for claim in subject_claims[:12]:
            fact_lines.append(_claim_line(claim))
        incoming = conn.execute(
            """
            select c.*, s.name as subject_name,
                   o.kind as object_kind, o.name as object_name,
                   src.kind as source_kind, src.uri as uri, src.locator as locator,
                   src.sha256 as sha256, src.access as source_access,
                   src.retrieved_at as retrieved_at
            from claim c join entity s on s.id = c.subject_id
            left join entity o on o.id = c.object_id
            left join source src on src.id = c.source_id
            where c.object_id = %s and c.access = any(%s)
              and c.status = 'active' and c.valid_to is null
            order by c.predicate
            limit 25
            """,
            (ent["id"], list(scopes)),
        ).fetchall()
        for row in incoming:
            claim = _claim_dict(row)
            if claim["predicate"] in ("tagged", "part_of", "about", "works_on"):
                continue
            if ent["kind"] != "Product" and claim["predicate"] == "owns":
                continue
            fact_lines.append(_claim_line(claim))
        t = traverse(conn, ent["id"], scopes, direction="both", depth=2, limit=120)
        for item in t["results"]:
            if item["depth"] == 0:
                continue
            if item["kind"] == "Decision":
                decision_map[item["id"]] = item
                continue
            if item["kind"] in ("Topic", "Person"):
                continue
            detail = f"{item['kind']} {item['name']} (depth={item['depth']}"
            if item["predicates"]:
                detail += ", via " + " > ".join(item["predicates"])
            detail += f", access={item['access']})"
            source = item["edges"][-1].get("source") if item.get("edges") else None
            neighbor_lines.append(
                _line(detail, kind="related", access=item["access"], source=source)
            )
    if fact_lines:
        # Deduplicate by text while preserving order.
        seen_text: set[str] = set()
        unique = []
        for line in fact_lines:
            if line["text"] not in seen_text:
                seen_text.add(line["text"])
                unique.append(line)
        sections.append({"name": "Facts", "lines": unique[:18]})

    # Decisions about the anchors.
    decision_lines: list[dict[str, Any]] = []
    for ent in anchor_entities:
        d = traverse(
            conn, ent["id"], scopes, pattern="about", direction="in", depth=1, limit=40
        )
        for item in d["results"]:
            if item["kind"] == "Decision":
                decision_map.setdefault(item["id"], item)
    # Put decisions that carry an auth/review-related tag first for review tasks.
    def _decision_sort(item: dict[str, Any]) -> tuple[int, str]:
        tags = facts(conn, item["id"], scopes, predicate="tagged", limit=10)["claims"]
        names = {c["object"]["name"] for c in tags if c.get("object")}
        return (0 if names & {"auth", "security-review"} else 1, item["name"])

    for item in sorted(decision_map.values(), key=_decision_sort)[:5]:
        f = facts(conn, str(item["id"]), scopes, predicate="decided", limit=1)
        tags = facts(conn, str(item["id"]), scopes, predicate="tagged", limit=10)["claims"]
        tag_names = [c["object"]["name"] for c in tags if c.get("object")]
        tag_suffix = f" [tags={','.join(tag_names)}]" if tag_names else ""
        if f["claims"]:
            line = _claim_line(f["claims"][0], max_statement=240)
            line["text"] += tag_suffix
            decision_lines.append(line)
        else:
            decision_lines.append(
                _line(
                    f"Decision {item['name']}{tag_suffix}",
                    kind="decision",
                    access=item["access"],
                )
            )
    if decision_lines:
        sections.append({"name": "Decisions", "lines": decision_lines})
    if neighbor_lines:
        sections.append({"name": "Related", "lines": neighbor_lines[:20]})

    # Work items linked to anchors (open first, then related review history).
    work_lines: list[dict[str, Any]] = []
    anchor_ids = [e["id"] for e in anchor_entities]
    if anchor_ids:
        rows = conn.execute(
            """
            select e.id, e.name, e.access, c.predicate, c.statement,
                   src.uri as uri, src.locator as locator
            from claim c
            join entity e on e.id = c.subject_id
            left join source src on src.id = c.source_id
            where c.object_id = any(%s::uuid[])
              and e.kind = 'WorkItem' and c.access = any(%s)
              and c.predicate in ('part_of', 'requested_review')
              and c.status = 'active' and c.valid_to is null
            order by e.name limit 30
            """,
            (anchor_ids, list(scopes)),
        ).fetchall()
        ranked_rows = []
        for row in rows:
            st_claims = facts(conn, str(row["id"]), scopes, predicate="state", limit=1)[
                "claims"
            ]
            state = (
                st_claims[0]["value"].get("state")
                if st_claims and st_claims[0].get("value")
                else "unknown"
            )
            open_rank = 0 if state in ("active", "waiting", "queued", "working") else 1
            ranked_rows.append((open_rank, row, state, st_claims))
        ranked_rows.sort(key=lambda x: (x[0], x[1]["name"]))
        for open_rank, row, state, st_claims in ranked_rows[:14]:
            title = ""
            if st_claims and st_claims[0].get("quote"):
                title = f" — {st_claims[0]['quote'][:100]}"
            work_lines.append(
                _line(
                    f"WorkItem {row['name']} state={state} ({row['statement']}){title}",
                    kind="work",
                    access=row["access"],
                    source={"uri": row["uri"], "locator": _json(row["locator"] or {})},
                )
            )
    if work_lines:
        sections.append({"name": "Work items", "lines": work_lines})

    # Recent episodes matching anchor names or task keywords.
    keywords = []
    for ent in anchor_entities:
        keywords.append(ent["name"].split("#")[0])
        for a in ent.get("aliases", []):
            keywords.append(a)
    keywords.extend(re.findall(r"[A-Za-z0-9_]{4,}", task)[:6])
    kw_patterns = [f"%{k}%" for k in sorted(set(keywords)) if k][:12]
    episode_lines: list[dict[str, Any]] = []
    if kw_patterns:
        ep_rows = conn.execute(
            """
            select ep.summary, ep.at, ep.desk, ep.session_key, ep.access,
                   src.uri as uri
            from episode ep
            left join source src on src.id = ep.source_id
            where ep.access = any(%s)
              and (ep.summary ilike any(%s) or coalesce(ep.session_key,'') ilike any(%s))
            order by ep.at desc nulls last
            limit 6
            """,
            (list(scopes), kw_patterns, kw_patterns),
        ).fetchall()
        for row in ep_rows:
            episode_lines.append(
                _line(
                    f"Episode {row['desk']}/{row['session_key'] or '-'} "
                    f"({_ts(row['at']) or 'undated'}): {row['summary'][:280]}",
                    kind="episode",
                    access=row["access"],
                    source={"uri": row["uri"]} if row["uri"] else None,
                    when=_ts(row["at"]),
                )
            )
    if episode_lines:
        sections.append({"name": "Recent episodes", "lines": episode_lines})

    # Hybrid search chunks for task plus the most specific anchor names.
    search_query = task
    specific = [e["name"] for e in anchor_entities if "#" in e["name"]][:2]
    if specific:
        search_query = " ".join(specific)
    else:
        names = [e["name"] for e in anchor_entities[:2]]
        if names:
            search_query = task + " " + " ".join(names)
    s = search(conn, search_query, scopes, limit=5, include_claims=False)
    prose_lines: list[dict[str, Any]] = []
    for res in s["results"]:
        prose_lines.append(
            _line(
                f"[{res['type']}] {res['title']}: {res['snippet'][:420]} "
                f"(source {res['source']['uri']})",
                kind="chunk",
                source=res["source"],
                access=res["access"],
            )
        )
    if prose_lines:
        sections.append({"name": "Prose", "lines": prose_lines})

    # Review-oriented context keeps work and decisions ahead of generic neighbors.
    order = {
        "Anchors": 0,
        "Facts": 1,
        "Work items": 2,
        "Decisions": 3,
        "Prose": 4,
        "Related": 5,
        "Recent episodes": 6,
    }
    sections.sort(key=lambda s: order.get(s["name"], 9))

    # Budget assembly: keep whole lines, stop when over budget.
    header = (
        f"# Context pack: {task}\n"
        f"generated={datetime.now(UTC).isoformat()} scopes={','.join(sorted(scopes))} "
        f"budget_tokens={max_tokens}\n"
    )
    used_sections: list[dict[str, Any]] = []
    used_tokens = _estimate_tokens(header)
    truncated = False
    for section in sections:
        if used_tokens >= max_tokens:
            truncated = True
            break
        heading = f"\n## {section['name']}\n"
        used_tokens += _estimate_tokens(heading)
        kept: list[dict[str, Any]] = []
        for line in section["lines"]:
            line_text = "- " + line["text"]
            cost = _estimate_tokens(line_text)
            if used_tokens + cost > max_tokens:
                truncated = True
                continue
            kept.append(line)
            used_tokens += cost
        if kept:
            used_sections.append({"name": section["name"], "lines": kept})
    parts = [header]
    for section in used_sections:
        parts.append(f"\n## {section['name']}\n")
        for line in section["lines"]:
            parts.append("- " + line["text"] + "\n")
    markdown = "".join(parts).rstrip() + "\n"
    token_estimate = _estimate_tokens(markdown)
    latency_ms = round((time.perf_counter() - start_time) * 1000, 1)
    return {
        "task": task,
        "scopes": sorted(scopes),
        "budget_tokens": max_tokens,
        "token_estimate": token_estimate,
        "truncated": truncated,
        "latency_ms": latency_ms,
        "anchors": [
            {"id": e["id"], "kind": e["kind"], "name": e["name"], "access": e["access"]}
            for e in anchor_entities
        ],
        "sections": used_sections,
        "markdown": markdown,
    }


def graph_counts(conn: psycopg.Connection, scopes: set[str]) -> dict[str, Any]:
    tables = [
        "entity",
        "source",
        "claim",
        "document",
        "chunk",
        "mention",
        "episode",
        "ingest_file",
    ]
    counts: dict[str, dict[str, int]] = {}
    for table in tables:
        if table in ("mention", "chunk"):
            parent = "document" if table in ("mention", "chunk") else table
            col = "document_id"
            row = conn.execute(
                f"""
                select count(*) filter (where d.access = any(%s)) as visible, count(*) as total
                from {table} t join {parent} d on d.id = t.{col}
                """,
                (list(scopes),),
            ).fetchone()
        elif table == "ingest_file":
            row = conn.execute(
                "select count(*) as visible, count(*) as total from ingest_file"
            ).fetchone()
        else:
            row = conn.execute(
                f"""
                select count(*) filter (where access = any(%s)) as visible,
                       count(*) as total
                from {table}
                """,
                (list(scopes),),
            ).fetchone()
        counts[table] = {"visible": row["visible"], "total": row["total"]}
    return {"scopes": sorted(scopes), "counts": counts}
