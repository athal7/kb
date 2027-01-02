"""Read-only Mnemopi (SQLite) -> Postgres kg import.

Reads the Mnemopi root database and every bank database read-only, exports all
source rows to JSONL, and maps the rows into ``claim``/``episode``/``document``
rows in the local ``knowledge`` database:

* ``facts`` / ``memoria_facts`` / ``working_memory`` -> claims;
* ``episodic_memory`` / narrative ``working_memory`` -> episode + insight document;
* ``gists`` -> gist document (exact/prefix duplicates collapse to their parent);
* ``graph_edges`` -> claim links between memory document entities;
* ``annotations`` -> claim properties on the parent memory entity;
* ``triples`` / ``memoria_kg`` -> candidate claims for the review queue;
* ``memoria_instructions`` / ``memoria_preferences`` -> claims;
* ``memoria_timelines`` -> timeline documents (not in the plan table; preserved);
* ``memory_embeddings`` -> dropped and re-embedded with the kg backend;
* operational logs/meta (``consolidation_log``, ``graph_meta``) -> export only.

Every imported row is ``private`` (never ``public``). Sensitivity keywords and
secret-looking strings are redacted and become candidate claims with
``proposed_access='restricted'`` for human review. Exact normalized-text
SHA-256 dedupe collapses duplicates while keeping a source row per original
row; pg_trgm near-duplicates (> 0.7) become review candidates. Unresolvable
graph edges/annotations are quarantined in the report and never deleted from
the export. Re-runs are no-ops keyed by ``(uri, row_sha)`` in ``source``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .embed import active_backend
from .importer import Importer, parse_dt, sha256_text
from .writes import resolve_entity, resolve_or_create_entity, upsert_alias

ZERO_UUID = "00000000-0000-0000-0000-000000000000"
DEFAULT_SOURCE_ROOT = Path.home() / ".config/omp/agent/memories/mnemopi"

TABLE_ORDER = [
    "facts",
    "memoria_facts",
    "working_memory",
    "episodic_memory",
    "gists",
    "memoria_timelines",
    "memoria_instructions",
    "memoria_preferences",
    "triples",
    "memoria_kg",
    "annotations",
    "graph_edges",
    "memory_embeddings",
    "consolidation_log",
    "graph_meta",
    "scratchpad",
    "memory_validations",
    "embedding_refusals",
]
PROCESS_TABLES = [
    "facts",
    "memoria_facts",
    "working_memory",
    "episodic_memory",
    "gists",
    "memoria_timelines",
    "memoria_instructions",
    "memoria_preferences",
    "triples",
    "memoria_kg",
    "annotations",
    "graph_edges",
]
EXTRA_TABLES = [
    "memory_embeddings",
    "consolidation_log",
    "graph_meta",
    "scratchpad",
    "memory_validations",
    "embedding_refusals",
]
CONTENT_TABLES = {"facts", "working_memory", "episodic_memory", "gists"}
PK_COLUMNS = {
    "facts": "fact_id",
    "memoria_facts": "id",
    "working_memory": "id",
    "episodic_memory": "id",
    "gists": "id",
    "memoria_timelines": "event_id",
    "memoria_instructions": "id",
    "memoria_preferences": "id",
    "triples": "id",
    "memoria_kg": "id",
    "annotations": "id",
    "graph_edges": "id",
    "memory_embeddings": "memory_id",
    "consolidation_log": "id",
    "graph_meta": "key",
    "scratchpad": "id",
}
EDGE_PREDICATES = {
    "ctx": "context_of",
    "references": "references",
    "rel": "related_to",
    "related_to": "related_to",
}

SENSITIVE_KEYWORDS = (
    "secret",
    "secrets",
    "token",
    "tokens",
    "password",
    "passwd",
    "api_key",
    "api-key",
    "apikey",
    "private key",
    "private_key",
    "credential",
    "credentials",
    "bearer",
    "authorization",
    "access key",
    "security finding",
    "vulnerability",
    "vulnerabilities",
    "restricted",
    "confidential",
)
_KEYWORD_RE = re.compile(
    r"(?i)\b(" + "|".join(re.escape(k) for k in SENSITIVE_KEYWORDS) + r")\b"
)
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.S,
        ),
    ),
    (
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    ),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("otari_key", re.compile(r"\botk_v1_[A-Za-z0-9_]+\b")),
    (
        "bearer_token",
        re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"),
    ),
    (
        "assignment_secret",
        re.compile(
            r"(?i)\b(password|passwd|api[_-]?key|secret|token|client_secret)\s*[:=]\s*['\"]?([^\s'\"]{8,})"
        ),
    ),
)
_BANK_HASH_RE = re.compile(r"-[a-z0-9]{13}$")
_TITLE_LINE_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Whitespace-collapsed casefolded text for exact dedupe."""
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()


def text_sha(text: str) -> str:
    return sha256_text(normalize_text(text))


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__bytes_b64__": base64.b64encode(value).decode("ascii")}
    return value


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Redact secret-looking strings, returning (redacted text, pattern kinds)."""
    if not text:
        return text, []
    out = text
    kinds: list[str] = []
    for kind, pattern in _SECRET_PATTERNS:
        if kind == "bearer_token":
            def _bearer(match: re.Match[str]) -> str:
                return f"{match.group(1)} [REDACTED:{kind}]"

            new = pattern.sub(_bearer, out)
        elif kind == "assignment_secret":
            def _assign(match: re.Match[str]) -> str:
                return f"{match.group(1)}=[REDACTED:{kind}]"

            new = pattern.sub(_assign, out)
        else:
            new = pattern.sub(lambda _m, k=kind: f"[REDACTED:{k}]", out)
        if new != out:
            kinds.append(kind)
            out = new
    return out, kinds


def redact_obj(value: Any) -> tuple[Any, list[str]]:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        out: list[Any] = []
        kinds: list[str] = []
        for item in value:
            cleaned, found = redact_obj(item)
            out.append(cleaned)
            kinds.extend(found)
        return out, kinds
    if isinstance(value, dict):
        out_dict: dict[str, Any] = {}
        kinds = []
        for key, item in value.items():
            cleaned, found = redact_obj(item)
            out_dict[key] = cleaned
            kinds.extend(found)
        return out_dict, kinds
    return value, []


def assess_text(text: str) -> tuple[str, dict[str, Any]]:
    """Sanitize and classify one text: sensitivity keywords + secret patterns."""
    cleaned, kinds = redact_secrets(text or "")
    keywords = sorted({m.group(1).lower() for m in _KEYWORD_RE.finditer(text or "")})
    return cleaned, {
        "sensitive": bool(keywords or kinds),
        "keywords": keywords,
        "secret_kinds": sorted(set(kinds)),
    }


def map_edge_type(edge_type: str | None) -> str:
    return EDGE_PREDICATES.get((edge_type or "").strip(), (edge_type or "related_to").strip())


def bank_prefix(bank: str) -> str:
    return _BANK_HASH_RE.sub("", bank or "")


def _compact_tokens(text: str) -> str:
    stripped = re.sub(r"\[coding-agent-retain\]", " ", text or "", flags=re.I)
    stripped = re.sub(r"\[CQ-source:[^\]]+\]", " ", stripped, flags=re.I)
    return "".join(re.findall(r"[a-z0-9]+", stripped.casefold()))


def is_prefix_duplicate(text: str, parent_text: str) -> bool:
    """True when a gist is an exact/truncated prefix of its parent memory."""
    compact = _compact_tokens(text)
    parent = _compact_tokens(parent_text)
    if not compact or not parent:
        return False
    if parent.startswith(compact) or compact.startswith(parent):
        return True
    shorter, longer = (compact, parent) if len(compact) <= len(parent) else (parent, compact)
    if len(shorter) < 20:
        return False
    common = 0
    for left, right in zip(shorter, longer, strict=False):
        if left != right:
            break
        common += 1
    return common / len(shorter) >= 0.85


def _pg_trigrams(text: str) -> set[str]:
    """Approximate pg_trgm trigrams: per-word, padded with two spaces, casefolded."""
    trigrams: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", (text or "").casefold()):
        padded = f"  {word} "
        for i in range(len(padded) - 2):
            trigrams.add(padded[i : i + 3])
    return trigrams


def _title_for(text: str, fallback: str) -> str:
    for line in (text or "").splitlines():
        clean = _TITLE_LINE_RE.sub(" ", line).strip()
        if clean:
            return clean[:120]
    return fallback[:120]


def _clamp_confidence(value: Any, default: float = 0.7) -> float:
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, conf))


def _pk_for(table: str, row: dict[str, Any], fallback: int) -> str:
    col = PK_COLUMNS.get(table)
    if col and row.get(col) is not None:
        return str(row[col])
    for key in ("id", "key", "fact_id", "memory_id"):
        if row.get(key) is not None:
            return str(row[key])
    return str(fallback)


def _scan_source(source_root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    root_db = source_root / "mnemopi.db"
    banks_dir = source_root / "banks"
    db_paths: list[tuple[str, Path]] = []
    if root_db.exists():
        db_paths.append(("root", root_db))
    if banks_dir.exists():
        for path in sorted(banks_dir.glob("*/mnemopi.db")):
            db_paths.append((path.parent.name, path))
    records: list[dict[str, Any]] = []
    table_counts: Counter[str] = Counter()
    content_dbs = 0
    graph_meta_only_dbs = 0
    empty_dbs = 0
    for db_name, path in db_paths:
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            empty_dbs += 1
            continue
        conn.row_factory = sqlite3.Row
        try:
            present = {
                r[0]
                for r in conn.execute(
                    "select name from sqlite_master where type='table' and name not like 'sqlite_%'"
                )
            }
            known = [t for t in TABLE_ORDER if t in present]
            extra = sorted(t for t in present if t not in TABLE_ORDER and not t.startswith("fts_"))
            has_content = False
            has_any = False
            for table in [*known, *extra]:
                try:
                    count = conn.execute(f'select count(*) from "{table}"').fetchone()[0]
                except sqlite3.Error:
                    continue
                if not count:
                    continue
                has_any = True
                if table in CONTENT_TABLES:
                    has_content = True
                for idx, raw in enumerate(conn.execute(f'select * from "{table}"')):
                    row = {key: _json_value(raw[key]) for key in raw.keys()}
                    pk = _pk_for(table, row, idx)
                    records.append(
                        {
                            "db": db_name,
                            "table": table,
                            "pk": pk,
                            "row": row,
                            "uri": f"mnemopi://{db_name}/{table}/{pk}",
                        }
                    )
                    table_counts[table] += 1
            if has_content:
                content_dbs += 1
            elif has_any:
                graph_meta_only_dbs += 1
            else:
                empty_dbs += 1
        finally:
            conn.close()
    for rec in records:
        rec["row_sha"] = sha256_text(
            json.dumps(rec["row"], sort_keys=True, default=str, ensure_ascii=False)
        )
    meta = {
        "dbs_total": len(db_paths),
        "content_dbs": content_dbs,
        "graph_meta_only_dbs": graph_meta_only_dbs,
        "empty_dbs": empty_dbs,
        "source_row_counts": dict(sorted(table_counts.items())),
        "rows_total": len(records),
    }
    return records, meta


def export_jsonl(records: list[dict[str, Any]], path: Path) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    order = {name: idx for idx, name in enumerate(TABLE_ORDER)}
    ordered = sorted(
        records,
        key=lambda r: (
            0 if r["db"] == "root" else 1,
            r["db"],
            order.get(r["table"], len(order)),
            r["table"],
            r["pk"],
        ),
    )
    digest = hashlib.sha256()
    with path.open("w", encoding="utf-8") as fh:
        for rec in ordered:
            line = json.dumps(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "row": rec["row"],
                },
                sort_keys=True,
                default=str,
                ensure_ascii=False,
            )
            data = (line + "\n").encode("utf-8")
            digest.update(data)
            fh.write(line + "\n")
    return {
        "path": str(path),
        "rows": len(ordered),
        "bytes": path.stat().st_size,
        "sha256": digest.hexdigest(),
    }


class MnemopiImporter:
    """Map Mnemopi SQLite rows into the kg Postgres schema."""

    def __init__(
        self,
        conn: psycopg.Connection,
        *,
        source_root: str | Path | None = None,
        dry_run: bool = False,
    ) -> None:
        self.conn = conn
        self.source_root = Path(
            source_root
            or os.environ.get("KG_MNEMOPI_ROOT", str(DEFAULT_SOURCE_ROOT))
        ).expanduser()
        self.dry_run = dry_run
        self.importer = Importer(conn)
        self.existing_pairs: set[tuple[str, str]] = set()
        self.existing_locators: dict[tuple[str, str], dict[str, Any]] = {}
        self.canonical: dict[str, dict[str, Any]] = {}
        self.memory_entities: dict[str, dict[str, str]] = defaultdict(dict)
        self.memory_targets: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        self.anchors: dict[str, str] = {}
        self.outcomes: Counter[str] = Counter()
        self.table_stats: dict[str, Counter[str]] = defaultdict(Counter)
        self.unchanged_by_outcome: Counter[str] = Counter()
        self.dedupe_log: list[dict[str, Any]] = []
        self.quarantine_log: list[dict[str, Any]] = []
        self.sensitive_log: list[dict[str, Any]] = []
        self.near_dupe_log: list[dict[str, Any]] = []
        self.review_claim_ids: list[str] = []
        self._near_index: dict[str, list[int]] | None = None
        self._near_claims: list[tuple[str, str, set[str]]] = []
        self._near_by_id: dict[str, int] = {}
        self._doc_near_index: dict[str, list[int]] | None = None
        self._doc_near_rows: list[tuple[str, str, set[str]]] = []
        self._doc_near_by_id: dict[str, int] = {}
        self.export_info: dict[str, Any] | None = None
        self.source_meta: dict[str, Any] = {}
        self._load_existing()

    def _load_existing(self) -> None:
        rows = self.conn.execute(
            "select uri, sha256, locator from source where kind = 'mnemopi'"
        ).fetchall()
        for row in rows:
            uri = str(row["uri"])
            sha = str(row["sha256"])
            loc = row["locator"] if isinstance(row["locator"], dict) else {}
            self.existing_pairs.add((uri, sha))
            self.existing_locators[(uri, sha)] = loc
            if loc.get("text_key") and loc.get("outcome") in ("imported", "candidate"):
                self.canonical.setdefault(
                    str(loc["text_key"]),
                    {
                        "target_kind": loc.get("target_kind"),
                        "target_id": loc.get("target_id"),
                        "entity_id": loc.get("memory_entity_id"),
                        "uri": loc.get("canonical_uri") or uri,
                        "text": None,
                    },
                )
            db = loc.get("db")
            mem_id = loc.get("memory_row_id")
            mem_entity = loc.get("memory_entity_id")
            if db and mem_id and mem_entity:
                self.memory_entities[str(db)][str(mem_id)] = str(mem_entity)
                self.memory_targets[str(db)][str(mem_id)] = {
                    "target_kind": loc.get("target_kind"),
                    "target_id": loc.get("target_id"),
                    "entity_id": str(mem_entity),
                    "uri": loc.get("canonical_uri") or uri,
                    "text": None,
                }

    def _count(self, table: str, outcome: str) -> None:
        self.table_stats[table][outcome] += 1
        self.outcomes[outcome] += 1

    def _source_for(self, rec: dict[str, Any], locator: dict[str, Any]) -> str:
        return self.importer.ensure_source(
            kind="mnemopi",
            uri=rec["uri"],
            file_uri=f"mnemopi://{rec['db']}",
            sha=rec["row_sha"],
            access="private",
            locator=locator,
        )

    def _update_source_locator(self, source_id: str, locator: dict[str, Any]) -> None:
        self.conn.execute(
            "update source set locator = %s where id = %s",
            (Jsonb(locator), source_id),
        )

    def _base_locator(self, rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "db": rec["db"],
            "table": rec["table"],
            "pk": rec["pk"],
            "bank": rec["db"] if rec["db"] != "root" else "global",
            "source_uri": rec["uri"],
        }

    def _bank_anchor(self, db: str) -> str:
        if db in self.anchors:
            return self.anchors[db]
        conn = self.conn
        if db == "root":
            name = "Mnemopi root"
            existing = resolve_entity(conn, name, kind="Session", scopes=None)
            if existing:
                eid = str(existing["id"])
            else:
                eid = resolve_or_create_entity(
                    conn,
                    name,
                    kind="Session",
                    aliases=["mnemopi:root"],
                    props={"mnemopi_bank": "root", "scope": "global"},
                    access="private",
                    scopes=None,
                )
            self.anchors[db] = eid
            return eid
        prefix = bank_prefix(db)
        eid = None
        for candidate in (prefix, db):
            for kind in ("Project", "Repo", "Product", "System", "Decision"):
                existing = resolve_entity(conn, candidate, kind=kind, scopes=None)
                if existing:
                    eid = str(existing["id"])
                    upsert_alias(
                        conn, db, eid, kind=existing["kind"], source="mnemopi", overwrite=False
                    )
                    break
            if eid:
                break
        if not eid:
            name = f"Mnemopi bank {db}"
            existing = resolve_entity(conn, name, kind="Session", scopes=None)
            if existing:
                eid = str(existing["id"])
            else:
                eid = resolve_or_create_entity(
                    conn,
                    name,
                    kind="Session",
                    aliases=[db],
                    props={"mnemopi_bank": db, "session_key": db},
                    access="private",
                    scopes=None,
                )
        self.anchors[db] = eid
        return eid

    def _ensure_entity_id(
        self,
        kind: str,
        name: str,
        *,
        aliases: tuple[str, ...] = (),
        props: dict[str, Any] | None = None,
    ) -> str:
        existing = resolve_entity(self.conn, name, kind=kind, scopes=None)
        if existing:
            return str(existing["id"])
        return resolve_or_create_entity(
            self.conn,
            name,
            kind=kind,
            aliases=aliases,
            props=props or {},
            access="private",
            scopes=None,
        )

    def _ensure_ref_entity(self, ref: str, default_kind: str = "Topic") -> str:
        text = (ref or "").strip()
        if not text:
            text = "(empty)"
        existing = resolve_entity(self.conn, text, kind=None, scopes=None)
        if existing:
            return str(existing["id"])
        return resolve_or_create_entity(
            self.conn,
            text,
            kind=None,
            default_kind=default_kind,
            access="private",
            scopes=None,
        )

    def _memory_entity(
        self, rec: dict[str, Any], row_id: str, *, table: str, extra_props: dict[str, Any] | None
    ) -> str:
        db = rec["db"]
        if row_id in self.memory_entities[db]:
            return self.memory_entities[db][row_id]
        name = f"mnemopi://{db}/{table}/{row_id}"
        eid = self._ensure_entity_id(
            "Document",
            name,
            props={
                "mnemopi_id": row_id,
                "mnemopi_table": table,
                "mnemopi_bank": db,
                **(extra_props or {}),
            },
        )
        self.memory_entities[db][row_id] = eid
        return eid

    def _entity_name(self, entity_id: str | None) -> str:
        if not entity_id:
            return ""
        row = self.conn.execute(
            "select name from entity where id = %s", (entity_id,)
        ).fetchone()
        return str(row["name"]) if row else ""

    def _write_source_only(
        self,
        rec: dict[str, Any],
        locator: dict[str, Any],
        *,
        table: str,
        outcome: str,
        log: list[dict[str, Any]] | None = None,
        log_extra: dict[str, Any] | None = None,
    ) -> None:
        sid = self._source_for(rec, locator)
        locator["source_id"] = sid
        self._update_source_locator(sid, locator)
        self._count(table, outcome)
        if log is not None:
            entry = {
                "db": rec["db"],
                "table": table,
                "pk": rec["pk"],
                "uri": rec["uri"],
            }
            entry.update(log_extra or {})
            log.append(entry)

    def _ensure_near_index(self) -> None:
        if self._near_index is not None:
            return
        self._near_index = defaultdict(list)
        rows = self.conn.execute(
            """
            select id, statement from claim
            where access = any(array['private','restricted'])
            """
        ).fetchall()
        for row in rows:
            cid = str(row["id"])
            statement = str(row["statement"])
            trigrams = _pg_trigrams(statement)
            idx = len(self._near_claims)
            self._near_claims.append((cid, statement, trigrams))
            self._near_by_id[cid] = idx
            for tri in trigrams:
                self._near_index[tri].append(idx)

    def _index_claim(self, claim_id: str, statement: str) -> None:
        if self._near_index is None or claim_id in self._near_by_id:
            return
        trigrams = _pg_trigrams(statement)
        idx = len(self._near_claims)
        self._near_claims.append((claim_id, statement, trigrams))
        self._near_by_id[claim_id] = idx
        for tri in trigrams:
            self._near_index[tri].append(idx)

    def _near_dupe_claim(self, claim_id: str, statement: str) -> dict[str, Any] | None:
        if len((statement or "").strip()) < 20:
            return None
        self._ensure_near_index()
        trigrams = _pg_trigrams(statement)
        if not trigrams:
            return None
        shared_counts: dict[int, int] = {}
        for tri in trigrams:
            for idx in self._near_index.get(tri, ()):
                shared_counts[idx] = shared_counts.get(idx, 0) + 1
        candidates: list[tuple[float, str]] = []
        for idx, shared in shared_counts.items():
            other_id, _other_statement, other_trigrams = self._near_claims[idx]
            if other_id == claim_id:
                continue
            total = len(trigrams) + len(other_trigrams)
            if not total:
                continue
            approx = 2 * shared / total
            if approx < 0.45:
                continue
            candidates.append((approx, other_id))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        candidate_ids = [cid for _score, cid in candidates[:20]]
        rows = self.conn.execute(
            """
            select id, similarity(statement, %s) as sim
            from claim
            where id = any(%s::uuid[])
              and id <> %s::uuid
              and similarity(statement, %s) > 0.7
            order by sim desc, id
            limit 1
            """,
            (statement, candidate_ids, claim_id, statement),
        ).fetchall()
        if not rows:
            return None
        row = rows[0]
        return {"id": str(row["id"]), "sim": round(float(row["sim"]), 4)}

    def _ensure_doc_near_index(self) -> None:
        if self._doc_near_index is not None:
            return
        self._doc_near_index = defaultdict(list)
        rows = self.conn.execute(
            "select id, path, left(body, 1000) as body from document"
        ).fetchall()
        for row in rows:
            did = str(row["id"])
            prefix = str(row["body"] or "")
            trigrams = _pg_trigrams(prefix)
            idx = len(self._doc_near_rows)
            self._doc_near_rows.append((did, str(row["path"]), trigrams))
            self._doc_near_by_id[did] = idx
            for tri in trigrams:
                self._doc_near_index[tri].append(idx)

    def _index_doc(self, doc_id: str, text: str) -> None:
        if self._doc_near_index is None or doc_id in self._doc_near_by_id:
            return
        prefix = (text or "")[:1000]
        trigrams = _pg_trigrams(prefix)
        idx = len(self._doc_near_rows)
        self._doc_near_rows.append((doc_id, "", trigrams))
        self._doc_near_by_id[doc_id] = idx
        for tri in trigrams:
            self._doc_near_index[tri].append(idx)

    def _near_dupe_doc(self, doc_id: str, text: str) -> dict[str, Any] | None:
        if len((text or "").strip()) < 20:
            return None
        self._ensure_doc_near_index()
        trigrams = _pg_trigrams((text or "")[:1000])
        if not trigrams:
            return None
        shared_counts: dict[int, int] = {}
        for tri in trigrams:
            for idx in self._doc_near_index.get(tri, ()):
                shared_counts[idx] = shared_counts.get(idx, 0) + 1
        candidates: list[tuple[float, str]] = []
        for idx, shared in shared_counts.items():
            other_id, _path, other_trigrams = self._doc_near_rows[idx]
            if other_id == doc_id:
                continue
            total = len(trigrams) + len(other_trigrams)
            if not total:
                continue
            approx = 2 * shared / total
            if approx < 0.45:
                continue
            candidates.append((approx, other_id))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        candidate_ids = [cid for _score, cid in candidates[:20]]
        rows = self.conn.execute(
            """
            select id, path, similarity(left(body, 1000), left(%s, 1000)) as sim
            from document
            where id = any(%s::uuid[])
              and id <> %s::uuid
              and similarity(left(body, 1000), left(%s, 1000)) > 0.7
            order by sim desc, id
            limit 1
            """,
            (text, candidate_ids, doc_id, text),
        ).fetchall()
        if not rows:
            return None
        row = rows[0]
        return {"id": str(row["id"]), "path": row["path"], "sim": round(float(row["sim"]), 4)}

    def _add_claim(
        self,
        rec: dict[str, Any],
        *,
        subject_id: str,
        predicate: str,
        statement: str,
        source_id: str,
        locator: dict[str, Any],
        quote: str | None = None,
        value: Any = None,
        object_id: str | None = None,
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
        confidence: float = 0.7,
        asserted_by: str,
        status: str = "active",
        check_near_dupe: bool = True,
    ) -> tuple[str, str]:
        cid = self.importer.add_claim(
            subject_id=subject_id,
            predicate=predicate,
            statement=statement,
            access="private",
            source_id=source_id,
            object_id=object_id,
            value=value,
            valid_from=valid_from,
            valid_to=valid_to,
            quote=quote,
            confidence=confidence,
            asserted_by=asserted_by,
            status=status,
            superseded_by=None,
        )
        # Keep the in-memory trigram index current for later claims in this run.
        self._index_claim(cid, statement)
        final_status = status
        if check_near_dupe and status == "active":
            near = self._near_dupe_claim(cid, statement)
            if near:
                self.conn.execute(
                    "update claim set status = 'candidate' where id = %s", (cid,)
                )
                final_status = "candidate"
                locator["near_duplicate_of"] = near["id"]
                locator["near_duplicate_similarity"] = near["sim"]
                self.near_dupe_log.append(
                    {
                        "db": rec["db"],
                        "table": rec["table"],
                        "pk": rec["pk"],
                        "uri": rec["uri"],
                        "target_id": cid,
                        "similar_to": near["id"],
                        "similarity": near["sim"],
                        "kind": "claim",
                    }
                )
        locator["target_kind"] = "claim"
        locator["target_id"] = cid
        locator["status"] = final_status
        locator["outcome"] = "candidate" if final_status == "candidate" else "imported"
        return cid, final_status

    def _add_review_claim(
        self,
        *,
        entity_id: str,
        predicate: str,
        statement: str,
        value: dict[str, Any],
        source_id: str,
        confidence: float = 0.5,
    ) -> str:
        cid = self.importer.add_claim(
            subject_id=entity_id,
            predicate=predicate,
            statement=statement,
            access="private",
            source_id=source_id,
            value=value,
            confidence=confidence,
            asserted_by="mnemopi:review",
            status="candidate",
            superseded_by=None,
        )
        self.review_claim_ids.append(cid)
        return cid

    def _insert_document(
        self,
        rec: dict[str, Any],
        *,
        body: str,
        doc_type: str,
        title: str,
        memory_row_id: str,
        text_key: str,
        create_episode: bool,
        episode_session_key: str | None,
        episode_desk: str | None,
        episode_scope: str | None,
        episode_at: datetime | None,
        extra_locator: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        db = rec["db"]
        cleaned, info = assess_text(body)
        sensitive = info["sensitive"]
        memory_entity = self._memory_entity(rec, memory_row_id, table=rec["table"], extra_props={})
        path = f"mnemopi/{db}/{rec['table']}/{rec['pk']}.md"
        locator = {
            **self._base_locator(rec),
            "text_key": text_key,
            "text_sha": text_key.split(":", 1)[-1],
            "memory_row_id": memory_row_id,
            "memory_entity_id": memory_entity,
            "outcome": "candidate" if sensitive else "imported",
            "sensitive": sensitive,
            "sensitivity_keywords": info["keywords"],
            "redaction_kinds": info["secret_kinds"],
        }
        if extra_locator:
            locator.update(extra_locator)
        source_id = self._source_for(rec, locator)
        doc_id = self.importer.add_document(
            path=path,
            doc_type=doc_type,
            title=title,
            body=cleaned,
            access="private",
            file_uri=rec["uri"],
            updated_at=episode_at or parse_dt(rec["row"].get("created_at")),
        )
        episode_id = None
        if create_episode:
            episode_id = self.importer.add_episode(
                session_key=episode_session_key,
                desk=episode_desk or db,
                scope=episode_scope or db,
                at=episode_at,
                summary=cleaned,
                access="private",
                source_id=source_id,
                file_uri=rec["uri"],
            )
        review_ids: list[str] = []
        if sensitive:
            locator["review_reason"] = "sensitivity"
            locator["proposed_access"] = "restricted"
            review_ids.append(
                self._add_review_claim(
                    entity_id=memory_entity,
                    predicate="sensitivity_review",
                    statement=(
                        f"Mnemopi {rec['table']} row {rec['uri']} needs restricted-access review"
                    ),
                    value={
                        "source_uri": rec["uri"],
                        "proposed_access": "restricted",
                        "keywords": info["keywords"],
                        "secret_kinds": info["secret_kinds"],
                    },
                    source_id=source_id,
                )
            )
            self.sensitive_log.append(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "uri": rec["uri"],
                    "target_kind": "document",
                    "target_id": doc_id,
                    "review_claim_ids": review_ids,
                    "keywords": info["keywords"],
                    "secret_kinds": info["secret_kinds"],
                    "proposed_access": "restricted",
                }
            )
        self._index_doc(doc_id, cleaned)
        near = self._near_dupe_doc(doc_id, cleaned)
        if near:
            locator["near_duplicate_of"] = near["id"]
            locator["near_duplicate_similarity"] = near["sim"]
            review_ids.append(
                self._add_review_claim(
                    entity_id=memory_entity,
                    predicate="near_duplicate_review",
                    statement=(
                        f"Mnemopi {rec['table']} row {rec['uri']} is a near-duplicate "
                        f"({near['sim']:.2f}) of {near['path']}"
                    ),
                    value={
                        "source_uri": rec["uri"],
                        "similar_document_id": near["id"],
                        "similar_path": near["path"],
                        "similarity": near["sim"],
                    },
                    source_id=source_id,
                )
            )
            self.near_dupe_log.append(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "uri": rec["uri"],
                    "target_kind": "document",
                    "target_id": doc_id,
                    "similar_to": near["id"],
                    "similar_path": near["path"],
                    "similarity": near["sim"],
                    "kind": "document",
                }
            )
        outcome = "candidate" if (sensitive or near) else "imported"
        locator.update(
            {
                "target_kind": "document",
                "target_id": doc_id,
                "episode_id": episode_id,
                "review_claim_ids": review_ids,
                "outcome": outcome,
            }
        )
        if review_ids:
            locator["review_reason"] = ",".join(
                sorted(
                    {
                        *(["sensitivity"] if sensitive else []),
                        *(["near_duplicate"] if near else []),
                    }
                )
            )
        self._update_source_locator(source_id, locator)
        self.canonical[text_key] = {
            "target_kind": "document",
            "target_id": doc_id,
            "entity_id": memory_entity,
            "uri": rec["uri"],
            "text": cleaned,
        }
        self.memory_entities[db][memory_row_id] = memory_entity
        self.memory_targets[db][memory_row_id] = {
            "target_kind": "document",
            "target_id": doc_id,
            "entity_id": memory_entity,
            "uri": rec["uri"],
            "text": cleaned,
        }
        self._count(rec["table"], outcome)
        return {
            "source_id": source_id,
            "document_id": doc_id,
            "episode_id": episode_id,
            "entity_id": memory_entity,
            "locator": locator,
            "outcome": outcome,
            "cleaned": cleaned,
            "sensitive": sensitive,
            "info": info,
            "review_ids": review_ids,
            "near": near,
        }

    def _finish_dedupe(
        self,
        rec: dict[str, Any],
        canon: dict[str, Any],
        *,
        reason: str,
        memory_row_id: str | None = None,
        extra_locator: dict[str, Any] | None = None,
        map_memory: bool = True,
    ) -> None:
        db = rec["db"]
        entity_id = canon.get("entity_id")
        if memory_row_id and map_memory:
            if not entity_id:
                entity_id = self._memory_entity(
                    rec, memory_row_id, table=rec["table"], extra_props={}
                )
                canon["entity_id"] = entity_id
            self.memory_entities[db][memory_row_id] = str(entity_id)
            self.memory_targets[db][memory_row_id] = {
                "target_kind": canon.get("target_kind"),
                "target_id": canon.get("target_id"),
                "entity_id": str(entity_id),
                "uri": canon.get("uri"),
                "text": canon.get("text"),
            }
        locator = {
            **self._base_locator(rec),
            "outcome": "deduped",
            "dedupe_reason": reason,
            "canonical_uri": canon.get("uri"),
            "target_kind": canon.get("target_kind"),
            "target_id": canon.get("target_id"),
        }
        if memory_row_id:
            locator["memory_row_id"] = memory_row_id
            if entity_id:
                locator["memory_entity_id"] = entity_id
        locator.update(extra_locator or {})
        self._write_source_only(
            rec,
            locator,
            table=rec["table"],
            outcome="deduped",
            log=self.dedupe_log,
            log_extra={
                "canonical_uri": canon.get("uri"),
                "target_kind": canon.get("target_kind"),
                "target_id": canon.get("target_id"),
                "reason": reason,
            },
        )

    def _handle_fact_like(
        self,
        rec: dict[str, Any],
        *,
        text: str,
        predicate: str,
        asserted_by: str,
        confidence: float,
        valid_from: datetime | None,
        valid_to: datetime | None,
        status: str,
        extra_locator: dict[str, Any],
        quote: str | None = None,
        value: Any = None,
        subject_id: str | None = None,
    ) -> None:
        text_key = "text:" + text_sha(text)
        canon = self.canonical.get(text_key)
        if canon:
            mem_id = extra_locator.pop("_memory_row_id", None)
            extra_locator.pop("_memory_entity_id", None)
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_text_sha256",
                memory_row_id=mem_id,
                extra_locator={"text_key": text_key, **extra_locator},
            )
            return
        cleaned, info = assess_text(text)
        sensitive = info["sensitive"]
        if sensitive:
            status = "candidate"
        if subject_id is None:
            subject_id = self._bank_anchor(rec["db"])
        if quote is None:
            quote = cleaned
        if value is not None:
            value, value_kinds = redact_obj(value)
            if value_kinds and not sensitive:
                sensitive = True
                info["secret_kinds"] = sorted(set(info["secret_kinds"]) | set(value_kinds))
                status = "candidate"
        statement = extra_locator.get("_statement")
        if not statement:
            if predicate == "learned":
                statement = cleaned
            else:
                anchor_name = self._entity_name(subject_id)
                statement = f"{anchor_name} {predicate} {cleaned}".strip()
        else:
            statement = redact_secrets(statement)[0]
        locator = {
            **self._base_locator(rec),
            "text_key": text_key,
            "text_sha": text_key.split(":", 1)[-1],
            "sensitive": sensitive,
            "sensitivity_keywords": info["keywords"],
            "redaction_kinds": info["secret_kinds"],
        }
        if sensitive:
            locator["review_reason"] = "sensitivity"
            locator["proposed_access"] = "restricted"
        locator.update({k: v for k, v in extra_locator.items() if not k.startswith("_")})
        source_id = self._source_for(rec, locator)
        cid, final_status = self._add_claim(
            rec,
            subject_id=subject_id,
            predicate=predicate,
            statement=statement,
            source_id=source_id,
            locator=locator,
            quote=quote,
            value=value,
            valid_from=valid_from,
            valid_to=valid_to,
            confidence=confidence,
            asserted_by=asserted_by,
            status=status,
            check_near_dupe=predicate in ("learned",),
        )
        locator["memory_entity_id"] = extra_locator.get("_memory_entity_id")
        if extra_locator.get("_memory_row_id"):
            mem_id = extra_locator["_memory_row_id"]
            self.memory_entities[rec["db"]][mem_id] = str(locator["memory_entity_id"])
            self.memory_targets[rec["db"]][mem_id] = {
                "target_kind": "claim",
                "target_id": cid,
                "entity_id": str(locator["memory_entity_id"]),
                "uri": rec["uri"],
                "text": cleaned,
            }
            locator["memory_row_id"] = mem_id
        if sensitive:
            self.sensitive_log.append(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "uri": rec["uri"],
                    "target_kind": "claim",
                    "target_id": cid,
                    "keywords": info["keywords"],
                    "secret_kinds": info["secret_kinds"],
                    "proposed_access": "restricted",
                }
            )
        self._update_source_locator(source_id, locator)
        self.canonical[text_key] = {
            "target_kind": "claim",
            "target_id": cid,
            "entity_id": locator.get("memory_entity_id"),
            "uri": rec["uri"],
            "text": cleaned,
        }
        outcome = "candidate" if final_status == "candidate" else "imported"
        self._count(rec["table"], outcome)

    def _handle_facts(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        predicate = str(row.get("predicate") or "").strip()
        obj = str(row.get("object") or "").strip()
        text = obj
        if predicate == "entity":
            claim_predicate = "learned"
            value = None
            quote = None
            extra_statement = None
        else:
            claim_predicate = predicate or "related_to"
            value = obj
            quote = None
            extra_statement = None
        locator_extra = {
            "fact_id": row.get("fact_id"),
            "session_id": row.get("session_id"),
            "fact_predicate": predicate,
            "fact_subject": row.get("subject"),
            "source_msg_id": row.get("source_msg_id"),
            "timestamp": row.get("timestamp"),
            "confidence": row.get("confidence"),
        }
        if extra_statement:
            locator_extra["_statement"] = extra_statement
        self._handle_fact_like(
            rec,
            text=text,
            predicate=claim_predicate,
            asserted_by="mnemopi:fact",
            confidence=_clamp_confidence(row.get("confidence"), 0.7),
            valid_from=parse_dt(row.get("timestamp")),
            valid_to=None,
            status="active",
            extra_locator=locator_extra,
            quote=quote,
            value=value,
        )

    def _handle_memoria_facts(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        text = str(row.get("value") or "").strip()
        fact_type = str(row.get("fact_type") or "").strip()
        key = str(row.get("key") or "").strip()
        predicate = (
            "learned"
            if fact_type == "entity" or key == "fact"
            else (key or fact_type or "fact")
        )
        value = None if predicate == "learned" else text
        locator_extra = {
            "memoria_fact_id": row.get("id"),
            "session_id": row.get("session_id"),
            "fact_type": fact_type,
            "fact_key": key,
            "source_memory_id": row.get("source_memory_id"),
            "timestamp": row.get("timestamp"),
            "importance": row.get("importance"),
            "version_id": row.get("version_id"),
            "previous_value": row.get("previous_value"),
        }
        self._handle_fact_like(
            rec,
            text=text,
            predicate=predicate,
            asserted_by="mnemopi:memoria_fact",
            confidence=_clamp_confidence(row.get("importance"), 0.7),
            valid_from=parse_dt(row.get("timestamp")),
            valid_to=None,
            status="active",
            extra_locator=locator_extra,
            value=value,
        )

    def _handle_working(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        row_id = str(row.get("id") or rec["pk"])
        content = str(row.get("content") or "").strip()
        memory_type = str(row.get("memory_type") or "unknown").strip().lower()
        if memory_type == "fact":
            text_key = "text:" + text_sha(content)
            canon = self.canonical.get(text_key)
            if canon:
                self._finish_dedupe(
                    rec,
                    canon,
                    reason="exact_text_sha256",
                    memory_row_id=row_id,
                    extra_locator={
                        "text_key": text_key,
                        "memory_type": memory_type,
                    },
                )
                return
            mem_entity = self._memory_entity(
                rec, row_id, table="working_memory", extra_props={"memory_type": memory_type}
            )
            veracity = str(row.get("veracity") or "unknown").strip().lower()
            status = "active"
            if veracity in ("unknown", "conflicting"):
                status = "candidate"
            if row.get("superseded_by"):
                status = "superseded"
            tenant_meta = {
                "importance": row.get("importance"),
                "recall_count": row.get("recall_count"),
                "veracity": row.get("veracity"),
                "source": row.get("source"),
                "scope": row.get("scope"),
                "trust_tier": row.get("trust_tier"),
                "superseded_by": row.get("superseded_by"),
                "memory_type": memory_type,
            }
            self._handle_fact_like(
                rec,
                text=content,
                predicate="learned",
                asserted_by="mnemopi:working",
                confidence=_clamp_confidence(row.get("importance"), 0.7),
                valid_from=parse_dt(row.get("timestamp")),
                valid_to=parse_dt(row.get("valid_until")),
                status=status,
                extra_locator={
                    **tenant_meta,
                    "_memory_row_id": row_id,
                    "_memory_entity_id": mem_entity,
                    "working_id": row_id,
                },
            )
            return
        text_key = "text:" + text_sha(content)
        canon = self.canonical.get(text_key)
        if canon:
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_text_sha256",
                memory_row_id=row_id,
                extra_locator={"text_key": text_key},
            )
            return
        if row.get("superseded_by"):
            status_note = "superseded"
        else:
            status_note = None
        self._insert_document(
            rec,
            body=content,
            doc_type="insight",
            title=_title_for(content, row_id),
            memory_row_id=row_id,
            text_key=text_key,
            create_episode=True,
            episode_session_key=row.get("session_id"),
            episode_desk=rec["db"] if rec["db"] != "root" else "global",
            episode_scope="global" if rec["db"] == "root" else rec["db"],
            episode_at=parse_dt(row.get("timestamp")),
            extra_locator={
                "importance": row.get("importance"),
                "veracity": row.get("veracity"),
                "recall_count": row.get("recall_count"),
                "source": row.get("source"),
                "memory_type": memory_type,
                "superseded_by": row.get("superseded_by"),
                "status_note": status_note,
            },
        )

    def _handle_episodic(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        row_id = str(row.get("id") or rec["pk"])
        content = str(row.get("content") or "").strip()
        text_key = "text:" + text_sha(content)
        canon = self.canonical.get(text_key)
        if canon:
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_text_sha256",
                memory_row_id=row_id,
                extra_locator={"text_key": text_key},
            )
            return
        self._insert_document(
            rec,
            body=content,
            doc_type="insight",
            title=_title_for(content, row_id),
            memory_row_id=row_id,
            text_key=text_key,
            create_episode=True,
            episode_session_key=row.get("session_id"),
            episode_desk=rec["db"] if rec["db"] != "root" else "global",
            episode_scope="global" if rec["db"] == "root" else rec["db"],
            episode_at=parse_dt(row.get("timestamp")),
            extra_locator={
                "importance": row.get("importance"),
                "veracity": row.get("veracity"),
                "tier": row.get("tier"),
                "trust_tier": row.get("trust_tier"),
                "memory_type": row.get("memory_type"),
                "source": row.get("source"),
                "recall_count": row.get("recall_count"),
                "summary_of": row.get("summary_of"),
                "superseded_by": row.get("superseded_by"),
            },
        )

    def _parent_text(self, db: str, parent_memory_id: str) -> str | None:
        target = self.memory_targets.get(db, {}).get(parent_memory_id)
        if not target:
            return None
        if target.get("text"):
            return str(target["text"])
        kind = target.get("target_kind")
        tid = target.get("target_id")
        if not tid:
            return None
        if kind == "document":
            row = self.conn.execute(
                "select body from document where id = %s", (tid,)
            ).fetchone()
            if row:
                target["text"] = row["body"]
                return str(row["body"])
        elif kind == "claim":
            row = self.conn.execute(
                "select statement from claim where id = %s", (tid,)
            ).fetchone()
            if row:
                target["text"] = row["statement"]
                return str(row["statement"])
        return None

    def _handle_gist(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        row_id = str(row.get("id") or rec["pk"])
        text = str(row.get("text") or "").strip()
        memory_id = str(row.get("memory_id") or "").strip()
        if not memory_id and row_id.startswith("gist_"):
            memory_id = row_id[5:]
        text_key = "text:" + text_sha(text)
        canon = self.canonical.get(text_key)
        if canon:
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_text_sha256",
                memory_row_id=row_id,
                extra_locator={"text_key": text_key, "parent_memory_id": memory_id or None},
            )
            return
        parent_target = self.memory_targets.get(rec["db"], {}).get(memory_id) if memory_id else None
        parent_text = self._parent_text(rec["db"], memory_id) if memory_id else None
        if parent_target and parent_text and is_prefix_duplicate(text, parent_text):
            self.memory_entities[rec["db"]][row_id] = str(parent_target["entity_id"])
            self.memory_targets[rec["db"]][row_id] = dict(parent_target)
            locator = {
                **self._base_locator(rec),
                "outcome": "deduped",
                "dedupe_reason": "prefix_of_parent",
                "canonical_uri": parent_target.get("uri"),
                "target_kind": parent_target.get("target_kind"),
                "target_id": parent_target.get("target_id"),
                "text_key": text_key,
                "memory_row_id": row_id,
                "memory_entity_id": str(parent_target["entity_id"]),
                "parent_memory_id": memory_id,
            }
            self._write_source_only(
                rec,
                locator,
                table="gists",
                outcome="deduped",
                log=self.dedupe_log,
                log_extra={
                    "canonical_uri": parent_target.get("uri"),
                    "target_kind": parent_target.get("target_kind"),
                    "target_id": parent_target.get("target_id"),
                    "reason": "prefix_of_parent",
                },
            )
            return
        result = self._insert_document(
            rec,
            body=text,
            doc_type="gist",
            title=_title_for(text, row_id),
            memory_row_id=row_id,
            text_key=text_key,
            create_episode=False,
            episode_session_key=None,
            episode_desk=None,
            episode_scope=None,
            episode_at=parse_dt(row.get("timestamp")),
            extra_locator={
                "parent_memory_id": memory_id or None,
                "location": row.get("location"),
                "emotion": row.get("emotion"),
                "time_scope": row.get("time_scope"),
                "participants_json": row.get("participants_json"),
            },
        )
        if parent_target and parent_target.get("entity_id"):
            parent_entity = str(parent_target["entity_id"])
            gist_entity = str(result["entity_id"])
            if parent_entity != gist_entity:
                gist_pred = "gist_of"
                statement = (
                    f"{self._entity_name(gist_entity)} gist_of "
                    f"{self._entity_name(parent_entity)}"
                )
                gid = self.importer.add_claim(
                    subject_id=gist_entity,
                    predicate=gist_pred,
                    statement=statement,
                    access="private",
                    source_id=result["source_id"],
                    object_id=parent_entity,
                    valid_from=parse_dt(row.get("timestamp")),
                    confidence=0.8,
                    asserted_by="mnemopi:gist",
                    status="active",
                    superseded_by=None,
                )
                locator = result["locator"]
                locator["gist_of_claim_id"] = gid
                self._update_source_locator(result["source_id"], locator)

    def _handle_timeline(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        row_id = f"timeline:{row.get('event_id', rec['pk'])}"
        description = str(row.get("description") or "").strip()
        text_key = "text:" + text_sha(description)
        canon = self.canonical.get(text_key)
        if canon:
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_text_sha256",
                memory_row_id=None,
                extra_locator={"text_key": text_key},
                map_memory=False,
            )
            return
        self._insert_document(
            rec,
            body=description,
            doc_type="timeline",
            title=_title_for(description, str(row.get("date") or row_id)),
            memory_row_id=row_id,
            text_key=text_key,
            create_episode=False,
            episode_session_key=row.get("session_id"),
            episode_desk=None,
            episode_scope=None,
            episode_at=parse_dt(row.get("date")),
            extra_locator={
                "timeline_date": row.get("date"),
                "timeline_source": row.get("source"),
                "source_memory_id": row.get("source_memory_id"),
                "plan_omission": (
                    "memoria_timelines not in plan table; preserved as timeline document"
                ),
            },
        )

    def _handle_instruction_pref(self, rec: dict[str, Any], *, kind: str) -> None:
        row = rec["row"]
        field = "instruction" if kind == "instruction" else "preference"
        text = str(row.get(field) or "").strip()
        text_key = "text:" + text_sha(text)
        canon = self.canonical.get(text_key)
        if canon:
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_text_sha256",
                memory_row_id=None,
                extra_locator={"text_key": text_key},
                map_memory=False,
            )
            return
        active = row.get("active")
        status = "candidate" if kind == "instruction" and active in (0, "0", False) else "active"
        locator_extra = {
            "record_kind": kind,
            "row_id": row.get("id"),
            "session_id": row.get("session_id"),
            "message_idx": row.get("message_idx"),
            "topic": row.get("topic"),
            "active": active,
            "evolution": row.get("evolution"),
            "source_memory_id": row.get("source_memory_id"),
        }
        self._handle_fact_like(
            rec,
            text=text,
            predicate=kind,
            asserted_by=f"mnemopi:{kind}",
            confidence=0.8,
            valid_from=None,
            valid_to=None,
            status=status,
            extra_locator=locator_extra,
        )

    def _handle_triple(self, rec: dict[str, Any], *, asserted_by: str) -> None:
        row = rec["row"]
        subject = str(row.get("subject") or "").strip()
        predicate = str(row.get("predicate") or "related_to").strip()
        obj = str(row.get("object") or "").strip()
        triple_text = f"{subject}|{predicate}|{obj}"
        text_key = "triple:" + text_sha(triple_text)
        canon = self.canonical.get(text_key)
        if canon:
            self._finish_dedupe(
                rec,
                canon,
                reason="exact_triple_sha256",
                memory_row_id=None,
                extra_locator={"text_key": text_key},
                map_memory=False,
            )
            return
        cleaned_obj, obj_info = assess_text(obj)
        cleaned_subj, subj_info = assess_text(subject)
        sensitive = bool(obj_info["sensitive"] or subj_info["sensitive"])
        subject_entity = self._ensure_ref_entity(cleaned_subj, default_kind="Topic")
        object_entity = self._ensure_ref_entity(cleaned_obj, default_kind="Topic")
        statement = f"{cleaned_subj} {predicate} {cleaned_obj}".strip()
        locator = {
            **self._base_locator(rec),
            "text_key": text_key,
            "text_sha": text_key.split(":", 1)[-1],
            "triple_id": row.get("id"),
            "source_memory_id": row.get("source_memory_id") or row.get("source"),
            "sensitive": sensitive,
            "sensitivity_keywords": sorted(
                set(obj_info["keywords"]) | set(subj_info["keywords"])
            ),
            "redaction_kinds": sorted(
                set(obj_info["secret_kinds"]) | set(subj_info["secret_kinds"])
            ),
        }
        if sensitive:
            locator["review_reason"] = "sensitivity"
            locator["proposed_access"] = "restricted"
        source_id = self._source_for(rec, locator)
        cid, _status = self._add_claim(
            rec,
            subject_id=subject_entity,
            predicate=predicate,
            statement=statement,
            source_id=source_id,
            locator=locator,
            value=cleaned_obj,
            object_id=object_entity,
            valid_from=parse_dt(row.get("valid_from")),
            valid_to=parse_dt(row.get("valid_until")),
            confidence=_clamp_confidence(row.get("confidence"), 0.65),
            asserted_by=asserted_by,
            status="candidate",
            check_near_dupe=False,
        )
        self._update_source_locator(source_id, locator)
        self.canonical[text_key] = {
            "target_kind": "claim",
            "target_id": cid,
            "entity_id": None,
            "uri": rec["uri"],
            "text": statement,
        }
        if sensitive:
            self.sensitive_log.append(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "uri": rec["uri"],
                    "target_kind": "claim",
                    "target_id": cid,
                    "keywords": locator["sensitivity_keywords"],
                    "secret_kinds": locator["redaction_kinds"],
                    "proposed_access": "restricted",
                }
            )
        self._count(rec["table"], "candidate")

    def _handle_annotation(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        memory_id = str(row.get("memory_id") or "")
        entity_id = self.memory_entities.get(rec["db"], {}).get(memory_id)
        if not entity_id and memory_id.startswith("gist_"):
            entity_id = self.memory_entities.get(rec["db"], {}).get(memory_id[5:])
        if not entity_id:
            locator = {
                **self._base_locator(rec),
                "outcome": "quarantined",
                "quarantine_reason": "unresolved_memory_id",
                "memory_id": memory_id,
                "annotation_kind": row.get("kind"),
            }
            self._write_source_only(
                rec,
                locator,
                table="annotations",
                outcome="quarantined",
                log=self.quarantine_log,
                log_extra={"reason": "unresolved_memory_id", "memory_id": memory_id},
            )
            return
        kind = str(row.get("kind") or "annotation").strip()
        raw_value = str(row.get("value") or "").strip()
        cleaned_value, info = assess_text(raw_value)
        sensitive = info["sensitive"]
        predicate = kind
        statement = f"{memory_id} {kind} {cleaned_value}".strip()
        valid_from = parse_dt(cleaned_value) if kind == "occurred_on" else None
        locator = {
            **self._base_locator(rec),
            "annotation_id": row.get("id"),
            "annotation_kind": kind,
            "memory_id": memory_id,
            "annotation_value": cleaned_value,
            "annotation_source": row.get("source"),
            "confidence": row.get("confidence"),
            "sensitive": sensitive,
            "sensitivity_keywords": info["keywords"],
            "redaction_kinds": info["secret_kinds"],
        }
        if sensitive:
            locator["review_reason"] = "sensitivity"
            locator["proposed_access"] = "restricted"
        source_id = self._source_for(rec, locator)
        cid, final_status = self._add_claim(
            rec,
            subject_id=entity_id,
            predicate=predicate,
            statement=statement,
            source_id=source_id,
            locator=locator,
            value=cleaned_value,
            valid_from=valid_from,
            confidence=_clamp_confidence(row.get("confidence"), 1.0),
            asserted_by="mnemopi:annotation",
            status="candidate" if sensitive else "active",
            check_near_dupe=False,
        )
        self._update_source_locator(source_id, locator)
        if sensitive:
            self.sensitive_log.append(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "uri": rec["uri"],
                    "target_kind": "claim",
                    "target_id": cid,
                    "keywords": info["keywords"],
                    "secret_kinds": info["secret_kinds"],
                    "proposed_access": "restricted",
                }
            )
        self._count(rec["table"], "candidate" if final_status == "candidate" else "imported")

    def _handle_edge(self, rec: dict[str, Any]) -> None:
        row = rec["row"]
        source_ref = str(row.get("source") or "")
        target_ref = str(row.get("target") or "")
        db_map = self.memory_entities.get(rec["db"], {})
        source_entity = db_map.get(source_ref)
        target_entity = db_map.get(target_ref)
        if not source_entity and source_ref.startswith("gist_"):
            source_entity = db_map.get(source_ref[5:])
        if not target_entity and target_ref.startswith("gist_"):
            target_entity = db_map.get(target_ref[5:])
        reason = None
        if not source_entity:
            reason = "unresolved_source"
        elif not target_entity:
            reason = "unresolved_target"
        elif source_entity == target_entity:
            reason = "self_edge"
        if reason:
            locator = {
                **self._base_locator(rec),
                "outcome": "quarantined",
                "quarantine_reason": reason,
                "edge_id": row.get("id"),
                "edge_type": row.get("edge_type"),
                "edge_source": source_ref,
                "edge_target": target_ref,
                "weight": row.get("weight"),
            }
            self._write_source_only(
                rec,
                locator,
                table="graph_edges",
                outcome="quarantined",
                log=self.quarantine_log,
                log_extra={
                    "reason": reason,
                    "edge_source": source_ref,
                    "edge_target": target_ref,
                    "edge_type": row.get("edge_type"),
                },
            )
            return
        edge_type = str(row.get("edge_type") or "related_to")
        predicate = map_edge_type(edge_type)
        statement = (
            f"{self._entity_name(source_entity)} {predicate} "
            f"{self._entity_name(target_entity)}"
        )
        cleaned_statement, info = assess_text(statement)
        sensitive = info["sensitive"]
        confidence = _clamp_confidence(row.get("weight"), 0.7)
        locator = {
            **self._base_locator(rec),
            "edge_id": row.get("id"),
            "edge_type": edge_type,
            "predicate": predicate,
            "edge_source": source_ref,
            "edge_target": target_ref,
            "weight": row.get("weight"),
            "sensitive": sensitive,
            "sensitivity_keywords": info["keywords"],
            "redaction_kinds": info["secret_kinds"],
        }
        if sensitive:
            locator["review_reason"] = "sensitivity"
            locator["proposed_access"] = "restricted"
        source_id = self._source_for(rec, locator)
        cid, final_status = self._add_claim(
            rec,
            subject_id=str(source_entity),
            predicate=predicate,
            statement=cleaned_statement,
            source_id=source_id,
            locator=locator,
            object_id=str(target_entity),
            valid_from=parse_dt(row.get("timestamp")),
            confidence=confidence,
            asserted_by="mnemopi:edge",
            status="candidate" if sensitive else "active",
            check_near_dupe=False,
        )
        self._update_source_locator(source_id, locator)
        if sensitive:
            self.sensitive_log.append(
                {
                    "db": rec["db"],
                    "table": rec["table"],
                    "pk": rec["pk"],
                    "uri": rec["uri"],
                    "target_kind": "claim",
                    "target_id": cid,
                    "keywords": info["keywords"],
                    "secret_kinds": info["secret_kinds"],
                    "proposed_access": "restricted",
                }
            )
        self._count(rec["table"], "candidate" if final_status == "candidate" else "imported")

    def _handle_record(self, rec: dict[str, Any]) -> None:
        table = rec["table"]
        key = (rec["uri"], rec["row_sha"])
        if key in self.existing_pairs:
            loc = self.existing_locators.get(key, {})
            self._count(table, "unchanged")
            self.unchanged_by_outcome[str(loc.get("outcome", "unknown"))] += 1
            return
        if table == "facts":
            self._handle_facts(rec)
        elif table == "memoria_facts":
            self._handle_memoria_facts(rec)
        elif table == "working_memory":
            self._handle_working(rec)
        elif table == "episodic_memory":
            self._handle_episodic(rec)
        elif table == "gists":
            self._handle_gist(rec)
        elif table == "memoria_timelines":
            self._handle_timeline(rec)
        elif table == "memoria_instructions":
            self._handle_instruction_pref(rec, kind="instruction")
        elif table == "memoria_preferences":
            self._handle_instruction_pref(rec, kind="preference")
        elif table == "triples":
            self._handle_triple(rec, asserted_by="mnemopi:triple")
        elif table == "memoria_kg":
            self._handle_triple(rec, asserted_by="mnemopi:memoria_kg")
        elif table == "annotations":
            self._handle_annotation(rec)
        elif table == "graph_edges":
            self._handle_edge(rec)
        elif table == "memory_embeddings":
            self._count(table, "embedding_dropped")
        else:
            self._count(table, "export_only")

    def _spot_checks(self) -> dict[str, Any]:
        conn = self.conn
        single = {
            "sources_mnemopi": "select count(*) as n from source where kind = 'mnemopi'",
            "claims_mnemopi": (
                "select count(*) as n from claim where asserted_by like 'mnemopi:%'"
            ),
            "documents_mnemopi": (
                "select count(*) as n from document where path like 'mnemopi/%'"
            ),
            "episodes_mnemopi": (
                "select count(*) as n from episode where file_uri like 'mnemopi://%'"
            ),
            "public_rows_mnemopi_source": (
                "select count(*) as n from source where kind = 'mnemopi' and access = 'public'"
            ),
            "public_rows_mnemopi_claim": (
                "select count(*) as n from claim where asserted_by like 'mnemopi:%' "
                "and access = 'public'"
            ),
            "public_rows_mnemopi_document": (
                "select count(*) as n from document where path like 'mnemopi/%' "
                "and access = 'public'"
            ),
            "public_rows_mnemopi_episode": (
                "select count(*) as n from episode where file_uri like 'mnemopi://%' "
                "and access = 'public'"
            ),
            "review_queue_mnemopi_public_private": (
                "select count(*) as n from claim where access in ('public','private') "
                "and invalidated_at is null and status = 'candidate' and "
                "(asserted_by like 'mnemopi:%' or source_id in "
                "(select id from source where kind = 'mnemopi'))"
            ),
        }
        checks: dict[str, Any] = {}
        for name, sql in single.items():
            checks[name] = int(conn.execute(sql).fetchone()["n"])
        grouped = {
            "claims_mnemopi_by_asserted_by": (
                "select asserted_by, count(*) as n from claim "
                "where asserted_by like 'mnemopi:%' group by 1 order by 1"
            ),
            "claims_mnemopi_by_status": (
                "select status, count(*) as n from claim "
                "where asserted_by like 'mnemopi:%' group by 1 order by 1"
            ),
            "claims_mnemopi_by_access": (
                "select access, count(*) as n from claim "
                "where asserted_by like 'mnemopi:%' group by 1 order by 1"
            ),
            "documents_mnemopi_by_type": (
                "select type, count(*) as n from document where path like 'mnemopi/%' "
                "group by 1 order by 1"
            ),
            "documents_mnemopi_by_access": (
                "select access, count(*) as n from document where path like 'mnemopi/%' "
                "group by 1 order by 1"
            ),
            "episodes_mnemopi_by_access": (
                "select access, count(*) as n from episode where file_uri like 'mnemopi://%' "
                "group by 1 order by 1"
            ),
        }
        for name, sql in grouped.items():
            checks[name] = [
                {"key": values[0], "n": int(values[1])}
                for row in conn.execute(sql).fetchall()
                for values in [list(row.values())]
            ]
        return checks

    def run(self, *, export_path: str | Path | None = None) -> dict[str, Any]:
        records, meta = _scan_source(self.source_root)
        self.source_meta = meta
        if export_path is not None:
            self.export_info = export_jsonl(records, Path(export_path).expanduser())
        by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for rec in records:
            by_table[rec["table"]].append(rec)
        extra_tables = sorted(set(by_table) - set(PROCESS_TABLES))
        ordered_tables = [t for t in PROCESS_TABLES if t in by_table]
        ordered_tables.extend(
            [t for t in EXTRA_TABLES if t in extra_tables]
            + [t for t in extra_tables if t not in EXTRA_TABLES]
        )
        for table in ordered_tables:
            for rec in by_table[table]:
                self._handle_record(rec)
        if self.dry_run:
            self.conn.rollback()
        else:
            self.conn.commit()
        report: dict[str, Any] = {
            "source_root": str(self.source_root),
            "dry_run": self.dry_run,
            "db_counts": {
                "total": meta["dbs_total"],
                "content_dbs": meta["content_dbs"],
                "graph_meta_only_dbs": meta["graph_meta_only_dbs"],
                "empty_dbs": meta["empty_dbs"],
            },
            "source_row_counts": meta["source_row_counts"],
            "rows_total": meta["rows_total"],
            "outcomes": dict(sorted(self.outcomes.items())),
            "unchanged_by_outcome": dict(sorted(self.unchanged_by_outcome.items())),
            "by_table": {
                table: dict(sorted(counter.items()))
                for table, counter in sorted(self.table_stats.items())
            },
            "deduped": self.dedupe_log,
            "quarantined": self.quarantine_log,
            "sensitive_candidates": self.sensitive_log,
            "near_duplicates": self.near_dupe_log,
            "review_candidate_claim_ids": self.review_claim_ids,
            "embed_backend": active_backend(),
            "export": self.export_info,
        }
        if not self.dry_run:
            report["spot_checks"] = self._spot_checks()
            self.conn.rollback()
        return report


def run_mnemopi_import(
    conn: psycopg.Connection,
    *,
    source_root: str | Path | None = None,
    dry_run: bool = False,
    export_path: str | Path | None = None,
) -> dict[str, Any]:
    importer = MnemopiImporter(conn, source_root=source_root, dry_run=dry_run)
    return importer.run(export_path=export_path)
