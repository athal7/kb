"""Importers for the knowledge graph (vault Markdown, desk stores, PR cache).

Sources of truth are never modified:
  * vault markdown notes under ``people/``, ``projects/``, ``products/``,
    ``decisions/``, ``evaluations/``, ``journal/``, ``desks/`` and
    ``desk-surfaced/`` (frontmatter, wikilinks, H2 decision sections);
  * root alias tables ``names.json``, ``projects.json``,
    ``product-labels.json`` and ``github-repos.json``;
  * optional ``action-items.md`` at the vault root;
  * desk stores at ``<desks>/<desk>/desk.json`` (items, sessions, feeds);
  * the ``.prs`` review cache at ``<desks>/.prs/*.json``.

Each file is imported once per content hash (``ingest_file``). An unchanged
file is skipped with no rows written; a changed file invalidates its own old
claims (no hard deletes) and re-applies its documents/claims/episodes. Entities
are upserted. Machine-local churn and iCloud conflict copies are never indexed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from kb.core.actionitems import ACTION_ITEMS_FILENAME, ActionItemsFile
from kb.core.frontmatter import split as split_frontmatter
from kb.core.markdown import find_wikilinks, split_sections

from .embed import DIM, embed_texts
from .schema import ACCESS_LEVELS
from .vaultfs import (
    MANAGED_DIRS,
    conflict_copy_base,
    is_ignored_rel,
)

NS = uuid.UUID("6f0c2f9e-9d1f-4a09-8d3e-0f6b3c7a2d11")
ZERO_UUID = "00000000-0000-0000-0000-000000000000"

BOT_LOGINS = {"coderabbitai[bot]", "tessl-reviewer[bot]", "github-actions[bot]"}
AUTH_WORDS = (
    "auth",
    "oidc",
    "saml",
    "sso",
    "entra",
    "scim",
    "jwt",
    "login",
    "sign-in",
    "sign in",
    "password",
    "basic-auth",
)
TOPIC_KEYWORDS = {
    "auth": AUTH_WORDS,
    "access": ("access", "permission", "least-privilege", "rbac", "role"),
    "release": ("release", "deploy", "merge", "rollout"),
    "kpi": ("kpi", "okr", "scorecard"),
    "security-review": ("security review", "pentest", "threat model", "vulnerability"),
}
OPEN_ITEM_STATES = {"active", "waiting", "queued", "working"}
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)")
WIKILINK_TARGET_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
PR_REF_RE = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)")
SHORT_PR_RE = re.compile(r"\b([a-z0-9][a-z0-9_.-]*)#(\d+)\b")


def stable_id(*parts: Any) -> str:
    return str(uuid.uuid5(NS, "|".join(str(p) for p in parts)))


def file_uri_for(path: Path) -> str:
    """Logical file URI without resolving symlinks (stable across the iCloud move)."""
    return Path(os.path.abspath(os.fspath(path))).as_uri()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def access_rank(access: str) -> int:
    return {"public": 0, "private": 1, "restricted": 2}.get(access, 1)


def stricter(a: str, b: str) -> str:
    return a if access_rank(a) >= access_rank(b) else b


def validate_access(value: str | None) -> str:
    if value in ACCESS_LEVELS:
        return value
    return "private"


def classify_desk_text(text: str) -> str:
    low = text.lower()
    if re.search(r"\brestricted\b", low):
        return "restricted"
    if re.search(r"\bprivate\b", low):
        return "private"
    return "private"


def classify_desk_item(item: dict[str, Any]) -> str:
    parts = [str(item.get("title") or ""), str(item.get("about") or "")]
    for entry in item.get("feed") or []:
        if isinstance(entry, dict):
            parts.append(str(entry.get("text") or ""))
    return classify_desk_text("\n".join(parts))


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def first_heading(body: str) -> str | None:
    for line in body.splitlines():
        m = re.match(r"^#\s+(.*\S)\s*$", line)
        if m:
            return m.group(1).strip()
    return None


def extract_date(*texts: str) -> datetime | None:
    for text in texts:
        m = DATE_RE.search(text or "")
        if m:
            dt = parse_dt(m.group(1))
            if dt:
                return dt
    return None


def wikilink_targets(text: str) -> list[str]:
    return [m.group(1).strip() for m in WIKILINK_TARGET_RE.finditer(text or "")]


def wikilink_raw(value: Any) -> str:
    """Return the vault frontmatter link text without surrounding brackets."""
    text = str(value).strip()
    if text.startswith("[[") and text.endswith("]]"):
        return text[2:-2].strip()
    return text


def chunk_text(text: str, max_chars: int = 1100, overlap: int = 120) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            window = text[start:end]
            cut = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(". "))
            if cut >= max_chars // 2:
                end = start + cut + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks


class Importer:
    def __init__(
        self,
        conn: psycopg.Connection,
        *,
        vault_root: str | Path | None = None,
        desks_root: str | Path | None = None,
        force: bool = False,
    ) -> None:
        self.conn = conn
        self.vault_root = Path(
            vault_root or os.environ.get("KB_ROOT", str(Path.home() / ".local/share/kb"))
        ).expanduser()
        self.desks_root = Path(
            desks_root
            or os.environ.get(
                "KG_DESKS_ROOT",
                str(Path.home() / ".agent-of-empires/plugin-data/agent-of-empires.desks"),
            )
        ).expanduser()
        self.force = force
        self.stats = {
            "files_seen": 0,
            "files_imported": 0,
            "files_skipped": 0,
            "entities": 0,
            "claims": 0,
            "documents": 0,
            "chunks": 0,
            "episodes": 0,
            "alias_resolved": 0,
            "alias_dangling": 0,
            "alias_unmapped": 0,
            "conflict_copies_skipped": 0,
        }
        self._entity_cache: dict[tuple[str, str], str] = {}
        self._vault_entities: dict[str, dict[str, Any]] = {}
        self._alias_index: dict[str, str] = {}
        self._slug_index: dict[str, str] = {}
        self._db_loaded = False

    # ------------------------------------------------------------------ core
    def ensure_entity(
        self,
        kind: str,
        name: str,
        *,
        aliases: Iterable[str] = (),
        props: dict[str, Any] | None = None,
        access: str = "private",
    ) -> str:
        key = (kind, name)
        if key in self._entity_cache:
            return self._entity_cache[key]
        access = validate_access(access)
        alias_list = sorted({a for a in aliases if a and a != name})
        eid = stable_id("entity", kind, name)
        row = self.conn.execute(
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
                when entity.access = 'restricted' or excluded.access = 'restricted'
                  then 'restricted'
                when entity.access = 'private' or excluded.access = 'private'
                  then 'private'
                else 'public'
              end,
              updated_at = now()
            returning id
            """,
            (eid, kind, name, alias_list, Jsonb(props or {}), access),
        ).fetchone()
        actual_id = str(row["id"])
        self._entity_cache[key] = actual_id
        self.stats["entities"] = len(self._entity_cache)
        return actual_id

    def ensure_source(
        self,
        *,
        kind: str,
        uri: str,
        file_uri: str,
        sha: str,
        access: str,
        locator: dict[str, Any] | None = None,
    ) -> str:
        sid = stable_id("source", kind, uri, sha)
        self.conn.execute(
            """
            insert into source (id, kind, uri, file_uri, locator, sha256, access)
            values (%s, %s, %s, %s, %s, %s, %s)
            on conflict (kind, uri, sha256) do update set
              locator = excluded.locator, access = excluded.access, file_uri = excluded.file_uri
            returning id
            """,
            (
                sid,
                kind,
                uri,
                file_uri,
                Jsonb(locator or {}),
                sha,
                validate_access(access),
            ),
        )
        return sid

    def add_claim(
        self,
        *,
        subject_id: str,
        predicate: str,
        statement: str,
        access: str,
        source_id: str | None,
        object_id: str | None = None,
        value: Any = None,
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
        quote: str | None = None,
        confidence: float = 0.85,
        asserted_by: str = "extract:importer",
        status: str = "active",
        superseded_by: str | None = None,
        claim_id: str | None = None,
        supersede_other: bool = False,
    ) -> str:
        value_key = json.dumps(value, sort_keys=True, default=str) if value is not None else ""
        cid = claim_id or stable_id(
            "claim",
            subject_id,
            predicate,
            object_id or "",
            value_key,
            statement,
            source_id or "",
            valid_from.isoformat() if valid_from else "",
        )
        existing = self.conn.execute(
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
        if existing and not claim_id:
            cid = str(existing["id"])
        self.conn.execute(
            """
            insert into claim (
              id, subject_id, predicate, object_id, value, statement,
              valid_from, valid_to, source_id, quote, confidence, asserted_by,
              status, superseded_by, access, invalidated_at
            ) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,null)
            on conflict (id) do update set
              object_id = excluded.object_id,
              valid_to = excluded.valid_to,
              valid_from = excluded.valid_from,
              status = excluded.status,
              superseded_by = excluded.superseded_by,
              value = excluded.value,
              statement = excluded.statement,
              quote = excluded.quote,
              confidence = excluded.confidence,
              asserted_by = excluded.asserted_by,
              access = excluded.access,
              invalidated_at = null,
              recorded_at = now()
            """,
            (
                cid,
                subject_id,
                predicate,
                object_id,
                Jsonb(value) if value is not None else None,
                statement,
                valid_from,
                valid_to,
                source_id,
                quote,
                confidence,
                asserted_by,
                status,
                superseded_by,
                validate_access(access),
            ),
        )
        if supersede_other:
            self.conn.execute(
                """
                update claim
                set status = 'superseded',
                    superseded_by = %s,
                    valid_to = coalesce(valid_to, %s, now())
                where subject_id = %s and predicate = %s and id <> %s
                  and status = 'active' and valid_to is null
                  and invalidated_at is null
                """,
                (cid, valid_from, subject_id, predicate, cid),
            )
        return cid

    def add_document(
        self,
        *,
        path: str,
        doc_type: str,
        title: str | None,
        body: str,
        access: str,
        file_uri: str,
        updated_at: datetime | None = None,
    ) -> str:
        access = validate_access(access)
        doc_id = stable_id("document", path)
        doc_hash = sha256_text(body)
        self.conn.execute(
            """
            insert into document (id, path, type, title, body, hash, file_uri, updated_at, access)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            on conflict (path) do update set
              type = excluded.type, title = excluded.title, body = excluded.body,
              hash = excluded.hash, file_uri = excluded.file_uri,
              updated_at = excluded.updated_at, access = excluded.access,
              invalidated_at = null
            """,
            (
                doc_id,
                path,
                doc_type,
                title,
                body,
                doc_hash,
                file_uri,
                updated_at or datetime.now(UTC),
                access,
            ),
        )
        self.conn.execute("delete from chunk where document_id = %s", (doc_id,))
        self.conn.execute("delete from mention where document_id = %s", (doc_id,))
        chunks = chunk_text(body)
        if chunks:
            vectors = embed_texts(chunks)
            rows = []
            for ord_, (text, vec) in enumerate(zip(chunks, vectors, strict=True)):
                rows.append(
                    (
                        stable_id("chunk", doc_id, ord_, sha256_text(text)),
                        doc_id,
                        ord_,
                        text,
                        text,
                        str(vec),
                    )
                )
            with self.conn.cursor() as cur:
                cur.executemany(
                    """
                    insert into chunk (id, document_id, ord, text, tsv, embedding)
                    values (%s, %s, %s, %s, to_tsvector('english', %s), %s::vector)
                    on conflict (id) do update set
                      text = excluded.text, tsv = excluded.tsv, embedding = excluded.embedding
                    """,
                    rows,
                )
            self.stats["chunks"] += len(chunks)
        self.stats["documents"] += 1
        return doc_id

    def add_mention(self, document_id: str, entity_id: str, kind: str = "mentions") -> None:
        self.conn.execute(
            """
            insert into mention (document_id, entity_id, kind) values (%s,%s,%s)
            on conflict do nothing
            """,
            (document_id, entity_id, kind),
        )

    def add_episode(
        self,
        *,
        session_key: str | None,
        desk: str,
        scope: str | None,
        at: datetime | None,
        summary: str,
        access: str,
        source_id: str | None,
        file_uri: str,
    ) -> str:
        eid = stable_id("episode", desk, session_key or "", summary, at.isoformat() if at else "")
        vec = embed_texts([summary])[0]
        self.conn.execute(
            """
            insert into episode (
              id, session_key, desk, scope, at, summary, embedding, source_id, file_uri, access
            ) values (%s,%s,%s,%s,%s,%s,%s::vector,%s,%s,%s)
            on conflict (id) do update set
              summary = excluded.summary, embedding = excluded.embedding,
              scope = excluded.scope, access = excluded.access
            """,
            (
                eid,
                session_key,
                desk,
                scope,
                at,
                summary,
                str(vec),
                source_id,
                file_uri,
                validate_access(access),
            ),
        )
        self.stats["episodes"] += 1
        return eid

    # ------------------------------------------------------- ingest tracking
    def _file_changed(self, file_uri: str, sha: str) -> bool:
        if self.force:
            return True
        row = self.conn.execute(
            "select sha256 from ingest_file where file_uri = %s", (file_uri,)
        ).fetchone()
        return not (row and row["sha256"] == sha)

    def _clear_file(self, file_uri: str) -> None:
        """Invalidate the previous import of a changed file without hard deletes."""
        self.conn.execute(
            """
            update claim
            set invalidated_at = coalesce(invalidated_at, now()),
                status = case when status = 'active' then 'superseded' else status end
            where source_id in (select id from source where file_uri = %s)
              and invalidated_at is null
            """,
            (file_uri,),
        )
        # Documents are replaced in place by add_document (same path); chunks and
        # mentions are derived and refreshed there. Sources and episodes stay for audit.
        self.conn.execute(
            "update document set invalidated_at = now() where file_uri = %s",
            (file_uri,),
        )

    def _mark_file(self, file_uri: str, sha: str) -> None:
        self.conn.execute(
            """
            insert into ingest_file (file_uri, sha256, imported_at) values (%s,%s,now())
            on conflict (file_uri) do update set sha256 = excluded.sha256, imported_at = now()
            """,
            (file_uri, sha),
        )

    # ------------------------------------------------------------------ vault
    def _load_db_indexes(self) -> None:
        """Load existing entities and alias mappings so unchanged files still resolve."""
        if self._db_loaded:
            return
        self._db_loaded = True
        rows = self.conn.execute("select id, kind, name, aliases from entity").fetchall()
        for row in rows:
            eid = str(row["id"])
            kind = row["kind"]
            name = row["name"]
            self._entity_cache[(kind, name)] = eid
            for key in [name, *(row["aliases"] or [])]:
                if key:
                    self._alias_index.setdefault(str(key).lower(), eid)
                    self._slug_index.setdefault(slugify(str(key)), eid)
        alias_rows = self.conn.execute(
            """
            select alias_norm, entity_id from alias
            where status = 'resolved' and entity_id is not null
            """
        ).fetchall()
        for row in alias_rows:
            self._alias_index[row["alias_norm"].lower()] = str(row["entity_id"])

    def import_vault(self, *, only_rels: set[str] | None = None) -> None:
        root = self.vault_root
        if not root.is_dir():
            return
        self._load_db_indexes()
        notes: list[dict[str, Any]] = []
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
                if conflict_copy_base(path, root) is not None:
                    self.stats["conflict_copies_skipped"] += 1
                    continue
                if only_rels is not None and rel not in only_rels:
                    continue
                raw = path.read_text(encoding="utf-8", errors="replace")
                split = split_frontmatter(raw)
                fm = split.frontmatter or {}
                body = split.body
                if subdir in ("journal", "desks", "desk-surfaced"):
                    note_type = self._default_type(subdir)
                else:
                    note_type = str(fm.get("type") or self._default_type(subdir))
                title = first_heading(body) or str(fm.get("title") or path.stem)
                file_uri = file_uri_for(path)
                notes.append(
                    {
                        "path": path,
                        "rel": rel,
                        "raw": raw,
                        "fm": fm,
                        "body": body,
                        "type": note_type,
                        "title": title,
                        "file_uri": file_uri,
                        "sha": sha256_text(raw),
                        "access": validate_access(
                            str(fm["access"]) if fm.get("access") else "private"
                        ),
                    }
                )
        changed: list[dict[str, Any]] = []
        for note in notes:
            self.stats["files_seen"] += 1
            if only_rels is None and not self._file_changed(note["file_uri"], note["sha"]):
                self.stats["files_skipped"] += 1
                continue
            changed.append(note)
        # Pass 1: entity skeletons and alias index for changed notes.
        for note in changed:
            self._vault_entity(note, create=True)
        # Pass 2: claims, documents, chunks, mentions.
        for note in changed:
            self._import_vault_note(note)
        if only_rels is None:
            self._import_alias_tables(root)
            self._import_action_items(root)

    def _default_type(self, subdir: str) -> str:
        return {
            "people": "person",
            "projects": "project",
            "products": "product",
            "decisions": "decisions",
            "evaluations": "evaluation",
            "journal": "journal",
            "desks": "desk",
            "desk-surfaced": "desk-surfaced",
        }.get(subdir, "note")

    def _vault_entity(self, note: dict[str, Any], *, create: bool) -> dict[str, Any]:
        rel = note["rel"]
        if rel in self._vault_entities:
            return self._vault_entities[rel]
        note_type = note["type"]
        fm = note["fm"]
        kind_map = {
            "person": "Person",
            "project": "Project",
            "product": "Product",
        }
        kind = kind_map.get(note_type, "Document")
        name = note["title"]
        explicit_aliases = [a for a in (fm.get("aliases") or []) if isinstance(a, str)]
        aliases = list(explicit_aliases)
        aliases.append(note["path"].stem)
        if note_type == "person":
            slack = fm.get("slack_id") if fm.get("slack_id") is not None else fm.get("slack")
            props = {
                "email": fm.get("email"),
                "slack": slack,
                "slack_id": slack,
                "github": fm.get("github"),
                "title": fm.get("title"),
                "team": fm.get("team"),
                "tz": fm.get("tz"),
                "start": str(fm.get("start")) if fm.get("start") else None,
                "last_updated": str(fm.get("last_updated") or ""),
            }
            if fm.get("github"):
                aliases.append(str(fm["github"]))
        elif note_type == "product":
            props = {
                "status": fm.get("status"),
                "linear": fm.get("linear"),
                "github": fm.get("github"),
                "repos": fm.get("repos") or [],
                "last_updated": str(fm.get("last_updated") or ""),
            }
            low = name.lower()
            if low.startswith("0din platform"):
                aliases.extend(["0DIN", "odin", "Odin", "Odin Platform"])
        elif note_type == "project":
            props = {
                "status": fm.get("status"),
                "github": fm.get("github"),
                "linear": fm.get("linear"),
                "last_updated": str(fm.get("last_updated") or ""),
            }
        else:
            props = {"path": rel, "last_updated": str(fm.get("last_updated") or "")}
        props = {k: v for k, v in props.items() if v not in (None, "")}
        eid = None
        info: dict[str, Any] = {
            "id": None,
            "kind": kind,
            "name": name,
            "aliases": aliases,
            "explicit_aliases": explicit_aliases,
            "props": props,
        }
        self._vault_entities[rel] = info
        if create and kind != "Document":
            eid = self.ensure_entity(
                kind, name, aliases=aliases, props=props, access=note["access"]
            )
            info["id"] = eid
            for ord_, alias in enumerate(explicit_aliases):
                self._record_alias(
                    alias,
                    eid,
                    kind=kind,
                    source="vault",
                    ord_=ord_,
                    status="resolved",
                )
            # Repo entities declared by products/projects.
            if note_type == "product":
                self._product_repos(note, eid)
        if eid:
            for key in [name, *aliases, note["path"].stem]:
                self._alias_index.setdefault(key.lower(), eid)
                self._slug_index.setdefault(slugify(key), eid)
        for repo in props.get("repos") or []:
            self._slug_index.setdefault(slugify(str(repo)), self._resolve_repo_id(str(repo), ""))
        return info

    def _record_alias(
        self,
        alias: str,
        entity_id: str | None,
        *,
        kind: str,
        source: str,
        ord_: int = 0,
        status: str = "resolved",
        overwrite: bool = True,
    ) -> None:
        alias = (alias or "").strip()
        if not alias:
            return
        norm = alias.casefold()
        if status == "resolved":
            self.stats["alias_resolved"] += 1
        elif status == "dangling":
            self.stats["alias_dangling"] += 1
        elif status == "unmapped":
            self.stats["alias_unmapped"] += 1
        if overwrite:
            self.conn.execute(
                """
                insert into alias (alias_norm, kind, alias, entity_id, source, ord, status)
                values (%s,%s,%s,%s,%s,%s,%s)
                on conflict (alias_norm, kind, source) do update set
                  alias = excluded.alias,
                  entity_id = excluded.entity_id,
                  ord = excluded.ord,
                  status = excluded.status,
                  updated_at = now()
                where alias.alias is distinct from excluded.alias
                   or alias.entity_id is distinct from excluded.entity_id
                   or alias.ord is distinct from excluded.ord
                   or alias.status is distinct from excluded.status
                """,
                (norm, kind, alias, entity_id, source, ord_, status),
            )
        else:
            self.conn.execute(
                """
                insert into alias (alias_norm, kind, alias, entity_id, source, ord, status)
                values (%s,%s,%s,%s,%s,%s,%s)
                on conflict (alias_norm, kind, source) do nothing
                """,
                (norm, kind, alias, entity_id, source, ord_, status),
            )

    def _resolve_repo_id(self, short_or_full: str, github: str) -> str | None:
        name = short_or_full
        if github:
            urls = [u.strip() for u in github.split(",") if u.strip()]
            for url in urls:
                if url.rstrip("/").split("/")[-1].lower() == short_or_full.lower():
                    parts = url.rstrip("/").split("/")
                    if len(parts) >= 2:
                        name = f"{parts[-2]}/{parts[-1]}"
                    break
        if "/" not in name and not github:
            return None
        repo_id = self.ensure_entity(
            "Repo",
            name,
            aliases=[short_or_full] if short_or_full != name else [],
            props={"github": github or None},
            access="private",
        )
        short = name.split("/")[-1]
        self._slug_index.setdefault(slugify(short), repo_id)
        self._slug_index.setdefault(slugify(name), repo_id)
        self._alias_index.setdefault(short.lower(), repo_id)
        self._alias_index.setdefault(name.lower(), repo_id)
        return repo_id

    def _product_repos(self, note: dict[str, Any], product_id: str) -> list[tuple[str, str]]:
        fm = note["fm"]
        repos = [str(r) for r in (fm.get("repos") or []) if r]
        github = str(fm.get("github") or "")
        urls = [u.strip() for u in github.split(",") if u.strip()]
        if not repos and urls:
            repos = [u.rstrip("/").split("/")[-1] for u in urls]
        pairs: list[tuple[str, str]] = []
        for short in repos:
            url = next(
                (u for u in urls if u.rstrip("/").split("/")[-1].lower() == short.lower()), ""
            )
            repo_id = self._resolve_repo_id(short, url)
            if repo_id:
                pairs.append((repo_id, short))
                self._vault_entities[note["rel"]].setdefault("repo_ids", []).append(
                    (repo_id, short, url)
                )
        return pairs

    def _import_vault_note(self, note: dict[str, Any]) -> None:
        file_uri = note.get("file_uri") or file_uri_for(note["path"])
        sha = note.get("sha") or sha256_text(note["raw"])
        self._clear_file(file_uri)
        self.stats["files_imported"] += 1
        access = note["access"]
        fm = note["fm"]
        rel = note["rel"]
        info = self._vault_entities.get(rel)
        if info is None:
            # Sync worker may import a single file without the pass-1 note cache.
            info = self._vault_entity(note, create=True)
        eid = info.get("id")
        note_type = note["type"]
        last_updated = parse_dt(str(fm.get("last_updated") or "")) or datetime.now(UTC)
        source_id = self.ensure_source(
            kind="vault_note",
            uri=file_uri,
            file_uri=file_uri,
            sha=sha,
            access=access,
            locator={"path": rel},
        )
        doc_id = self.add_document(
            path=f"vault://{rel}",
            doc_type=note_type,
            title=note["title"],
            body=note["body"],
            access=access,
            file_uri=file_uri,
            updated_at=last_updated,
        )
        asserted = "extract:vault_frontmatter"
        self._claim_wikilinks(
            eid, doc_id, note["body"], note, source_id, access, valid_from=last_updated
        )
        if note_type == "person" and eid:
            for pred, field in (
                ("has_email", "email"),
                ("has_title", "title"),
                ("has_github", "github"),
                ("has_slack", "slack_id"),
            ):
                val = fm.get(field)
                if field == "slack_id" and not val:
                    val = fm.get("slack")
                if val:
                    self.add_claim(
                        subject_id=eid,
                        predicate=pred,
                        statement=f"{note['title']} {pred.replace('_', ' ')} is {val}",
                        value={"value": str(val)},
                        access=access,
                        source_id=source_id,
                        valid_from=last_updated,
                        confidence=0.95,
                        asserted_by=asserted,
                        supersede_other=True,
                    )
            team = fm.get("team")
            if team:
                team_id = self.ensure_entity("Team", str(team), access=access)
                self.add_claim(
                    subject_id=eid,
                    predicate="member_of",
                    object_id=team_id,
                    statement=f"{note['title']} is a member of {team}",
                    access=access,
                    source_id=source_id,
                    valid_from=last_updated,
                    confidence=0.9,
                    asserted_by=asserted,
                    supersede_other=True,
                )
            for idx, target in enumerate(fm.get("projects") or []):
                pid = self._resolve_ref(str(target))
                if pid:
                    self.add_claim(
                        subject_id=eid,
                        predicate="works_on",
                        object_id=pid,
                        value={
                            "ord": idx,
                            "target": wikilink_raw(target),
                            "role": "person_projects",
                        },
                        statement=f"{note['title']} works on {self._entity_name(pid)}",
                        access=access,
                        source_id=source_id,
                        valid_from=last_updated,
                        confidence=0.85,
                        asserted_by=asserted,
                    )
        elif note_type == "project" and eid:
            if fm.get("status"):
                self.add_claim(
                    subject_id=eid,
                    predicate="has_status",
                    statement=f"{note['title']} status is {fm['status']}",
                    value={"value": str(fm["status"])},
                    access=access,
                    source_id=source_id,
                    valid_from=last_updated,
                    confidence=0.95,
                    asserted_by=asserted,
                    supersede_other=True,
                )
            if fm.get("github"):
                self.add_claim(
                    subject_id=eid,
                    predicate="has_repo_url",
                    statement=f"{note['title']} repo is {fm['github']}",
                    value={"value": str(fm["github"])},
                    access=access,
                    source_id=source_id,
                    valid_from=last_updated,
                    confidence=0.95,
                    asserted_by=asserted,
                    supersede_other=True,
                )
            if fm.get("product"):
                pid = self._resolve_ref(str(fm["product"]))
                if pid:
                    self.add_claim(
                        subject_id=eid,
                        predicate="part_of",
                        object_id=pid,
                        value={"target": wikilink_raw(fm["product"]), "role": "project_product"},
                        statement=f"{note['title']} is part of {self._entity_name(pid)}",
                        access=access,
                        source_id=source_id,
                        valid_from=last_updated,
                        confidence=0.9,
                        asserted_by=asserted,
                        supersede_other=True,
                    )
            for idx, target in enumerate(fm.get("people") or []):
                person_id = self._resolve_ref(str(target))
                if person_id:
                    self.add_claim(
                        subject_id=person_id,
                        predicate="works_on",
                        object_id=eid,
                        value={
                            "ord": idx,
                            "target": wikilink_raw(target),
                            "role": "project_people",
                        },
                        statement=f"{self._entity_name(person_id)} works on {note['title']}",
                        access=access,
                        source_id=source_id,
                        valid_from=last_updated,
                        confidence=0.85,
                        asserted_by=asserted,
                    )
        elif note_type == "product" and eid:
            if fm.get("status"):
                self.add_claim(
                    subject_id=eid,
                    predicate="has_status",
                    statement=f"{note['title']} status is {fm['status']}",
                    value={"value": str(fm["status"])},
                    access=access,
                    source_id=source_id,
                    valid_from=last_updated,
                    confidence=0.95,
                    asserted_by=asserted,
                    supersede_other=True,
                )
            for repo_id, short, url in info.get("repo_ids", []):
                self.add_claim(
                    subject_id=repo_id,
                    predicate="part_of",
                    object_id=eid,
                    statement=f"repo {self._entity_name(repo_id)} is part of {note['title']}",
                    access=access,
                    source_id=source_id,
                    valid_from=last_updated,
                    confidence=0.9,
                    asserted_by=asserted,
                )
                self.add_claim(
                    subject_id=eid,
                    predicate="has_repo",
                    object_id=repo_id,
                    statement=f"{note['title']} has repo {self._entity_name(repo_id)}",
                    access=access,
                    source_id=source_id,
                    valid_from=last_updated,
                    confidence=0.9,
                    asserted_by=asserted,
                )
            for target in fm.get("people") or []:
                person_id = self._resolve_ref(str(target))
                if person_id:
                    self.add_claim(
                        subject_id=person_id,
                        predicate="owns",
                        object_id=eid,
                        statement=f"{self._entity_name(person_id)} owns {note['title']}",
                        access=access,
                        source_id=source_id,
                        valid_from=last_updated,
                        confidence=0.8,
                        asserted_by=asserted,
                    )
        if note_type == "decisions":
            self._import_decision_sections(note, doc_id, source_id, last_updated)
        if note_type in ("product", "project", "person"):
            self._import_recorded_decisions_note(note)
        self._sync_state_for_note(note)
        self._mark_file(file_uri, sha)

    def _sync_state_for_note(self, note: dict[str, Any]) -> None:
        """Record the per-file hash and DB frontmatter snapshot for 3-way sync."""
        from .projection import normalize_fm, render_note, split_raw_frontmatter

        rel = note["rel"]
        file_uri = note.get("file_uri") or file_uri_for(note["path"])
        sha = note.get("sha") or sha256_text(note["raw"])
        fm_norm = normalize_fm(note["fm"])
        fm_raw, _body, has_fm = split_raw_frontmatter(note["raw"])
        fm_text = fm_raw if has_fm and fm_raw is not None else ""
        self.conn.execute(
            """
            insert into sync_state (
              file_uri, path, file_sha, db_sha, db_frontmatter, db_frontmatter_text,
              last_synced_at, state, updated_at
            ) values (%s,%s,%s,null,%s,%s,now(),'synced',now())
            on conflict (file_uri) do update set
              path = excluded.path,
              file_sha = excluded.file_sha,
              db_frontmatter = excluded.db_frontmatter,
              db_frontmatter_text = excluded.db_frontmatter_text,
              state = 'synced',
              updated_at = now()
            """,
            (file_uri, rel, sha, Jsonb(fm_norm), fm_text),
        )
        doc_row = self.conn.execute(
            """
            select id, path, type, title, body, hash, file_uri, updated_at, access
            from document where path = %s
            """,
            (f"vault://{rel}",),
        ).fetchone()
        if doc_row:
            rendered = render_note(
                self.conn,
                rel=rel,
                doc=dict(doc_row),
                base_fm=fm_norm,
                base_fm_text=fm_text or None,
                note_type=note["type"],
            )
            self.conn.execute(
                "update sync_state set db_sha = %s, last_synced_at = now() where file_uri = %s",
                (sha256_text(rendered), file_uri),
            )

    def _import_decision_sections(
        self,
        note: dict[str, Any],
        doc_id: str,
        source_id: str,
        last_updated: datetime,
    ) -> None:
        body = note["body"]
        file_uri = file_uri_for(note["path"])
        access = note["access"]
        seen: dict[str, int] = {}
        for idx, section in enumerate(split_sections(body)):
            if not section.heading:
                continue
            heading = section.heading
            seen[heading] = seen.get(heading, 0) + 1
            name = heading if seen[heading] == 1 else f"{heading} ({seen[heading]})"
            section_body = section.body.strip()
            if not section_body:
                continue
            eid = self.ensure_entity(
                "Decision",
                name,
                aliases=[],
                props={
                    "file": note["rel"],
                    "heading": heading,
                    "date": str(extract_date(heading) or ""),
                },
                access=access,
            )
            valid_from = extract_date(heading) or last_updated
            src = self.ensure_source(
                kind="vault_decision_section",
                uri=f"{file_uri}#section/{idx}",
                file_uri=file_uri,
                sha=sha256_text(note["raw"]),
                access=access,
                locator={"file": note["rel"], "heading": heading, "ord": idx},
            )
            statement = f"Decision: {heading} — {section_body[:600]}"
            self.add_claim(
                subject_id=eid,
                predicate="decided",
                statement=statement,
                value={"text": section_body[:3000], "heading": heading},
                access=access,
                source_id=src,
                quote=section_body[:1200],
                confidence=0.8,
                asserted_by="extract:vault_decisions",
                valid_from=valid_from,
                valid_to=None,
            )
            self._link_decision_mentions(eid, section_body, note, access, src, valid_from)
            self._tag_topics(eid, heading + "\n" + section_body, access, src, valid_from)
            for target in wikilink_targets(section_body):
                tid = self._resolve_ref(target)
                if tid:
                    self.add_mention(doc_id, tid, "mentions")

    def _import_recorded_decisions_note(self, note: dict[str, Any]) -> None:
        if note["type"] not in ("product", "project", "person"):
            return
        file_uri = note.get("file_uri") or file_uri_for(note["path"])
        sha = note.get("sha") or sha256_text(note["raw"])
        access = note["access"]
        last_updated = parse_dt(str(note["fm"].get("last_updated") or "")) or datetime.now(UTC)
        lines = note["body"].splitlines()
        count = 0
        for idx, line in enumerate(lines):
            m = re.search(r"Recorded decisions?:\s*(.+)", line)
            if not m:
                continue
            count += 1
            bold = re.match(r"^-?\s*\*\*(.+?)(?:\((\d{4}-\d{2}-\d{2})[^)]*\))?\s*:\*\*", line)
            if bold:
                name = re.sub(r"\s+", " ", bold.group(1)).strip().rstrip(":")
            else:
                name = f"{note['title']} recorded decisions {count}"
            if len(name) > 120:
                name = name[:117] + "..."
            eid = self.ensure_entity(
                "Decision",
                name,
                aliases=[],
                props={"file": note["rel"], "line": idx + 1, "kind": "recorded_decision"},
                access=access,
            )
            src = self.ensure_source(
                kind="vault_recorded_decision",
                uri=f"{file_uri}#line/{idx + 1}",
                file_uri=file_uri,
                sha=sha,
                access=access,
                locator={"file": note["rel"], "line": idx + 1},
            )
            quote = m.group(1).strip()[:1500]
            valid_from = extract_date(line) or last_updated
            self.add_claim(
                subject_id=eid,
                predicate="decided",
                statement=f"Decision: {name} — {quote[:700]}",
                value={"text": quote, "heading": name},
                access=access,
                source_id=src,
                quote=quote,
                confidence=0.85,
                asserted_by="extract:vault_recorded_decision",
                valid_from=valid_from,
            )
            self._link_decision_mentions(eid, line, note, access, src, valid_from)
            self._tag_topics(eid, line, access, src, valid_from)

    def _link_decision_mentions(
        self,
        decision_id: str,
        text: str,
        note: dict[str, Any],
        access: str,
        source_id: str,
        valid_from: datetime | None,
    ) -> set[str]:
        linked: set[str] = set()
        for target in wikilink_targets(text):
            tid = self._resolve_ref(target)
            if tid and tid != decision_id:
                linked.add(tid)
                self.add_claim(
                    subject_id=decision_id,
                    predicate="about",
                    object_id=tid,
                    statement=f"{self._entity_name(decision_id)} is about {self._entity_name(tid)}",
                    access=access,
                    source_id=source_id,
                    valid_from=valid_from,
                    confidence=0.9,
                    asserted_by="extract:vault_wikilink",
                )
        candidates = self._entities_for_text(text, exclude=decision_id)
        for tid in candidates:
            if tid in linked:
                continue
            linked.add(tid)
            self.add_claim(
                subject_id=decision_id,
                predicate="about",
                object_id=tid,
                statement=f"{self._entity_name(decision_id)} mentions {self._entity_name(tid)}",
                access=access,
                source_id=source_id,
                valid_from=valid_from,
                confidence=0.6,
                asserted_by="extract:vault_text_match",
            )
        return linked

    def _tag_topics(
        self,
        subject_id: str,
        text: str,
        access: str,
        source_id: str,
        valid_from: datetime | None,
    ) -> None:
        low = text.lower()
        for topic, words in TOPIC_KEYWORDS.items():
            if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words):
                tid = self.ensure_entity("Topic", topic, access=access)
                self.add_claim(
                    subject_id=subject_id,
                    predicate="tagged",
                    object_id=tid,
                    statement=f"{self._entity_name(subject_id)} is tagged {topic}",
                    access=access,
                    source_id=source_id,
                    valid_from=valid_from,
                    confidence=0.7,
                    asserted_by="extract:topic_keywords",
                )
                self._alias_index.setdefault(topic.lower(), tid)

    def _entities_for_text(self, text: str, *, exclude: str | None = None) -> list[str]:
        found: list[str] = []
        low = text.lower()
        keys = sorted(self._alias_index.items(), key=lambda kv: -len(kv[0]))
        for key, eid in keys:
            if len(key) < 4 or eid == exclude:
                continue
            if re.search(r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])", low):
                if eid not in found and self._is_mention_interesting(eid):
                    found.append(eid)
        return found

    def _is_mention_interesting(self, eid: str) -> bool:
        row = self.conn.execute("select kind from entity where id = %s", (eid,)).fetchone()
        return bool(row and row["kind"] in ("Product", "Project", "Repo"))

    def _resolve_ref(self, ref: str) -> str | None:
        text = ref.strip().strip('"')
        if text.startswith("[[") and text.endswith("]]"):
            text = text[2:-2]
        if "|" in text:
            text = text.split("|", 1)[0]
        low = text.lower()
        if low in self._alias_index:
            return self._alias_index[low]
        slug = slugify(text)
        if slug in self._slug_index:
            return self._slug_index[slug]
        if low in self._slug_index:
            return self._slug_index[low]
        return None

    def _entity_name(self, eid: str) -> str:
        row = self.conn.execute("select name from entity where id = %s", (eid,)).fetchone()
        return str(row["name"]) if row else eid

    def _claim_wikilinks(
        self,
        subject_id: str | None,
        doc_id: str,
        body: str,
        note: dict[str, Any],
        source_id: str,
        access: str,
        *,
        valid_from: datetime | None,
    ) -> None:
        del subject_id, note, source_id, access, valid_from
        for link in find_wikilinks(body):
            tid = self._resolve_ref(link.raw_text)
            if tid:
                self.add_mention(doc_id, tid, "mentions")

    # ----------------------------------------------------- alias / action items
    def _find_entity_by_name(
        self, name: str, *, kinds: Sequence[str] | None = None
    ) -> tuple[str, str] | None:
        text = (name or "").strip().strip('"')
        if not text:
            return None
        kind_list = list(kinds) if kinds else None
        row = self.conn.execute(
            """
            select id, kind from entity
            where (%s::text[] is null or kind = any(%s))
              and (
                lower(name) = lower(%s)
                or exists (select 1 from unnest(aliases) a where lower(a) = lower(%s))
              )
            order by (lower(name) = lower(%s)) desc,
                     (case when kind = 'Repo' then 1 else 0 end),
                     name
            limit 1
            """,
            (kind_list, kind_list, text, text, text),
        ).fetchone()
        if row:
            return str(row["id"]), str(row["kind"])
        direct = self._resolve_ref(text)
        if direct:
            row = self.conn.execute(
                "select id, kind from entity where id = %s", (direct,)
            ).fetchone()
            if row and (kind_list is None or row["kind"] in kind_list):
                return str(row["id"]), str(row["kind"])
        return None

    def _import_alias_tables(self, root: Path) -> None:
        specs = (
            "github-repos.json",
            "product-labels.json",
            "projects.json",
            "names.json",
        )
        for fname in specs:
            path = root / fname
            if not path.is_file():
                continue
            self.stats["files_seen"] += 1
            raw = path.read_text(encoding="utf-8", errors="replace")
            sha = sha256_text(raw)
            file_uri = file_uri_for(path)
            if not self._file_changed(file_uri, sha):
                self.stats["files_skipped"] += 1
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            self.stats["files_imported"] += 1
            if fname == "names.json":
                for idx, (key, val) in enumerate(data.items()):
                    key = str(key or "").strip()
                    val = str(val or "").strip()
                    if not key:
                        continue
                    if not val:
                        self._record_alias(
                            key, None, kind="Person", source="json:names",
                            ord_=idx, status="unmapped",
                        )
                        continue
                    hit = self._find_entity_by_name(val, kinds=("Person",))
                    if hit:
                        self._record_alias(
                            key, hit[0], kind="Person", source="json:names", ord_=idx
                        )
                    else:
                        self._record_alias(
                            key, None, kind="Person", source="json:names",
                            ord_=idx, status="dangling",
                        )
            elif fname == "projects.json":
                for idx, (key, val) in enumerate(data.items()):
                    key = str(key or "").strip()
                    val = str(val or "").strip()
                    if not key:
                        continue
                    if not val:
                        self._record_alias(
                            key, None, kind="", source="json:projects",
                            ord_=idx, status="unmapped",
                        )
                        continue
                    hit = self._find_entity_by_name(val, kinds=("Project", "Product"))
                    if hit:
                        self._record_alias(
                            key, hit[0], kind="", source="json:projects", ord_=idx
                        )
                    else:
                        self._record_alias(
                            key, None, kind="", source="json:projects",
                            ord_=idx, status="dangling",
                        )
            elif fname == "product-labels.json":
                for idx, (key, val) in enumerate(data.items()):
                    key = str(key or "").strip()
                    val = str(val or "").strip()
                    if not key:
                        continue
                    if not val:
                        self._record_alias(
                            key, None, kind="", source="json:product-labels",
                            ord_=idx, status="unmapped",
                        )
                        continue
                    hit = self._find_entity_by_name(
                        val, kinds=("Product", "Project", "Repo")
                    )
                    if hit:
                        self._record_alias(
                            key, hit[0], kind="", source="json:product-labels", ord_=idx
                        )
                    else:
                        self._record_alias(
                            key, None, kind="", source="json:product-labels",
                            ord_=idx, status="dangling",
                        )
            else:  # github-repos.json
                org = str(data.get("_org") or "0din-ai").strip()
                idx = 0
                for key, val in data.items():
                    if key == "_org":
                        continue
                    key = str(key or "").strip()
                    val = str(val or "").strip()
                    if not key:
                        continue
                    if not val:
                        self._record_alias(
                            key, None, kind="", source="json:github-repos",
                            ord_=idx, status="unmapped",
                        )
                        idx += 1
                        continue
                    hit = self._find_entity_by_name(
                        val, kinds=("Product", "Project", "Repo")
                    )
                    if hit:
                        self._record_alias(
                            key, hit[0], kind="", source="json:github-repos", ord_=idx
                        )
                        # Also alias the full owner/repo when a Repo entity exists.
                        full_hit = self._find_entity_by_name(
                            f"{org}/{key}", kinds=("Repo",)
                        )
                        if full_hit:
                            self._record_alias(
                                f"{org}/{key}", full_hit[0], kind="",
                                source="json:github-repos", ord_=idx,
                            )
                    else:
                        self._record_alias(
                            key, None, kind="", source="json:github-repos",
                            ord_=idx, status="dangling",
                        )
                    idx += 1
            self._mark_file(file_uri, sha)

    def _import_action_items(self, root: Path) -> None:
        path = root / ACTION_ITEMS_FILENAME
        if not path.is_file():
            return
        self.stats["files_seen"] += 1
        raw = path.read_text(encoding="utf-8", errors="replace")
        sha = sha256_text(raw)
        file_uri = file_uri_for(path)
        if not self._file_changed(file_uri, sha):
            self.stats["files_skipped"] += 1
            return
        try:
            parsed = ActionItemsFile.parse(raw)
        except Exception:
            return
        self._clear_file(file_uri)
        self.stats["files_imported"] += 1
        access = "private"
        source_id = self.ensure_source(
            kind="vault_action_items",
            uri=file_uri,
            file_uri=file_uri,
            sha=sha,
            access=access,
            locator={"file": ACTION_ITEMS_FILENAME},
        )
        doc_id = self.add_document(
            path=f"vault://{ACTION_ITEMS_FILENAME}",
            doc_type="action-items",
            title="Action items",
            body=raw,
            access=access,
            file_uri=file_uri,
            updated_at=datetime.now(UTC),
        )
        for item in parsed.items:
            status = (
                "completed" if item.checked else "in_progress" if item.in_progress else "todo"
            )
            identity = f"{item.source_group or ''}|{item.text}"
            h = sha256_text(identity)[:12]
            name = f"{item.source_group or 'Ongoing'}: {item.text[:100]} [{h}]"
            eid = self.ensure_entity(
                "ActionItem",
                name,
                aliases=[],
                props={
                    "source_group": item.source_group,
                    "text": item.text,
                    "raw_line": item.raw_line,
                    "line_no": item.line_no,
                    "person_prefix": item.person_prefix,
                    "wikilinks": item.wikilinks,
                    "external_links": item.external_links,
                    "linear_refs": item.linear_refs,
                },
                access=access,
            )
            self.add_claim(
                subject_id=eid,
                predicate="has_status",
                statement=f"action item {item.text[:120]} status is {status}",
                value={
                    "value": status,
                    "line_no": item.line_no,
                    "source_group": item.source_group,
                },
                access=access,
                source_id=source_id,
                confidence=0.95,
                asserted_by="extract:action_items",
            )
            for target in item.wikilinks:
                tid = self._resolve_ref(target)
                if tid:
                    self.add_mention(doc_id, tid, "mentions")
        self._mark_file(file_uri, sha)

    # ------------------------------------------------------------------ desk
    def import_desks(self) -> None:
        self._load_db_indexes()
        root = self.desks_root
        if not root.is_dir():
            return
        for desk_dir in sorted(root.iterdir()):
            if not desk_dir.is_dir() or desk_dir.name.startswith("."):
                continue
            desk_file = desk_dir / "desk.json"
            if desk_file.is_file():
                self._import_desk_file(desk_file, desk_dir.name)
        self._import_pr_cache(root / ".prs")

    def _import_desk_file(self, desk_file: Path, desk: str) -> None:
        self.stats["files_seen"] += 1
        raw = desk_file.read_text(encoding="utf-8", errors="replace")
        sha = sha256_text(raw)
        file_uri = desk_file.resolve().as_uri()
        if not self._file_changed(file_uri, sha):
            self.stats["files_skipped"] += 1
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        self._clear_file(file_uri)
        self.stats["files_imported"] += 1
        items = data.get("items") or {}
        if not isinstance(items, dict):
            items = {}
        # Pass 1: ensure PR entities and desk item entities.
        for key, item in items.items():
            if not isinstance(item, dict):
                continue
            item_access = classify_desk_item(item)
            self.ensure_entity(
                "WorkItem",
                f"{desk}:{key}",
                aliases=[key],
                props={
                    "subtype": "DeskItem",
                    "desk": desk,
                    "key": key,
                    "state": item.get("state"),
                    "stage": item.get("stage"),
                    "repo": item.get("repo"),
                    "pr": item.get("pr"),
                    "createdAt": item.get("createdAt"),
                    "closedAt": item.get("closedAt"),
                },
                access=item_access,
            )
            pr_ref = self._item_pr_ref(item)
            if pr_ref:
                self._ensure_pr_stub(pr_ref[0], pr_ref[1], item_access, item)
        # Pass 2: claims, documents, episodes.
        for key, item in items.items():
            if not isinstance(item, dict):
                continue
            self._import_desk_item(desk, key, item, file_uri, sha)
        sessions = data.get("sessions") or {}
        if isinstance(sessions, dict):
            for skey, session in sessions.items():
                if not isinstance(session, dict):
                    continue
                access = classify_desk_text(str(session.get("title") or ""))
                src = self.ensure_source(
                    kind="desk_session",
                    uri=f"{file_uri}#session/{skey}",
                    file_uri=file_uri,
                    sha=sha,
                    access=access,
                    locator={"desk": desk, "session": skey},
                )
                summary = str(session.get("title") or f"{desk}:{skey}")
                self.add_episode(
                    session_key=str(session.get("session") or skey),
                    desk=desk,
                    scope=str(session.get("role") or ""),
                    at=parse_dt(session.get("created")),
                    summary=summary,
                    access=access,
                    source_id=src,
                    file_uri=file_uri,
                )
        desk_feed = data.get("feed") or []
        if isinstance(desk_feed, list):
            for idx, entry in enumerate(desk_feed):
                if not isinstance(entry, dict):
                    continue
                summary = str(entry.get("text") or "")[:1000]
                if not summary:
                    continue
                access = classify_desk_text(summary)
                src = self.ensure_source(
                    kind="desk_feed",
                    uri=f"{file_uri}#feed/{idx}",
                    file_uri=file_uri,
                    sha=sha,
                    access=access,
                    locator={"desk": desk, "feed": idx},
                )
                self.add_episode(
                    session_key=None,
                    desk=desk,
                    scope=str(entry.get("by") or ""),
                    at=parse_dt(entry.get("at")),
                    summary=summary,
                    access=access,
                    source_id=src,
                    file_uri=file_uri,
                )
        self._mark_file(file_uri, sha)

    def _item_pr_ref(self, item: dict[str, Any]) -> tuple[str, int] | None:
        repo = str(item.get("repo") or "").strip()
        pr = item.get("pr") or item.get("num")
        if repo and pr:
            try:
                return repo, int(pr)
            except (TypeError, ValueError):
                pass
        for field in ("about", "title"):
            text = str(item.get(field) or "")
            m = PR_REF_RE.search(text)
            if m:
                return m.group(1), int(m.group(2))
            m = SHORT_PR_RE.search(text)
            if m and m.group(1) in ("odin", "holmgang", "heimdall", "cityhall", "scanner"):
                return f"0din-ai/{m.group(1)}", int(m.group(2))
        return None

    def _ensure_pr_stub(
        self, repo: str, num: int, access: str, item: dict[str, Any]
    ) -> tuple[str, str]:
        short = repo.split("/")[-1]
        name = f"{short}#{num}"
        # Do not let a private desk item downgrade a richer PR-cache entity.
        access = stricter(access, "private")
        eid = self.ensure_entity(
            "WorkItem",
            name,
            aliases=[f"{repo}#{num}"],
            props={
                "subtype": "PR",
                "repo": repo,
                "number": num,
                "title": item.get("title"),
                "head_sha": self._extract_head(item),
            },
            access=access,
        )
        return eid, ""

    def _extract_head(self, item: dict[str, Any]) -> str | None:
        text = " ".join(str(item.get(k) or "") for k in ("about", "title", "note"))
        for entry in item.get("feed") or []:
            if isinstance(entry, dict):
                text += " " + str(entry.get("text") or "")
        m = re.search(r"\bhead\s+([0-9a-f]{7,40})\b", text, re.I)
        return m.group(1) if m else None

    def _import_desk_item(
        self, desk: str, key: str, item: dict[str, Any], file_uri: str, sha: str
    ) -> None:
        access = classify_desk_item(item)
        text = "\n".join(
            [
                str(item.get("title") or ""),
                str(item.get("about") or ""),
                "\n".join(
                    str(e.get("text") or "")
                    for e in (item.get("feed") or [])
                    if isinstance(e, dict)
                ),
            ]
        ).strip()
        source_id = self.ensure_source(
            kind="desk_item",
            uri=f"{file_uri}#items/{key}",
            file_uri=file_uri,
            sha=sha,
            access=access,
            locator={"desk": desk, "item": key},
        )
        item_id = self.ensure_entity("WorkItem", f"{desk}:{key}", aliases=[key], access=access)
        created = parse_dt(item.get("createdAt"))
        closed = parse_dt(item.get("closedAt"))
        state = str(item.get("state") or "unknown")
        stage = item.get("stage")
        title = str(item.get("title") or f"{desk}:{key}")
        self.add_claim(
            subject_id=item_id,
            predicate="state",
            statement=f"{desk}:{key} state is {state}",
            value={
                "state": state,
                "stage": stage,
                "closed_at": closed.isoformat() if closed else None,
            },
            access=access,
            source_id=source_id,
            valid_from=created,
            quote=str(item.get("about") or title)[:500],
            confidence=0.95,
            asserted_by="connector:desk_store",
        )
        if stage:
            self.add_claim(
                subject_id=item_id,
                predicate="stage",
                statement=f"{desk}:{key} stage is {stage}",
                value={"stage": stage},
                access=access,
                source_id=source_id,
                valid_from=created,
                confidence=0.95,
                asserted_by="connector:desk_store",
            )
        pr_ref = self._item_pr_ref(item)
        if pr_ref:
            repo, num = pr_ref
            self._ensure_pr_stub(repo, num, access, item)
            short = repo.split("/")[-1]
            pr_id = self._resolve_ref(f"{short}#{num}") or self._entity_cache.get(
                ("WorkItem", f"{short}#{num}")
            )
            if pr_id:
                self.add_claim(
                    subject_id=item_id,
                    predicate="part_of",
                    object_id=pr_id,
                    statement=f"{desk}:{key} is an item for {short}#{num}",
                    access=access,
                    source_id=source_id,
                    valid_from=created,
                    confidence=0.9,
                    asserted_by="connector:desk_store",
                )
                self._extract_review_request(item, pr_id, short, num, access, source_id, created)
        doc_body = text or title
        self.add_document(
            path=f"desk://{desk}/item/{key}",
            doc_type="desk-item",
            title=f"{desk}:{key} — {title}",
            body=doc_body,
            access=access,
            file_uri=file_uri,
            updated_at=parse_dt(item.get("updatedAt")) or created,
        )

    def _extract_review_request(
        self,
        item: dict[str, Any],
        pr_id: str,
        repo_short: str,
        num: int,
        access: str,
        source_id: str,
        created: datetime | None,
    ) -> None:
        about = str(item.get("about") or "")
        title = str(item.get("title") or "")
        text = f"{title}\n{about}"
        requester = None
        m = re.search(
            r"([A-Za-z0-9_-]+) requested (?:athal7(?:'s)?|your) review on "
            r"(?:[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+#\d+",
            text,
        )
        if m:
            requester = m.group(1)
        m2 = re.search(
            r"Review requested from athal7 by ([A-Za-z0-9_-]+); PR #\d+",
            text,
        )
        if m2:
            requester = m2.group(1)
        if not requester:
            if re.search(r"\bReview\s+\S+#\d+", title) and item.get("state") in OPEN_ITEM_STATES:
                requester = "unknown"
        if not requester:
            return
        athal = self._ensure_person_stub("athal7", access)
        closed = parse_dt(item.get("closedAt"))
        valid_to = closed if item.get("state") not in OPEN_ITEM_STATES and closed else None
        self.add_claim(
            subject_id=pr_id,
            predicate="requested_review",
            object_id=athal,
            statement=f"{repo_short}#{num} review requested from athal7 by {requester}",
            value={"reviewer": "athal7", "requested_by": requester},
            access=access,
            source_id=source_id,
            valid_from=created,
            valid_to=valid_to,
            quote=about[:500],
            confidence=0.9,
            asserted_by="extract:desk_item",
        )

    def _ensure_person_stub(self, login: str, access: str) -> str:
        cached = self._alias_index.get(login.lower())
        if cached:
            row = self.conn.execute("select kind from entity where id=%s", (cached,)).fetchone()
            if row and row["kind"] == "Person":
                return cached
        name = "Andrew Thal" if login == "athal7" else login
        eid = self.ensure_entity(
            "Person",
            name,
            aliases=[login],
            props={"github": login},
            access=access,
        )
        self._alias_index[login.lower()] = eid
        return eid

    # ---------------------------------------------------------------- pr cache
    def _import_pr_cache(self, prs_dir: Path) -> None:
        if not prs_dir.is_dir():
            return
        for path in sorted(prs_dir.glob("*.json")):
            self._import_pr_file(path)

    def _import_pr_file(self, path: Path) -> None:
        self.stats["files_seen"] += 1
        raw = path.read_text(encoding="utf-8", errors="replace")
        sha = sha256_text(raw)
        file_uri = file_uri_for(path)
        if not self._file_changed(file_uri, sha):
            self.stats["files_skipped"] += 1
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        parts = data.get("parts") or {}
        pr = (parts.get("pr") or {}).get("body") or {}
        if not pr:
            return
        self._clear_file(file_uri)
        self.stats["files_imported"] += 1
        stem = path.stem.split("~")
        repo_full = (
            f"{stem[0]}/{stem[1]}" if len(stem) >= 3 else str(pr.get("repository_url") or "")
        )
        num = int(pr.get("number") or (stem[2] if len(stem) >= 3 else 0))
        repo_short = repo_full.split("/")[-1]
        name = f"{repo_short}#{num}"
        access = "private"
        title = str(pr.get("title") or name)
        state = str(pr.get("state") or "unknown")
        head = str((pr.get("head") or {}).get("sha") if isinstance(pr.get("head"), dict) else "")
        base = str((pr.get("base") or {}).get("ref") if isinstance(pr.get("base"), dict) else "")
        url = str(pr.get("html_url") or f"https://github.com/{repo_full}/pull/{num}")
        author = str((pr.get("user") or {}).get("login") or "")
        created = parse_dt(pr.get("created_at"))
        merged = parse_dt(pr.get("merged_at"))
        source_id = self.ensure_source(
            kind="pr_cache",
            uri=file_uri,
            file_uri=file_uri,
            sha=sha,
            access=access,
            locator={"repo": repo_full, "number": num},
        )
        pr_id = self.ensure_entity(
            "WorkItem",
            name,
            aliases=[f"{repo_full}#{num}"],
            props={
                "subtype": "PR",
                "repo": repo_full,
                "number": num,
                "title": title,
                "url": url,
                "state": state,
                "head_sha": head,
                "base": base,
                "author": author,
                "draft": bool(pr.get("draft")),
                "created_at": pr.get("created_at"),
                "merged_at": pr.get("merged_at"),
            },
            access=access,
        )
        repo_id = self._resolve_repo_id(repo_short, f"https://github.com/{repo_full}")
        if repo_id:
            self.add_claim(
                subject_id=pr_id,
                predicate="part_of",
                object_id=repo_id,
                statement=f"{name} is part of {repo_full}",
                access=access,
                source_id=source_id,
                valid_from=created,
                confidence=0.9,
                asserted_by="connector:pr_cache",
            )
        valid_to = merged if state in ("merged", "closed") and merged else None
        self.add_claim(
            subject_id=pr_id,
            predicate="state",
            statement=f"{name} state is {state}",
            value={"state": state, "url": url, "draft": bool(pr.get("draft"))},
            access=access,
            source_id=source_id,
            valid_from=created,
            valid_to=valid_to,
            quote=title,
            confidence=0.95,
            asserted_by="connector:pr_cache",
        )
        if head:
            self.add_claim(
                subject_id=pr_id,
                predicate="head_sha",
                statement=f"{name} head is {head}",
                value={"sha": head, "short": head[:8]},
                access=access,
                source_id=source_id,
                valid_from=created,
                confidence=0.95,
                asserted_by="connector:pr_cache",
            )
        if author:
            person_id = self._ensure_person_stub(author, access)
            self.add_claim(
                subject_id=pr_id,
                predicate="authored_by",
                object_id=person_id,
                statement=f"{name} authored by {author}",
                access=access,
                source_id=source_id,
                valid_from=created,
                confidence=0.95,
                asserted_by="connector:pr_cache",
            )
        self._import_pr_reviews(parts, pr_id, name, head, repo_full, url, file_uri, sha)
        body = f"{title}\n\n{pr.get('body') or ''}".strip()
        self.add_document(
            path=f"pr://{repo_full}/{num}",
            doc_type="pr",
            title=f"{name}: {title}",
            body=body,
            access=access,
            file_uri=file_uri,
            updated_at=created,
        )
        self._mark_file(file_uri, sha)

    def _import_pr_reviews(
        self,
        parts: dict[str, Any],
        pr_id: str,
        name: str,
        head: str,
        repo_full: str,
        url: str,
        file_uri: str,
        sha: str,
    ) -> None:
        reviews = (parts.get("reviews") or {}).get("body") or []
        if not isinstance(reviews, list):
            return
        by_reviewer: dict[str, list[dict[str, Any]]] = {}
        for rev in reviews:
            if not isinstance(rev, dict):
                continue
            login = str((rev.get("user") or {}).get("login") or "")
            if not login or login in BOT_LOGINS or login.endswith("[bot]"):
                continue
            by_reviewer.setdefault(login, []).append(rev)
        for login, revs in by_reviewer.items():
            revs.sort(key=lambda r: str(r.get("submitted_at") or ""))
            person_id = self._ensure_person_stub(login, "private")
            claim_ids: list[str] = []
            parsed: list[tuple[datetime | None, dict[str, Any]]] = []
            for rev in revs:
                parsed.append((parse_dt(rev.get("submitted_at")), rev))
            for i, (at, rev) in enumerate(parsed):
                next_at = parsed[i + 1][0] if i + 1 < len(parsed) else None
                commit = str(rev.get("commit_id") or "")
                state = str(rev.get("state") or "")
                at_head = bool(head and commit == head)
                src = self.ensure_source(
                    kind="pr_review",
                    uri=f"{file_uri}#review/{rev.get('id') or i}",
                    file_uri=file_uri,
                    sha=sha,
                    access="private",
                    locator={
                        "repo": repo_full,
                        "number": name.split("#")[-1],
                        "review": rev.get("id"),
                    },
                )
                cid = self.add_claim(
                    subject_id=pr_id,
                    predicate="reviewed",
                    object_id=person_id,
                    statement=(
                        f"{login} {state} {name} at {commit[:8]} "
                        + (
                            "(current head)"
                            if at_head
                            else "(stale head)"
                            if head
                            else "(unknown head)"
                        )
                    ),
                    value={
                        "reviewer": login,
                        "state": state,
                        "commit_sha": commit,
                        "submitted_at": rev.get("submitted_at"),
                        "at_head": at_head,
                        "url": rev.get("html_url") or url,
                    },
                    access="private",
                    source_id=src,
                    valid_from=at,
                    valid_to=next_at,
                    quote=str(rev.get("body") or "")[:300],
                    confidence=0.95,
                    asserted_by="connector:pr_cache",
                    status="superseded" if next_at else "active",
                )
                claim_ids.append(cid)
            for i, cid in enumerate(claim_ids[:-1]):
                self.conn.execute(
                    "update claim set superseded_by = %s, status = 'superseded' where id = %s",
                    (claim_ids[i + 1], cid),
                )

    # ------------------------------------------------------------- orchestrator
    def run(self) -> dict[str, int]:
        self._load_db_indexes()
        self.import_vault()
        self.import_desks()
        self.conn.commit()
        self.stats["entities"] = self.conn.execute(
            "select count(*) as n from entity"
        ).fetchone()["n"]
        self.stats["claims"] = self.conn.execute(
            "select count(*) as n from claim"
        ).fetchone()["n"]
        self.stats["documents"] = self.conn.execute(
            "select count(*) as n from document"
        ).fetchone()["n"]
        self.stats["vault_documents"] = self.conn.execute(
            """
            select count(*) as n from document
            where path like 'vault://%' and invalidated_at is null
            """
        ).fetchone()["n"]
        self.stats["chunks"] = self.conn.execute(
            "select count(*) as n from chunk"
        ).fetchone()["n"]
        self.stats["episodes"] = self.conn.execute(
            "select count(*) as n from episode"
        ).fetchone()["n"]
        return self.stats


def import_all(
    conn: psycopg.Connection,
    *,
    vault_root: str | Path | None = None,
    desks_root: str | Path | None = None,
    force: bool = False,
) -> dict[str, int]:
    return Importer(
        conn, vault_root=vault_root, desks_root=desks_root, force=force
    ).run()


__all__ = [
    "DIM",
    "ZERO_UUID",
    "Importer",
    "chunk_text",
    "import_all",
    "sha256_text",
    "stable_id",
]
