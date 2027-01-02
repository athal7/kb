"""Two-way vault <-> Postgres sync worker and conflict queue.

Design (migration plan section 1.1):

* One process owns the vault under a Postgres advisory lock (``kg_sync``).
* ``sync_state`` stores the last synced file hash, the last rendered DB
  projection hash, the full frontmatter snapshot and its raw text for 3-way
  merges.
* File -> DB applies a changed file in one transaction (hash-keyed importer;
  old claims are invalidated, never hard-deleted). DB -> File renders a
  deterministic Markdown projection and writes it atomically only when the
  rendered hash differs from ``db_sha``.
* When both sides changed: body file-wins; structured managed keys merge field
  by field (DB wins only for keys DB changed); a key changed on both sides to
  different values is never overwritten — a conflict copy is written under
  ``<vault>/conflicts/``, a ``sync_conflict`` row and candidate review claim are
  recorded, and the live file is left untouched.
* iCloud conflict copies (``file 2.md``, ``file (conflicted copy).md``) are
  recorded in the conflict queue, never imported as new notes. Machine-local
  churn is excluded via :mod:`kb.kg.vaultfs`.

The worker is not started against the live vault in phase 1; tests run it
against a scratch vault copy.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from kb.core.frontmatter import split as split_frontmatter

from . import writes
from .importer import Importer, file_uri_for, sha256_text, stable_id
from .projection import (
    KIND_FOR_TYPE,
    MANAGED_KEYS,
    atomic_write_text,
    canonical_frontmatter,
    fm_equiv,
    normalize_fm,
    parse_blocks,
    render_key,
    render_note,
    split_raw_frontmatter,
)
from .schema import connect
from .vaultfs import (
    MANAGED_DIRS,
    conflict_copy_base,
    is_ignored_rel,
)

LOCK_NAME = "kg_sync"


def acquire_lock(conn: psycopg.Connection, *, wait: bool = False) -> bool:
    """Acquire the single-writer sync lock (session-level advisory lock)."""
    if wait:
        conn.execute("select pg_advisory_lock(hashtext(%s))", (LOCK_NAME,))
        return True
    row = conn.execute(
        "select pg_try_advisory_lock(hashtext(%s)) as ok", (LOCK_NAME,)
    ).fetchone()
    return bool(row and row["ok"])


def release_lock(conn: psycopg.Connection) -> None:
    conn.execute("select pg_advisory_unlock(hashtext(%s))", (LOCK_NAME,))


@contextmanager
def sync_lock(conn: psycopg.Connection, *, wait: bool = False):
    if not acquire_lock(conn, wait=wait):
        raise RuntimeError("another kg sync worker holds the lock")
    try:
        yield
    finally:
        release_lock(conn)


def _file_uri(path: Path) -> str:
    return file_uri_for(path)


def _read_fm(raw: str) -> tuple[dict[str, Any], str, bool, str | None]:
    """Parse file frontmatter -> (normalized dict, raw fm text, has_fm, warning)."""
    result = split_frontmatter(raw)
    fm = result.frontmatter if isinstance(result.frontmatter, dict) else {}
    fm_text, _body, has_fm = split_raw_frontmatter(raw)
    return normalize_fm(fm), (fm_text if has_fm else ""), has_fm, result.warning


def _get_state(conn: psycopg.Connection, file_uri: str) -> dict[str, Any] | None:
    row = conn.execute(
        "select * from sync_state where file_uri = %s", (file_uri,)
    ).fetchone()
    return dict(row) if row else None


def _set_state(
    conn: psycopg.Connection,
    file_uri: str,
    rel: str,
    *,
    file_sha: str | None,
    db_sha: str | None,
    fm: dict[str, Any],
    fm_text: str,
    state: str = "synced",
) -> None:
    conn.execute(
        """
        insert into sync_state (
          file_uri, path, file_sha, db_sha, db_frontmatter, db_frontmatter_text,
          last_synced_at, state, updated_at
        ) values (%s,%s,%s,%s,%s,%s,now(),%s,now())
        on conflict (file_uri) do update set
          path = excluded.path,
          file_sha = excluded.file_sha,
          db_sha = excluded.db_sha,
          db_frontmatter = excluded.db_frontmatter,
          db_frontmatter_text = excluded.db_frontmatter_text,
          last_synced_at = now(),
          state = excluded.state,
          updated_at = now()
        """,
        (
            file_uri,
            rel,
            file_sha,
            db_sha,
            Jsonb(normalize_fm(fm)),
            fm_text or "",
            state,
        ),
    )


def _doc_row(conn: psycopg.Connection, rel: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        select id, path, type, title, body, hash, file_uri, updated_at, access
        from document
        where path = %s and invalidated_at is null
        """,
        (f"vault://{rel}",),
    ).fetchone()
    return dict(row) if row else None


def _render_current(
    conn: psycopg.Connection,
    rel: str,
    state: dict[str, Any] | None,
    *,
    base_fm: dict[str, Any] | None = None,
    base_fm_text: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    doc = _doc_row(conn, rel)
    if doc is None:
        return "", None
    fm = state["db_frontmatter"] if state is not None else (base_fm or {})
    fm_text = state["db_frontmatter_text"] if state is not None else (base_fm_text or "")
    if not fm:
        fm = base_fm or {}
    rendered = render_note(
        conn,
        rel=rel,
        doc=doc,
        base_fm=fm,
        base_fm_text=(fm_text or None),
        note_type=str(doc.get("type") or "note"),
    )
    return rendered, doc


def import_single_file(conn: psycopg.Connection, vault_root: Path, rel: str) -> dict[str, int]:
    importer = Importer(conn, vault_root=vault_root, force=False)
    importer.import_vault(only_rels={rel})
    return importer.stats


def _claim_for_conflict(
    conn: psycopg.Connection,
    *,
    rel: str,
    conflict_id: str,
    conflict_path: str,
    keys: list[str],
    kind: str,
    access: str = "private",
    extra: dict[str, Any] | None = None,
) -> str:
    value = {
        "kind": kind,
        "path": rel,
        "conflict_path": conflict_path,
        "conflict_keys": keys,
        **(extra or {}),
    }
    claim = writes.assert_claim(
        conn,
        rel,
        "sync_conflict",
        value=value,
        statement=f"sync conflict on {rel} ({kind})",
        access=access,
        confidence=0.5,
        status="candidate",
        source_kind="sync_conflict",
        source_uri=f"sync://conflict/{conflict_id}",
        asserted_by="sync:worker",
        subject_kind="Document",
        source_locator={"path": rel, "conflict_path": conflict_path},
    )
    return str(claim["id"])


def _existing_conflict(
    conn: psycopg.Connection, conflict_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "select * from sync_conflict where id = %s", (conflict_id,)
    ).fetchone()
    return dict(row) if row else None


def record_conflict_copy(
    conn: psycopg.Connection,
    vault_root: Path,
    path: Path,
    base_rel: str,
) -> dict[str, Any]:
    """Record an iCloud conflict copy in the conflict queue without indexing it."""
    rel = path.relative_to(vault_root).as_posix()
    raw = path.read_text(encoding="utf-8", errors="replace")
    fsha = sha256_text(raw)
    file_uri = _file_uri(path)
    conflict_id = stable_id("sync_conflict", file_uri, fsha, "icloud-copy")
    existing = _existing_conflict(conn, conflict_id)
    if existing:
        return existing
    base_path = vault_root / base_rel
    base_sha = (
        sha256_text(base_path.read_text(encoding="utf-8", errors="replace"))
        if base_path.is_file()
        else None
    )
    fm, _fm_text, _has_fm, _warning = _read_fm(raw)
    claim_id = _claim_for_conflict(
        conn,
        rel=base_rel,
        conflict_id=conflict_id,
        conflict_path=rel,
        keys=[],
        kind="icloud-conflict-copy",
        extra={"file_sha": fsha, "base_sha": base_sha},
    )
    conn.execute(
        """
        insert into sync_conflict (
          id, file_uri, path, detected_at, file_sha, db_sha, base_sha,
          file_frontmatter, db_frontmatter, base_frontmatter, conflict_keys,
          conflict_path, status, claim_id, resolution
        ) values (%s,%s,%s,now(),%s,%s,%s,%s,%s,%s,%s,%s,'open',%s,%s)
        on conflict (id) do nothing
        """,
        (
            conflict_id,
            file_uri,
            base_rel,
            fsha,
            base_sha,
            base_sha,
            Jsonb(normalize_fm(fm)),
            Jsonb({}),
            Jsonb({}),
            [],
            rel,
            claim_id,
            "icloud-conflict-copy",
        ),
    )
    return {"id": conflict_id, "path": base_rel, "conflict_path": rel, "claim_id": claim_id}


def _conflict_copy_text(
    rel: str,
    *,
    conflict_keys: list[str],
    file_raw: str,
    file_fm: dict[str, Any],
    db_fm: dict[str, Any],
    base_fm: dict[str, Any],
    db_body: str,
    file_sha: str,
    db_sha: str,
    base_sha: str | None,
) -> str:
    _fm_text, body, _has = split_raw_frontmatter(file_raw)

    def _yaml_block(data: dict[str, Any]) -> str:
        lines: list[str] = []
        for key, value in data.items():
            lines.extend(render_key(str(key), value))
        return "\n".join(lines)

    return (
        f"# Sync conflict: {rel}\n\n"
        f"detected_at: {datetime.now(UTC).isoformat()}\n"
        f"conflict_keys: {json.dumps(conflict_keys)}\n"
        f"file_sha: {file_sha}\n"
        f"db_sha: {db_sha}\n"
        f"base_sha: {base_sha or ''}\n\n"
        "## File frontmatter (current)\n\n```yaml\n"
        + _yaml_block(file_fm)
        + "\n```\n\n"
        "## DB frontmatter (current)\n\n```yaml\n"
        + _yaml_block(db_fm)
        + "\n```\n\n"
        "## Base frontmatter (last synced)\n\n```yaml\n"
        + _yaml_block(base_fm)
        + "\n```\n\n"
        "## File body (current)\n\n"
        + body
        + "\n\n## DB body (current)\n\n"
        + db_body
        + "\n"
    )


def _write_conflict(
    conn: psycopg.Connection,
    vault_root: Path,
    rel: str,
    *,
    file_raw: str,
    file_sha: str,
    db_sha: str,
    base_sha: str | None,
    file_fm: dict[str, Any],
    db_fm: dict[str, Any],
    base_fm: dict[str, Any],
    conflict_keys: list[str],
    doc: dict[str, Any],
    kind: str = "three-way-merge",
) -> dict[str, Any]:
    file_uri = _file_uri(vault_root / rel)
    conflict_id = stable_id(
        "sync_conflict", file_uri, file_sha, db_sha, ",".join(sorted(conflict_keys)), kind
    )
    existing = _existing_conflict(conn, conflict_id)
    if existing:
        return existing
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    conflict_path = vault_root / "conflicts" / f"{rel}.{stamp}.md"
    conflict_path.parent.mkdir(parents=True, exist_ok=True)
    text = _conflict_copy_text(
        rel,
        conflict_keys=conflict_keys,
        file_raw=file_raw,
        file_fm=file_fm,
        db_fm=db_fm,
        base_fm=base_fm,
        db_body=str(doc.get("body") or ""),
        file_sha=file_sha,
        db_sha=db_sha,
        base_sha=base_sha,
    )
    atomic_write_text(conflict_path, text)
    rel_conflict = conflict_path.relative_to(vault_root).as_posix()
    claim_id = _claim_for_conflict(
        conn,
        rel=rel,
        conflict_id=conflict_id,
        conflict_path=rel_conflict,
        keys=conflict_keys,
        kind=kind,
        access=str(doc.get("access") or "private"),
        extra={"file_sha": file_sha, "db_sha": db_sha},
    )
    conn.execute(
        """
        insert into sync_conflict (
          id, file_uri, path, detected_at, file_sha, db_sha, base_sha,
          file_frontmatter, db_frontmatter, base_frontmatter, conflict_keys,
          conflict_path, status, claim_id, resolution
        ) values (%s,%s,%s,now(),%s,%s,%s,%s,%s,%s,%s,%s,'open',%s,%s)
        on conflict (id) do nothing
        """,
        (
            conflict_id,
            file_uri,
            rel,
            file_sha,
            db_sha,
            base_sha,
            Jsonb(normalize_fm(file_fm)),
            Jsonb(normalize_fm(db_fm)),
            Jsonb(normalize_fm(base_fm)),
            conflict_keys,
            rel_conflict,
            claim_id,
            kind,
        ),
    )
    return {"id": conflict_id, "path": rel, "conflict_path": rel_conflict, "claim_id": claim_id}


def _merged_file_text(
    file_raw: str,
    file_fm_text: str | None,
    file_fm: dict[str, Any],
    merged_fm: dict[str, Any],
) -> str:
    """Rewrite the file's frontmatter blocks to carry the merged values, body verbatim."""
    _fm, body, has_fm = split_raw_frontmatter(file_raw)
    blocks = parse_blocks(file_fm_text)
    rendered: list[str] = []
    seen: set[str] = set()
    for key, lines in blocks:
        if key is None:
            rendered.extend(lines)
            continue
        canon_key = "slack" if key == "slack_id" else key
        if key in merged_fm:
            value = merged_fm[key]
            base_val = file_fm.get(key)
            if fm_equiv(canon_key, base_val, value):
                rendered.extend(lines)
            else:
                rendered.extend(render_key(key, value))
            seen.add(key)
            seen.add(canon_key)
        else:
            rendered.extend(lines)
    for key, value in merged_fm.items():
        if key in seen or value in (None, "", []):
            continue
        if key == "access" and value == "private":
            continue
        rendered.extend(render_key(key, value))
    if not has_fm and not rendered:
        return body
    return "---\n" + "\n".join(rendered) + "\n---\n" + body


def _write_projection_guarded(
    path: Path, expected_sha: str, text: str
) -> bool:
    if not path.is_file():
        return False
    raw = path.read_text(encoding="utf-8", errors="replace")
    if sha256_text(raw) != expected_sha:
        return False
    atomic_write_text(path, text)
    return True


def _is_live_vault(vault_root: Path) -> bool:
    live = Path.home() / ".local/share/kb"
    try:
        if vault_root.absolute() == live.absolute():
            return True
    except OSError:
        pass
    try:
        return vault_root.resolve() == live.resolve()
    except OSError:
        return False


def run_cycle(conn: psycopg.Connection, vault_root: Path) -> dict[str, Any]:
    """One pass over the vault: files -> DB, DB -> files, conflicts, deletions."""
    root = Path(vault_root)
    stats: dict[str, Any] = {
        "seen": 0,
        "noop": 0,
        "file_to_db": 0,
        "db_to_file": 0,
        "conflicts": 0,
        "conflict_copies": 0,
        "malformed": 0,
        "deleted": 0,
        "errors": [],
    }
    if not root.is_dir():
        return stats
    managed: dict[str, Path] = {}
    for subdir in MANAGED_DIRS:
        folder = root / subdir
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.md")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if is_ignored_rel(rel):
                continue
            base_rel = conflict_copy_base(path, root)
            if base_rel is not None:
                stats["conflict_copies"] += 1
                record_conflict_copy(conn, root, path, base_rel)
                continue
            managed[rel] = path
    stats["seen"] = len(managed)

    for rel, path in managed.items():
        file_uri = _file_uri(path)
        raw = path.read_text(encoding="utf-8", errors="replace")
        current_sha = sha256_text(raw)
        fm, fm_text, has_fm, warning = _read_fm(raw)
        state = _get_state(conn, file_uri)
        if warning and warning.startswith("malformed"):
            stats["malformed"] += 1
            # Never silently overwrite malformed YAML: de-index? record conflict only.
            conflict = _existing_conflict(
                conn, stable_id("sync_conflict", file_uri, current_sha, "malformed")
            )
            if not conflict:
                conflict_id = stable_id("sync_conflict", file_uri, current_sha, "malformed")
                claim_id = _claim_for_conflict(
                    conn,
                    rel=rel,
                    conflict_id=conflict_id,
                    conflict_path=rel,
                    keys=[],
                    kind="malformed-frontmatter",
                    extra={"warning": warning},
                )
                conn.execute(
                    """
                    insert into sync_conflict (
                      id, file_uri, path, detected_at, file_sha, file_frontmatter,
                      status, claim_id, resolution
                    ) values (%s,%s,%s,now(),%s,%s,'open',%s,'malformed-frontmatter')
                    on conflict (id) do nothing
                    """,
                    (conflict_id, file_uri, rel, current_sha, Jsonb(fm), claim_id),
                )
                stats["conflicts"] += 1
            continue
        if state is None:
            import_single_file(conn, root, rel)
            rendered, doc = _render_current(
                conn, rel, None, base_fm=fm, base_fm_text=(fm_text or None)
            )
            if doc is None:
                stats["errors"].append(f"{rel}: import did not create document")
                continue
            _set_state(
                conn,
                file_uri,
                rel,
                file_sha=current_sha,
                db_sha=sha256_text(rendered),
                fm=fm,
                fm_text=fm_text if has_fm else "",
            )
            stats["file_to_db"] += 1
            continue
        if state.get("state") == "deleted":
            # Resurrected file: treat as fresh import.
            import_single_file(conn, root, rel)
            rendered, doc = _render_current(
                conn, rel, None, base_fm=fm, base_fm_text=(fm_text or None)
            )
            _set_state(
                conn,
                file_uri,
                rel,
                file_sha=current_sha,
                db_sha=sha256_text(rendered),
                fm=fm,
                fm_text=fm_text if has_fm else "",
            )
            stats["file_to_db"] += 1
            continue

        rendered_now, doc = _render_current(conn, rel, state)
        if doc is None:
            stats["errors"].append(f"{rel}: missing document row")
            continue
        rendered_sha = sha256_text(rendered_now)
        file_changed = current_sha != state.get("file_sha") and current_sha != state.get("db_sha")
        echo = current_sha == state.get("db_sha") and current_sha != state.get("file_sha")
        db_changed = rendered_sha != state.get("db_sha")
        if echo:
            conn.execute(
                "update sync_state set file_sha = %s, updated_at = now() where file_uri = %s",
                (current_sha, file_uri),
            )
            state = _get_state(conn, file_uri)
        if not file_changed and not db_changed:
            stats["noop"] += 1
            continue

        if state.get("state") == "conflict":
            existing = conn.execute(
                """
                select 1 from sync_conflict
                where path = %s and status = 'open'
                  and file_sha = %s and db_sha = %s
                limit 1
                """,
                (rel, current_sha, rendered_sha),
            ).fetchone()
            if existing:
                stats["noop"] += 1
                continue

        if not file_changed and db_changed:
            if state.get("state") == "conflict":
                stats["noop"] += 1
                continue
            if _write_projection_guarded(path, current_sha, rendered_now):
                new_fm, new_text, _has, _warn = _read_fm(rendered_now)
                _set_state(
                    conn,
                    file_uri,
                    rel,
                    file_sha=sha256_text(rendered_now),
                    db_sha=rendered_sha,
                    fm=new_fm,
                    fm_text=new_text,
                )
                stats["db_to_file"] += 1
            else:
                stats["conflicts"] += 1
            continue

        if file_changed and not db_changed:
            # Manual file edit, DB unchanged: apply file to DB.
            import_single_file(conn, root, rel)
            rendered_after, doc_after = _render_current(
                conn, rel, None, base_fm=fm, base_fm_text=(fm_text or None)
            )
            if doc_after is None:
                stats["errors"].append(f"{rel}: import did not create document")
                continue
            _set_state(
                conn,
                file_uri,
                rel,
                file_sha=current_sha,
                db_sha=sha256_text(rendered_after),
                fm=fm,
                fm_text=fm_text if has_fm else "",
            )
            stats["file_to_db"] += 1
            continue

        # Both sides changed: 3-way merge.
        base_fm = dict(state.get("db_frontmatter") or {})
        db_fm = canonical_frontmatter(
            conn, rel, str(doc.get("type") or "note"), doc
        )
        entity_note = str(doc.get("type") or "") in KIND_FOR_TYPE
        key_set = set(MANAGED_KEYS) | {"slack_id"}
        if not entity_note:
            key_set &= {"type", "access"}
        conflict_keys: list[str] = []
        for key in sorted(key_set):
            canon_key = "slack" if key == "slack_id" else key
            if key not in db_fm and canon_key not in db_fm:
                continue
            db_val = db_fm.get(canon_key)
            base_val = base_fm.get(key, base_fm.get(canon_key))
            file_val = fm.get(key, fm.get(canon_key))
            file_key_changed = not fm_equiv(canon_key, base_val, file_val)
            db_key_changed = not fm_equiv(canon_key, base_val, db_val)
            if (
                file_key_changed
                and db_key_changed
                and not fm_equiv(canon_key, file_val, db_val)
            ):
                conflict_keys.append(key)
        if conflict_keys:
            conflict = _write_conflict(
                conn,
                root,
                rel,
                file_raw=raw,
                file_sha=current_sha,
                db_sha=rendered_sha,
                base_sha=state.get("file_sha"),
                file_fm=fm,
                db_fm=db_fm,
                base_fm=base_fm,
                conflict_keys=conflict_keys,
                doc=doc,
            )
            conn.execute(
                "update sync_state set state = 'conflict', updated_at = now() where file_uri = %s",
                (file_uri,),
            )
            stats["conflicts"] += 1
            stats.setdefault("conflict_details", []).append(conflict)
            continue
        # No key conflict: merge structured keys (DB wins only for changed keys) and
        # apply the file body; rewrite the live file to the merged projection and import it.
        merged_fm = dict(base_fm)
        merged_fm.update(fm)
        for key in key_set:
            canon_key = "slack" if key == "slack_id" else key
            if canon_key not in db_fm:
                continue
            base_val = base_fm.get(key, base_fm.get(canon_key))
            db_val = db_fm.get(canon_key)
            if not fm_equiv(canon_key, base_val, db_val):
                merged_fm[canon_key] = db_val
        merged_text = _merged_file_text(raw, fm_text if has_fm else None, fm, merged_fm)
        atomic_write_text(path, merged_text)
        import_single_file(conn, root, rel)
        merged_raw_fm, merged_fm_text, _has_m, _warn_m = _read_fm(merged_text)
        rendered_after, doc_after = _render_current(
            conn, rel, None, base_fm=merged_raw_fm, base_fm_text=(merged_fm_text or None)
        )
        if doc_after is None:
            stats["errors"].append(f"{rel}: merge import did not create document")
            continue
        _set_state(
            conn,
            file_uri,
            rel,
            file_sha=sha256_text(merged_text),
            db_sha=sha256_text(rendered_after),
            fm=merged_raw_fm,
            fm_text=merged_fm_text if _has_m else "",
        )
        stats["file_to_db"] += 1

    # Deletions: tombstone documents and invalidate file-sourced claims; never hard delete.
    managed_paths = set(managed)
    state_rows = conn.execute(
        "select file_uri, path, state from sync_state where state <> 'deleted'"
    ).fetchall()
    for row in state_rows:
        rel = row["path"]
        if not rel:
            continue
        first = rel.split("/", 1)[0]
        if first not in MANAGED_DIRS:
            continue
        if rel in managed_paths:
            continue
        path = root / rel
        if path.exists():
            continue
        conn.execute(
            "update document set invalidated_at = now() where path = %s and invalidated_at is null",
            (f"vault://{rel}",),
        )
        conn.execute(
            """
            update claim
            set invalidated_at = coalesce(invalidated_at, now()),
                status = case when status = 'active' then 'superseded' else status end
            where source_id in (select id from source where file_uri = %s)
              and invalidated_at is null
            """,
            (row["file_uri"],),
        )
        conn.execute(
            "update sync_state set state = 'deleted', updated_at = now() where file_uri = %s",
            (row["file_uri"],),
        )
        stats["deleted"] += 1

    # DB -> File for documents created directly in the DB (for example
    # `kb journal append` under KB_KG_ADAPTER): no file existed when the pass
    # started, so the file loop above never saw them. Deleted documents were
    # tombstoned above and are excluded by invalidated_at.
    doc_rows = conn.execute(
        """
        select id, path, type, title, body, hash, file_uri, updated_at, access
        from document
        where path like 'vault://%' and invalidated_at is null
        """
    ).fetchall()
    for row in doc_rows:
        rel = str(row["path"]).removeprefix("vault://")
        first = rel.split("/", 1)[0]
        if first not in MANAGED_DIRS:
            continue
        if rel in managed:
            continue
        path = root / rel
        if path.exists():
            continue
        file_uri = _file_uri(path)
        state = _get_state(conn, file_uri)
        if state is not None and state.get("state") == "deleted":
            state = None
        base_fm = dict(state.get("db_frontmatter") or {}) if state else None
        base_fm_text = (
            str(state.get("db_frontmatter_text") or "") if state else ""
        )
        rendered, doc = _render_current(
            conn,
            rel,
            state,
            base_fm=base_fm,
            base_fm_text=base_fm_text or None,
        )
        if doc is None:
            stats["errors"].append(f"{rel}: missing document row during projection")
            continue
        atomic_write_text(path, rendered)
        rendered_sha = sha256_text(rendered)
        new_fm, new_fm_text, _has_fm, _warning = _read_fm(rendered)
        _set_state(
            conn,
            file_uri,
            rel,
            file_sha=rendered_sha,
            db_sha=rendered_sha,
            fm=new_fm,
            fm_text=new_fm_text,
        )
        managed[rel] = path
        stats["db_to_file"] += 1

    conn.commit()
    return stats


def run_once(
    conn: psycopg.Connection, vault_root: str | Path, *, wait_lock: bool = True
) -> dict[str, Any]:
    with sync_lock(conn, wait=wait_lock):
        return run_cycle(conn, Path(vault_root))


def run_worker(
    *,
    dsn: str | None = None,
    vault_root: str | Path,
    once: bool = True,
    interval: float = 2.0,
    allow_live: bool = False,
) -> dict[str, Any]:
    root = Path(vault_root).expanduser()
    if not allow_live and _is_live_vault(root):
        raise RuntimeError(
            "refusing to run the sync worker against the live vault in phase 1; "
            "use a scratch copy or pass allow_live=True explicitly"
        )
    with connect(dsn) as conn:
        with sync_lock(conn, wait=True):
            if once:
                return run_cycle(conn, root)
            last: dict[str, Any] = {}
            while True:
                last = run_cycle(conn, root)
                time.sleep(max(0.1, float(interval)))
    return last


__all__ = [
    "LOCK_NAME",
    "acquire_lock",
    "import_single_file",
    "record_conflict_copy",
    "release_lock",
    "run_cycle",
    "run_once",
    "run_worker",
    "sync_lock",
]
