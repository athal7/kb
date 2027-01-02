"""kg-backed replacement shims for the old vault-reading kb adapters.

Phase 2 makes Postgres kg the default read/write path for the `kb` CLI; the
legacy `VaultIndex` remains available behind ``KB_KG_ADAPTER=0`` or
``KB_LEGACY_INDEX=1`` during the soak and as the automatic fallback when the
kg database is unreachable. These functions expose the same JSON shapes backed
by the Postgres kg.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from kb.core.markdown import Section, split_sections
from kb.core.parse import parse_journal

from . import writes
from .importer import Importer, file_uri_for

ADAPTER_ENV = "KB_KG_ADAPTER"
ALL_SCOPES = {"public", "private", "restricted"}


def adapter_enabled() -> bool:
    if os.environ.get("KB_LEGACY_INDEX", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    raw = os.environ.get(ADAPTER_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _scope_list(scopes: set[str] | None) -> list[str]:
    return sorted(scopes) if scopes else sorted(ALL_SCOPES)


def _explicit_aliases(
    conn: psycopg.Connection, entity_id: str, name: str, kind: str
) -> list[str]:
    doc_type = {"Person": "person", "Project": "project", "Product": "product"}.get(kind, "")
    base: list[str] = []
    if doc_type:
        row = conn.execute(
            """
            select ss.db_frontmatter
            from document d join sync_state ss on ss.file_uri = d.file_uri
            where d.type = %s and d.title = %s and d.invalidated_at is null
            order by d.updated_at desc limit 1
            """,
            (doc_type, name),
        ).fetchone()
        if row:
            fm = row["db_frontmatter"] or {}
            value = fm.get("aliases") if isinstance(fm, dict) else None
            if isinstance(value, list):
                base = [str(v) for v in value]
            elif isinstance(value, (str, int, float)):
                base = [str(value)]
    out = list(base)
    seen = set(out)
    if not base:
        rows = conn.execute(
            """
            select alias from alias
            where entity_id = %s and status = 'resolved' and source = 'vault'
            order by ord, alias
            """,
            (entity_id,),
        ).fetchall()
        for row in rows:
            alias = str(row["alias"])
            if alias not in seen:
                seen.add(alias)
                out.append(alias)
    rows = conn.execute(
        """
        select alias from alias
        where entity_id = %s and status = 'resolved' and source = 'kg'
        order by ord, alias
        """,
        (entity_id,),
    ).fetchall()
    for row in rows:
        alias = str(row["alias"])
        if alias not in seen:
            seen.add(alias)
            out.append(alias)
    return out


def _claim_scalar(
    conn: psycopg.Connection, entity_id: str, predicate: str
) -> tuple[str | None, str | None]:
    """Return (value.value, object.name) for the newest active claim."""
    row = conn.execute(
        """
        select c.value, o.name as object_name
        from claim c left join entity o on o.id = c.object_id
        where c.subject_id = %s and c.predicate = %s
          and c.status = 'active' and c.valid_to is null
          and c.invalidated_at is null
        order by c.recorded_at desc
        limit 1
        """,
        (entity_id, predicate),
    ).fetchone()
    if not row:
        return None, None
    value = row.get("value")
    if isinstance(value, dict):
        return (str(value.get("value")) if value.get("value") is not None else None), row.get(
            "object_name"
        )
    if value is not None:
        return str(value), row.get("object_name")
    return None, row.get("object_name")


def _people_entities(
    conn: psycopg.Connection, scopes: list[str]
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select e.id, e.name, e.props, e.access from entity e
        where e.kind = 'Person' and e.access = any(%s)
          and exists (
            select 1 from document d where d.type = 'person'
              and d.title = e.name and d.invalidated_at is null
          )
        order by e.name
        """,
        (scopes,),
    ).fetchall()
    out = []
    for row in rows:
        eid = str(row["id"])
        props = row["props"] or {}
        val, _ = _claim_scalar(conn, eid, "has_title")
        title = val if val is not None else props.get("title")
        val, _ = _claim_scalar(conn, eid, "has_email")
        email = val if val is not None else props.get("email")
        val, _ = _claim_scalar(conn, eid, "has_github")
        github = val if val is not None else props.get("github")
        val, _ = _claim_scalar(conn, eid, "has_slack")
        slack = val if val is not None else props.get("slack_id") or props.get("slack")
        val, obj = _claim_scalar(conn, eid, "member_of")
        team = obj if obj is not None else val if val is not None else props.get("team")
        out.append(
            {
                "name": row["name"],
                "title": title,
                "team": team,
                "email": email,
                "slack_id": slack,
                "github": github,
                "aliases": _explicit_aliases(conn, eid, row["name"], "Person"),
            }
        )
    out.sort(key=lambda item: str(item["name"]).casefold())
    return out


def _project_entities(
    conn: psycopg.Connection, scopes: list[str]
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select e.id, e.name, e.props, e.access from entity e
        where e.kind = 'Project' and e.access = any(%s)
          and exists (
            select 1 from document d where d.type = 'project'
              and d.title = e.name and d.invalidated_at is null
          )
        order by e.name
        """,
        (scopes,),
    ).fetchall()
    out = []
    for row in rows:
        eid = str(row["id"])
        props = row["props"] or {}
        val, _ = _claim_scalar(conn, eid, "has_status")
        status = val if val is not None else props.get("status")
        val, _ = _claim_scalar(conn, eid, "has_repo_url")
        github = val if val is not None else props.get("github")
        linear = props.get("linear")
        product_row = conn.execute(
            """
            select c.value, o.name as object_name
            from claim c left join entity o on o.id = c.object_id
            where c.subject_id = %s and c.predicate = 'part_of'
              and c.status = 'active' and c.valid_to is null and c.invalidated_at is null
            order by c.recorded_at desc limit 1
            """,
            (eid,),
        ).fetchone()
        product = None
        if product_row:
            value = product_row.get("value") or {}
            product = (
                value.get("target")
                if isinstance(value, dict) and value.get("target")
                else product_row.get("object_name")
            )
        people_rows = conn.execute(
            """
            select s.name as subject_name,
                   max(c.value->>'target') as target,
                   min(coalesce((c.value->>'ord')::int, 1000000)) as ord
            from claim c join entity s on s.id = c.subject_id
            where c.object_id = %s and c.predicate = 'works_on'
              and s.kind = 'Person'
              and c.status = 'active' and c.valid_to is null and c.invalidated_at is null
              and (c.value->>'role' is null or c.value->>'role' = 'project_people')
            group by s.id, s.name
            order by ord, s.name
            """,
            (eid,),
        ).fetchall()
        people = [prow.get("target") or prow["subject_name"] for prow in people_rows]
        out.append(
            {
                "name": row["name"],
                "status": status,
                "product": product,
                "github": github,
                "linear": linear,
                "aliases": _explicit_aliases(conn, eid, row["name"], "Project"),
                "people": people,
            }
        )
    out.sort(key=lambda item: str(item["name"]).casefold())
    return out


def _product_entities(
    conn: psycopg.Connection, scopes: list[str]
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select e.id, e.name, e.props, e.access from entity e
        where e.kind = 'Product' and e.access = any(%s)
          and exists (
            select 1 from document d where d.type = 'product'
              and d.title = e.name and d.invalidated_at is null
          )
        order by e.name
        """,
        (scopes,),
    ).fetchall()
    out = []
    for row in rows:
        eid = str(row["id"])
        props = row["props"] or {}
        val, _ = _claim_scalar(conn, eid, "has_status")
        status = val if val is not None else props.get("status")
        repos = props.get("repos") or []
        if not isinstance(repos, list):
            repos = [str(repos)]
        out.append(
            {
                "name": row["name"],
                "status": status,
                "repos": [str(r) for r in repos],
                "linear": props.get("linear"),
                "aliases": _explicit_aliases(conn, eid, row["name"], "Product"),
            }
        )
    out.sort(key=lambda item: str(item["name"]).casefold())
    return out


def people_list(conn: psycopg.Connection, scopes: set[str] | None = None) -> list[dict[str, Any]]:
    return _people_entities(conn, _scope_list(scopes))


def people_show(
    conn: psycopg.Connection, name: str, scopes: set[str] | None = None
) -> dict[str, Any] | None:
    ent = _resolve_entity(conn, name, "Person", scopes)
    if not ent:
        return None
    people = _people_entities(conn, _scope_list(scopes))
    return next((p for p in people if p["name"] == ent["name"]), None)


def projects_list(
    conn: psycopg.Connection, scopes: set[str] | None = None
) -> list[dict[str, Any]]:
    return _project_entities(conn, _scope_list(scopes))


def projects_show(
    conn: psycopg.Connection, name: str, scopes: set[str] | None = None
) -> dict[str, Any] | None:
    ent = _resolve_entity(conn, name, "Project", scopes)
    if not ent:
        return None
    projects = _project_entities(conn, _scope_list(scopes))
    return next((p for p in projects if p["name"] == ent["name"]), None)


def products_list(
    conn: psycopg.Connection, scopes: set[str] | None = None
) -> list[dict[str, Any]]:
    return _product_entities(conn, _scope_list(scopes))


def products_show(
    conn: psycopg.Connection, name: str, scopes: set[str] | None = None
) -> dict[str, Any] | None:
    ent = _resolve_entity(conn, name, "Product", scopes)
    if not ent:
        return None
    products = _product_entities(conn, _scope_list(scopes))
    return next((p for p in products if p["name"] == ent["name"]), None)


def _resolve_entity(
    conn: psycopg.Connection, ref: str, kind: str, scopes: set[str] | None
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        select id, kind, name, access from entity
        where kind = %s and access = any(%s)
          and (
            lower(name) = lower(%s)
            or exists (select 1 from unnest(aliases) a where lower(a) = lower(%s))
            or exists (
              select 1 from alias al
              where al.alias_norm = lower(%s) and al.status = 'resolved'
                and al.entity_id = entity.id
            )
          )
        order by (lower(name) = lower(%s)) desc, name
        limit 1
        """,
        (kind, _scope_list(scopes), ref, ref, ref.strip().casefold(), ref),
    ).fetchone()
    return dict(row) if row else None


def _journal_docs(
    conn: psycopg.Connection, scopes: set[str] | None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select path, body, access from document
        where type = 'journal' and invalidated_at is null
          and access = any(%s) and path like 'vault://journal/%%'
        order by path
        """,
        (_scope_list(scopes),),
    ).fetchall()
    entries = []
    for row in rows:
        rel = str(row["path"]).removeprefix("vault://")
        parsed = parse_journal(str(row["body"]), file=rel)
        entries.append(
            {
                "date": parsed.date,
                "file": rel,
                "sections": [
                    {"heading": s.heading, "level": s.level, "lines": list(s.lines)}
                    for s in parsed.sections
                ],
                "access": row["access"],
            }
        )
    entries.sort(key=lambda e: str(e["date"]))
    return entries


def journal_list(
    conn: psycopg.Connection,
    scopes: set[str] | None = None,
    *,
    start: str | None = None,
    end: str | None = None,
) -> list[dict[str, Any]]:
    entries = _journal_docs(conn, scopes)
    out = []
    for entry in entries:
        date = str(entry["date"])
        if start and date < start:
            continue
        if end and date > end:
            continue
        out.append({"date": date, "file": entry["file"]})
    return out


def journal_show(
    conn: psycopg.Connection, date_str: str, scopes: set[str] | None = None
) -> dict[str, Any] | None:
    for entry in _journal_docs(conn, scopes):
        if entry["date"] == date_str:
            return {
                "date": entry["date"],
                "file": entry["file"],
                "sections": entry["sections"],
            }
    return None


def action_items(
    conn: psycopg.Connection,
    scopes: set[str] | None = None,
    *,
    include_completed: bool = True,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select e.name, e.props, e.access, c.value
        from entity e
        join claim c on c.subject_id = e.id
        where e.kind = 'ActionItem' and e.access = any(%s)
          and c.predicate = 'has_status'
          and c.status = 'active' and c.valid_to is null
          and c.invalidated_at is null
        order by coalesce((c.value->>'line_no')::int, (e.props->>'line_no')::int, 0), e.name
        """,
        (_scope_list(scopes),),
    ).fetchall()
    out = []
    for row in rows:
        value = row["value"] or {}
        status = str(value.get("value") or "todo")
        if not include_completed and status == "completed":
            continue
        props = row["props"] or {}
        out.append(
            {
                "line_no": int(value.get("line_no") or props.get("line_no") or 0),
                "source_group": value.get("source_group") or props.get("source_group"),
                "status": status,
                "text": props.get("text") or "",
            }
        )
    return out


def action_items_list(
    conn: psycopg.Connection, scopes: set[str] | None = None
) -> list[dict[str, Any]]:
    return action_items(conn, scopes, include_completed=False)


# ---------------------------------------------------------------- write shims
def journal_append_db(
    conn: psycopg.Connection,
    vault_root: Path,
    date_str: str,
    section: str | None,
    content: str,
) -> dict[str, Any]:
    """DB-first journal append shim (the sync worker projects the file)."""
    rel = f"journal/{date_str}.md"
    path = f"vault://{rel}"
    row = conn.execute(
        "select id, body, access from document where path = %s", (path,)
    ).fetchone()
    if row:
        file_text = str(row["body"])
        access = row["access"]
        file_uri = file_uri_for(Path(vault_root) / rel)
    else:
        file_text = f"# {date_str}\n"
        access = "private"
        file_uri = file_uri_for(Path(vault_root) / rel)
    sections = split_sections(file_text)
    has_h1 = any(s.level == 1 for s in sections)
    if not has_h1:
        insert_at = 1 if sections and sections[0].heading is None else 0
        sections.insert(insert_at, Section(heading=date_str, level=1, lines=[]))
    content_lines = content.split("\n")
    if content_lines and content_lines[-1] == "":
        content_lines.pop()
    if section:
        target = None
        for s in sections:
            if s.level == 2 and s.heading and s.heading.strip().lower() == section.strip().lower():
                target = s
                break
        if target is not None:
            new_lines = list(target.lines)
            if new_lines and new_lines[-1] != "":
                new_lines.append("")
            new_lines.extend(content_lines)
            idx = sections.index(target)
            sections[idx] = Section(heading=target.heading, level=target.level, lines=new_lines)
        else:
            sections.append(Section(heading=section, level=2, lines=content_lines))
    else:
        last = sections[-1]
        new_lines = list(last.lines)
        if new_lines:
            if new_lines[-1] != "":
                new_lines.append("")
        elif last.level == 1:
            new_lines.append("")
        new_lines.extend(content_lines)
        sections[-1] = Section(heading=last.heading, level=last.level, lines=new_lines)
    parts = []
    for s in sections:
        part = []
        if s.heading is not None:
            part.append(f"{'#' * s.level} {s.heading}")
        part.extend(s.lines)
        parts.append("\n".join(part))
    new_text = "\n\n".join(parts)
    if not new_text.endswith("\n"):
        new_text += "\n"
    importer = Importer(conn, vault_root=vault_root)
    importer.add_document(
        path=path,
        doc_type="journal",
        title=date_str,
        body=new_text,
        access=access,
        file_uri=file_uri,
        updated_at=datetime.now(UTC),
    )
    conn.commit()
    return {
        "file": rel,
        "date": date_str,
        "section": section,
        "bytes_written": len(new_text.encode("utf-8")),
    }


def action_item_set_status_db(
    conn: psycopg.Connection, line_no: int, status: str
) -> dict[str, Any]:
    """DB-first action item status shim (phase 2 wires projection + CLI)."""
    if status not in ("todo", "in_progress", "completed"):
        raise ValueError(f"unknown status: {status}")
    row = conn.execute(
        """
        select e.id, e.name, c.value
        from entity e join claim c on c.subject_id = e.id
        where e.kind = 'ActionItem' and c.predicate = 'has_status'
          and c.status = 'active' and c.valid_to is null and c.invalidated_at is null
          and (c.value->>'line_no')::int = %s
        order by c.recorded_at desc limit 1
        """,
        (line_no,),
    ).fetchone()
    if not row:
        raise ValueError(f"no action item found at line {line_no}")
    old_value = row["value"] or {}
    new_value = {
        "value": status,
        "line_no": line_no,
        "source_group": old_value.get("source_group"),
    }
    claim = writes.assert_claim(
        conn,
        str(row["id"]),
        "has_status",
        value=new_value,
        statement=f"action item {row['name']} status is {status}",
        access="private",
        confidence=0.95,
        asserted_by="human:kb",
        supersede=True,
    )
    conn.commit()
    return {"ok": True, "line_no": line_no, "status": status, "claim_id": claim["id"]}


__all__ = [
    "ADAPTER_ENV",
    "action_item_set_status_db",
    "action_items",
    "action_items_list",
    "adapter_enabled",
    "journal_append_db",
    "journal_list",
    "journal_show",
    "people_list",
    "people_show",
    "products_list",
    "products_show",
    "projects_list",
    "projects_show",
]
