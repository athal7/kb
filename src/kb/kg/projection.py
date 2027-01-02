"""Deterministic Markdown projection + 3-way frontmatter helpers for vault sync.

The renderer preserves the original frontmatter key order, unknown/custom keys
and the body verbatim, touching only the managed keys listed in the migration
plan (``type, aliases, status, email, slack, github, title, team, product,
projects, last_updated, access``) and only when the DB value differs from the
snapshot taken at the last sync. Writes are atomic (temp file + rename).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg

KIND_FOR_TYPE = {"person": "Person", "project": "Project", "product": "Product"}
MANAGED_KEYS = (
    "type",
    "aliases",
    "status",
    "email",
    "slack",
    "github",
    "title",
    "team",
    "product",
    "projects",
    "last_updated",
    "access",
)
_KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_-]*):(.*)$")
_WIKILINK_RE = re.compile(r"^\[\[\s*([^\]|]+?)(?:\|[^\]]*)?\]\]$")
_PLAIN_RE = re.compile(r"^[A-Za-z0-9_.@/+()' &-]+$")
_RESERVED = {"true", "false", "null", "~", "yes", "no", "on", "off"}


def normalize_fm(fm: dict[str, Any] | None) -> dict[str, Any]:
    """JSON-safe frontmatter snapshot (dates become ISO strings)."""
    if not isinstance(fm, dict):
        return {}
    return {str(k): _norm_json(v) for k, v in fm.items()}


def _norm_json(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _norm_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm_json(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def split_raw_frontmatter(text: str) -> tuple[str | None, str, bool]:
    """Return (raw_frontmatter_text, body, has_frontmatter)."""
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[1:i]), "\n".join(lines[i + 1 :]), True
    return None, text, False


def parse_blocks(fm_text: str | None) -> list[tuple[str | None, list[str]]]:
    """Split raw frontmatter into ordered top-level key blocks, preserving raw lines."""
    if not fm_text:
        return []
    blocks: list[tuple[str | None, list[str]]] = []
    current: str | None = None
    lines: list[str] = []
    for line in fm_text.split("\n"):
        m = _KEY_RE.match(line)
        if m and not line[:1].isspace():
            if current is not None:
                blocks.append((current, lines))
            current = m.group(1)
            lines = [line]
        elif current is not None:
            lines.append(line)
        elif line.strip():
            blocks.append((None, [line]))
    if current is not None:
        blocks.append((current, lines))
    return blocks


def entity_for_note(
    conn: psycopg.Connection, rel: str, note_type: str, title: str | None
) -> dict[str, Any] | None:
    kind = KIND_FOR_TYPE.get(note_type)
    if not kind:
        return None
    stem = Path(rel).stem
    title_text = (title or "").strip()
    row = conn.execute(
        """
        select id, kind, name, aliases, props, access from entity
        where kind = %s
          and (
            exists (select 1 from unnest(aliases) a where lower(a) = lower(%s))
            or (%s::text <> '' and lower(name) = lower(%s))
          )
        order by
          (lower(name) = lower(%s)) desc,
          (lower(name) = lower(%s)) desc,
          updated_at desc
        limit 1
        """,
        (kind, stem, title_text, title_text, title_text, stem),
    ).fetchone()
    return dict(row) if row else None


def _explicit_aliases(
    conn: psycopg.Connection, entity_id: str, doc: dict[str, Any] | None = None
) -> list[str]:
    base: list[str] = []
    if doc and doc.get("file_uri"):
        row = conn.execute(
            "select db_frontmatter from sync_state where file_uri = %s",
            (doc["file_uri"],),
        ).fetchone()
        if row:
            fm = row.get("db_frontmatter") or {}
            value = fm.get("aliases") if isinstance(fm, dict) else None
            if isinstance(value, list):
                base = [str(v) for v in value]
            elif isinstance(value, (str, int, float)):
                base = [str(value)]
    out: list[str] = []
    seen: set[str] = set()
    for alias in base:
        if alias and alias not in seen:
            seen.add(alias)
            out.append(alias)
    rows = conn.execute(
        """
        select alias from alias
        where entity_id = %s and status = 'resolved'
          and source in ('vault', 'kg')
        order by case when source = 'vault' then 0 else 1 end, ord, alias
        """,
        (entity_id,),
    ).fetchall()
    for row in rows:
        alias = str(row["alias"])
        if alias not in seen:
            seen.add(alias)
            out.append(alias)
    # Preserve duplicate-casefold aliases from the frontmatter snapshot.
    if base:
        return out[: len(base)] + out[len(base) :]
    return out


def _claim_values(conn: psycopg.Connection, entity_id: str) -> dict[str, list[dict[str, Any]]]:
    rows = conn.execute(
        """
        select c.predicate, c.value, c.object_id, o.name as object_name
        from claim c left join entity o on o.id = c.object_id
        where c.subject_id = %s and c.status = 'active'
          and c.valid_to is null and c.invalidated_at is null
        order by c.recorded_at desc
        """,
        (entity_id,),
    ).fetchall()
    by_pred: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_pred.setdefault(str(row["predicate"]), []).append(dict(row))
    return by_pred


def _claim_value(
    claims: dict[str, list[dict[str, Any]]], predicate: str, props: dict[str, Any], prop_key: str
) -> str | None:
    for row in claims.get(predicate, []):
        value = row.get("value")
        if isinstance(value, dict) and "value" in value:
            return str(value["value"])
        if isinstance(value, dict) and "target" in value:
            return str(value["target"])
        if value is not None:
            return str(value)
        if row.get("object_name"):
            return str(row["object_name"])
    value = props.get(prop_key)
    return None if value in (None, "") else str(value)


def canonical_frontmatter(
    conn: psycopg.Connection,
    rel: str,
    note_type: str,
    doc: dict[str, Any],
) -> dict[str, Any]:
    """Managed frontmatter values derived from the DB (canonical side)."""
    result: dict[str, Any] = {"type": note_type}
    ent = entity_for_note(conn, rel, note_type, doc.get("title"))
    access = ent["access"] if ent else doc.get("access")
    if access and access != "private":
        result["access"] = access
    if not ent:
        return result
    props = dict(ent.get("props") or {})
    claims = _claim_values(conn, str(ent["id"]))
    aliases = _explicit_aliases(conn, str(ent["id"]), doc)
    if aliases:
        result["aliases"] = aliases
    if note_type == "person":
        for key, predicate in (
            ("email", "has_email"),
            ("title", "has_title"),
            ("github", "has_github"),
            ("slack", "has_slack"),
        ):
            prop_key = "slack_id" if key == "slack" else key
            val = _claim_value(claims, predicate, props, prop_key)
            if val is not None:
                result[key] = val
        team = _claim_value(claims, "member_of", props, "team")
        if team is not None:
            result["team"] = team
        proj_rows = conn.execute(
            """
            select o.name, min(coalesce((c.value->>'ord')::int, 1000000)) as ord
            from claim c
            join entity o on o.id = c.object_id
            where c.subject_id = %s and c.predicate = 'works_on'
              and c.status = 'active' and c.valid_to is null
              and c.invalidated_at is null and o.kind = 'Project'
              and (c.value->>'role' is null or c.value->>'role' = 'person_projects')
            group by o.id, o.name
            order by ord, o.name
            """,
            (ent["id"],),
        ).fetchall()
        projects = [str(r["name"]) for r in proj_rows]
        if projects:
            result["projects"] = projects
    elif note_type == "project":
        status = _claim_value(claims, "has_status", props, "status")
        if status is not None:
            result["status"] = status
        github = _claim_value(claims, "has_repo_url", props, "github")
        if github is not None:
            result["github"] = github
        product = _claim_value(claims, "part_of", {}, "__missing__")
        if product is not None:
            result["product"] = product
    elif note_type == "product":
        status = _claim_value(claims, "has_status", props, "status")
        if status is not None:
            result["status"] = status
        github = props.get("github")
        if github:
            result["github"] = str(github)
    ts_row = conn.execute(
        """
        select max(coalesce(valid_from, recorded_at)) as ts
        from claim where subject_id = %s and invalidated_at is null
        """,
        (ent["id"],),
    ).fetchone()
    ts = ts_row["ts"] if ts_row else None
    if ts is None:
        ts = doc.get("updated_at")
    if isinstance(ts, datetime):
        result["last_updated"] = ts.date().isoformat()
    elif isinstance(ts, date):
        result["last_updated"] = ts.isoformat()
    elif ts:
        result["last_updated"] = str(ts)[:10]
    else:
        last_updated = props.get("last_updated")
        if last_updated:
            result["last_updated"] = str(last_updated)[:10]
    return result


def _norm_scalar(value: Any, key: str) -> str:
    if isinstance(value, datetime):
        text = value.date().isoformat() if key == "last_updated" else value.isoformat()
    elif isinstance(value, date):
        text = value.isoformat()
    elif value is None:
        text = ""
    else:
        text = str(value).strip()
    if key in ("product", "projects", "people"):
        m = _WIKILINK_RE.match(text)
        if m:
            text = m.group(1).strip()
        return text.casefold()
    if key == "last_updated":
        return text[:10]
    if key == "access":
        return text.casefold()
    return text


def fm_equiv(key: str, base_value: Any, canon_value: Any) -> bool:
    if key == "access":
        base = _norm_scalar(base_value, key) or "private"
        canon = _norm_scalar(canon_value, key) or "private"
        return base == canon
    if isinstance(base_value, (list, tuple)) or isinstance(canon_value, (list, tuple)):
        base_list = (
            list(base_value)
            if isinstance(base_value, (list, tuple))
            else ([] if base_value in (None, "") else [base_value])
        )
        canon_list = (
            list(canon_value)
            if isinstance(canon_value, (list, tuple))
            else ([] if canon_value in (None, "") else [canon_value])
        )
        return [_norm_scalar(v, key) for v in base_list] == [
            _norm_scalar(v, key) for v in canon_list
        ]
    return _norm_scalar(base_value, key) == _norm_scalar(canon_value, key)


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    if not text:
        return '""'
    low = text.lower()
    if (
        _PLAIN_RE.match(text)
        and low not in _RESERVED
        and not text[:1].isspace()
        and not text[-1:].isspace()
        and ": " not in text
        and " #" not in text
        and not text.startswith(("-", "?", ":", "!", "&", "*", "#", "{", "[", "|", ">", "@", "`"))
    ):
        return text
    # YAML accepts a JSON double-quoted string, and unlike yaml.safe_dump on a
    # top-level scalar it never appends the "\n...\n" document-end marker that
    # would corrupt the frontmatter block.
    return json.dumps(text, ensure_ascii=False)


def render_key(key: str, value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        if not value:
            return [f"{key}: []"]
        lines = [f"{key}:"]
        for item in value:
            lines.append(f"  - {_yaml_scalar(item)}")
        return lines
    return [f"{key}: {_yaml_scalar(value)}"]


def render_note(
    conn: psycopg.Connection,
    *,
    rel: str,
    doc: dict[str, Any],
    base_fm: dict[str, Any] | None,
    base_fm_text: str | None,
    note_type: str | None = None,
) -> str:
    """Deterministically render a vault note from DB state + last-synced snapshot."""
    doc_type = note_type or str(doc.get("type") or "note")
    body = str(doc.get("body") or "")
    canonical = canonical_frontmatter(conn, rel, doc_type, doc)
    if base_fm_text is None and not base_fm and doc_type not in KIND_FOR_TYPE:
        # Prose-only note (journal/desk/desk-surfaced) that never had frontmatter.
        return body
    blocks = parse_blocks(base_fm_text)
    rendered: list[str] = []
    seen: set[str] = set()
    for key, lines in blocks:
        if key is None:
            rendered.extend(lines)
            continue
        canon_key = "slack" if key == "slack_id" else key
        if key not in MANAGED_KEYS and canon_key not in MANAGED_KEYS:
            rendered.extend(lines)
            continue
        if canon_key not in canonical:
            rendered.extend(lines)
            continue
        canon_val = canonical[canon_key]
        base_val = (base_fm or {}).get(key)
        if canon_val is None:
            rendered.extend(lines)
        elif fm_equiv(canon_key, base_val, canon_val):
            rendered.extend(lines)
        else:
            rendered.extend(render_key(key, canon_val))
        seen.add(canon_key)
        seen.add(key)
    for key in MANAGED_KEYS:
        if key in seen or key not in canonical:
            continue
        val = canonical[key]
        if val in (None, "", []):
            continue
        if key == "access" and val == "private":
            continue
        rendered.extend(render_key(key, val))
    fm_text = "\n".join(rendered)
    if not rendered and not base_fm_text:
        return body
    return f"---\n{fm_text}\n---\n{body}"


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if path.exists():
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = None
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def body_hash(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "KIND_FOR_TYPE",
    "MANAGED_KEYS",
    "atomic_write_text",
    "body_hash",
    "canonical_frontmatter",
    "entity_for_note",
    "fm_equiv",
    "normalize_fm",
    "parse_blocks",
    "render_key",
    "render_note",
    "split_raw_frontmatter",
]
