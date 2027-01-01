"""Read-only importers for the knowledge-graph prototype.

Sources of truth are never modified:
  * vault markdown notes under ``people/``, ``projects/``, ``products/`` and
    ``decisions/`` (frontmatter fields, wikilinks, H2 decision sections);
  * desk stores at ``<desks>/<desk>/desk.json`` (items, sessions, feeds);
  * the ``.prs`` review cache at ``<desks>/.prs/*.json``.

Each file is imported once per content hash (``ingest_file``). A changed file
replaces only its own claims/documents/episodes; entities are upserted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from kb.core.frontmatter import split as split_frontmatter
from kb.core.markdown import find_wikilinks, split_sections

from .embed import DIM, embed_texts
from .schema import ACCESS_LEVELS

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
        }
        self._entity_cache: dict[tuple[str, str], str] = {}
        self._vault_entities: dict[str, dict[str, Any]] = {}
        self._alias_index: dict[str, str] = {}
        self._slug_index: dict[str, str] = {}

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
        self.conn.execute(
            """
            insert into claim (
              id, subject_id, predicate, object_id, value, statement,
              valid_from, valid_to, source_id, quote, confidence, asserted_by,
              status, superseded_by, access
            ) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            on conflict (id) do update set
              valid_to = excluded.valid_to,
              valid_from = excluded.valid_from,
              status = excluded.status,
              superseded_by = excluded.superseded_by,
              value = excluded.value,
              statement = excluded.statement,
              quote = excluded.quote,
              confidence = excluded.confidence,
              access = excluded.access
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
              updated_at = excluded.updated_at, access = excluded.access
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
        self.conn.execute(
            """
            delete from claim where source_id in (select id from source where file_uri = %s)
            """,
            (file_uri,),
        )
        self.conn.execute("delete from document where file_uri = %s", (file_uri,))
        self.conn.execute("delete from episode where file_uri = %s", (file_uri,))
        self.conn.execute("delete from source where file_uri = %s", (file_uri,))

    def _mark_file(self, file_uri: str, sha: str) -> None:
        self.conn.execute(
            """
            insert into ingest_file (file_uri, sha256, imported_at) values (%s,%s,now())
            on conflict (file_uri) do update set sha256 = excluded.sha256, imported_at = now()
            """,
            (file_uri, sha),
        )

    # ------------------------------------------------------------------ vault
    def import_vault(self) -> None:
        root = self.vault_root
        if not root.is_dir():
            return
        notes: list[dict[str, Any]] = []
        for subdir in ("people", "projects", "products", "decisions"):
            folder = root / subdir
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.md")):
                raw = path.read_text(encoding="utf-8", errors="replace")
                split = split_frontmatter(raw)
                fm = split.frontmatter or {}
                body = split.body
                note_type = str(fm.get("type") or self._default_type(subdir))
                title = first_heading(body) or str(fm.get("title") or path.stem)
                notes.append(
                    {
                        "path": path,
                        "rel": path.relative_to(root).as_posix(),
                        "raw": raw,
                        "fm": fm,
                        "body": body,
                        "type": note_type,
                        "title": title,
                        "access": validate_access(
                            str(fm["access"]) if fm.get("access") else "private"
                        ),
                    }
                )
        # Pass 1: entity skeletons and alias index.
        for note in notes:
            self._vault_entity(note, create=True)
        # Pass 2: claims, documents, chunks, mentions.
        for note in notes:
            self._import_vault_note(note)
        self._import_recorded_decisions(notes)

    def _default_type(self, subdir: str) -> str:
        return {
            "people": "person",
            "projects": "project",
            "products": "product",
            "decisions": "decisions",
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
            "decisions": "Document",
        }
        kind = kind_map.get(note_type, "Document")
        name = note["title"]
        aliases = [a for a in (fm.get("aliases") or []) if isinstance(a, str)]
        aliases.append(note["path"].stem)
        if note_type == "person":
            props = {
                "email": fm.get("email"),
                "slack": fm.get("slack"),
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
            "props": props,
        }
        self._vault_entities[rel] = info
        if create and kind != "Document":
            eid = self.ensure_entity(
                kind, name, aliases=aliases, props=props, access=note["access"]
            )
            info["id"] = eid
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
        self.stats["files_seen"] += 1
        file_uri = note["path"].resolve().as_uri()
        sha = sha256_text(note["raw"])
        if not self._file_changed(file_uri, sha):
            self.stats["files_skipped"] += 1
            return
        self._clear_file(file_uri)
        self.stats["files_imported"] += 1
        access = note["access"]
        fm = note["fm"]
        rel = note["rel"]
        info = self._vault_entities[rel]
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
        if eid:
            self._claim_wikilinks(
                eid, doc_id, note["body"], note, source_id, access, valid_from=last_updated
            )
        if note_type == "person" and eid:
            for pred, field in (
                ("has_email", "email"),
                ("has_title", "title"),
                ("has_github", "github"),
                ("has_slack", "slack"),
            ):
                val = fm.get(field)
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
                )
            for target in fm.get("projects") or []:
                pid = self._resolve_ref(str(target))
                if pid:
                    self.add_claim(
                        subject_id=eid,
                        predicate="works_on",
                        object_id=pid,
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
                )
            if fm.get("product"):
                pid = self._resolve_ref(str(fm["product"]))
                if pid:
                    self.add_claim(
                        subject_id=eid,
                        predicate="part_of",
                        object_id=pid,
                        statement=f"{note['title']} is part of {self._entity_name(pid)}",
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
                        predicate="works_on",
                        object_id=eid,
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
        self._mark_file(file_uri, sha)

    def _import_decision_sections(
        self,
        note: dict[str, Any],
        doc_id: str,
        source_id: str,
        last_updated: datetime,
    ) -> None:
        body = note["body"]
        file_uri = note["path"].resolve().as_uri()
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

    def _import_recorded_decisions(self, notes: list[dict[str, Any]]) -> None:
        for note in notes:
            if note["type"] not in ("product", "project", "person"):
                continue
            file_uri = note["path"].resolve().as_uri()
            sha = sha256_text(note["raw"])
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
        subject_id: str,
        doc_id: str,
        body: str,
        note: dict[str, Any],
        source_id: str,
        access: str,
        *,
        valid_from: datetime | None,
    ) -> None:
        for link in find_wikilinks(body):
            tid = self._resolve_ref(link.raw_text)
            if not tid or tid == subject_id:
                continue
            self.add_mention(doc_id, tid, "mentions")

    # ------------------------------------------------------------------ desk
    def import_desks(self) -> None:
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
        file_uri = path.resolve().as_uri()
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
