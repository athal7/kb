"""Phase-3 tests: Mnemopi -> kg mapping, dedupe, access, review and idempotency."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg.rows import dict_row  # noqa: E402

from kb.kg import writes  # noqa: E402
from kb.kg.mnemopi_import import (  # noqa: E402
    MnemopiImporter,
    assess_text,
    bank_prefix,
    is_prefix_duplicate,
    map_edge_type,
    normalize_text,
    redact_secrets,
)
from kb.kg.schema import apply_schema  # noqa: E402

PRIVATE = {"public", "private"}


@pytest.fixture(autouse=True)
def _hash_embeddings(monkeypatch):
    monkeypatch.setenv("KG_EMBED_BACKEND", "hash")


@pytest.fixture
def scratch_db():
    """A fresh scratch database with the kg schema; dropped after the test."""
    name = f"kg_mn_test_{uuid.uuid4().hex[:10]}"
    try:
        with psycopg.connect("dbname=postgres", autocommit=True) as admin:
            admin.execute(f'create database "{name}"')
    except Exception as exc:  # pragma: no cover - depends on local Postgres
        pytest.skip(f"local Postgres not available: {exc}")
    conn = psycopg.connect(f"dbname={name}", row_factory=dict_row, autocommit=False)
    try:
        apply_schema(conn)
        yield conn, f"dbname={name}"
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            with psycopg.connect("dbname=postgres", autocommit=True) as admin:
                admin.execute(f'drop database if exists "{name}" with (force)')
        except Exception:
            pass


SCHEMA_SQL = """
create table facts (
  fact_id text primary key, session_id text, subject text, predicate text,
  object text, timestamp text, source_msg_id text, confidence real, created_at text
);
create table memoria_facts (
  id integer primary key, session_id text, message_idx integer, fact_type text,
  key text, value text, context_snippet text, importance real, timestamp text,
  version_id integer, previous_value text, updated_msg_idx integer,
  valid_from_msg_idx integer, valid_to_msg_idx integer, source_memory_id text
);
create table working_memory (
  id text primary key, content text, embed_text text, source text, timestamp text,
  session_id text, importance real, metadata_json text, veracity text,
  memory_type text, consolidated_at text, recall_count integer,
  last_recalled text, valid_until text, superseded_by text, scope text,
  author_id text, author_type text, channel_id text, trust_tier text,
  validator text, validated_at text, validation_count integer, event_date text,
  event_date_precision text, temporal_tags text, corrected_by integer,
  created_at text
);
create table episodic_memory (
  rowid integer primary key autoincrement, id text unique, content text,
  source text, timestamp text, session_id text, importance real,
  metadata_json text, summary_of text, veracity text, tier integer,
  degraded_at text, memory_type text, binary_vector blob, recall_count integer,
  last_recalled text, valid_until text, superseded_by text, scope text,
  author_id text, author_type text, channel_id text, trust_tier text,
  validator text, validated_at text, validation_count integer, event_date text,
  event_date_precision text, temporal_tags text, corrected_by integer,
  created_at text
);
create table gists (
  id text primary key, text text, timestamp text, participants_json text,
  location text, emotion text, time_scope text, memory_id text, created_at text
);
create table graph_edges (
  id integer primary key autoincrement, source text, target text,
  edge_type text, weight real, timestamp text, created_at text
);
create table annotations (
  id integer primary key autoincrement, memory_id text, kind text,
  value text, source text, confidence real, created_at text
);
create table triples (
  id integer primary key autoincrement, subject text, predicate text,
  object text, valid_from text, valid_until text, source text,
  confidence real, created_at text
);
create table memoria_kg (
  id integer primary key autoincrement, session_id text, subject text,
  predicate text, object text, message_idx integer, confidence real,
  source_memory_id text
);
create table memoria_timelines (
  event_id integer primary key autoincrement, session_id text, date text,
  message_idx integer, description text, source text, source_memory_id text
);
create table memoria_instructions (
  id integer primary key autoincrement, session_id text, message_idx integer,
  instruction text, active integer, topic text, context_snippet text,
  source_memory_id text
);
create table memoria_preferences (
  id integer primary key autoincrement, session_id text, message_idx integer,
  preference text, topic text, evolution text, context_snippet text,
  source_memory_id text
);
create table memory_embeddings (
  memory_id text primary key, embedding_json text, model text, created_at text
);
create table consolidation_log (
  id integer primary key autoincrement, session_id text,
  items_consolidated integer, summary_preview text, created_at text
);
create table graph_meta (key text primary key, value text);
create table scratchpad (
  id text primary key, content text, session_id text,
  created_at text, updated_at text
);
create table memory_validations (id integer primary key);
create table embedding_refusals (id integer primary key);
"""


def _build_source(root: Path) -> Path:
    source = root / "mnemopi"
    now = "2027-01-01T00:00:00Z"
    facts = [
        (
            "fact",
            "f1",
            "default",
            "fact",
            "entity",
            "Use deterministic cache keys",
            now,
            "w1",
            0.7,
            "2027-01-01 00:00:00",
        ),
        (
            "fact",
            "f2",
            "default",
            "iso_date",
            "date",
            "2026-08-21",
            now,
            "w1",
            0.5,
            "2027-01-01 00:00:00",
        ),
        (
            "fact",
            "f3",
            "default",
            "fact",
            "entity",
            "Token rotation uses " + "ghp_" + "A" * 24,
            now,
            "w1",
            0.7,
            "2027-01-01 00:00:00",
        ),
        (
            "fact",
            "f4",
            "other",
            "fact",
            "entity",
            "Use deterministic cache keys",
            now,
            "w1",
            0.7,
            "2027-01-01 00:00:00",
        ),
        (
            "fact",
            "f_near",
            "default",
            "fact",
            "entity",
            "Prefer deterministic cache keys in tests",
            now,
            "w1",
            0.7,
            "2027-01-01 00:00:00",
        ),
    ]
    root_db = source / "mnemopi.db"
    root_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root_db)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executemany(
            "insert into facts (fact_id, session_id, subject, predicate, object, timestamp, "
            "source_msg_id, confidence, created_at) values (?,?,?,?,?,?,?,?,?)",
            [f[1:] for f in facts],
        )
        conn.execute(
            "insert into memoria_facts (id, session_id, message_idx, fact_type, key, value, "
            "context_snippet, importance, timestamp, version_id, previous_value, updated_msg_idx, "
            "valid_from_msg_idx, valid_to_msg_idx, source_memory_id) "
            "values (1,'default',0,'entity','fact','Use deterministic cache keys',"
            "'Use deterministic cache keys',0.7,?,0,null,null,null,null,'w1')",
            (now,),
        )
        conn.execute(
            "insert into memoria_facts (id, session_id, message_idx, fact_type, key, value, "
            "context_snippet, importance, timestamp, version_id, previous_value, updated_msg_idx, "
            "valid_from_msg_idx, valid_to_msg_idx, source_memory_id) "
            "values (2,'default',0,'entity','fact','Unique memoria fact',"
            "'Unique memoria fact',0.7,?,0,null,null,null,null,'w1')",
            (now,),
        )
        conn.execute(
            "insert into working_memory (id, content, source, timestamp, session_id, importance, "
            "metadata_json, veracity, memory_type, recall_count, scope, trust_tier, created_at) "
            "values ('w1','Working memory fact about caches','coding-agent-retain',?,"
            "'default',0.75,'{}','tool','fact',3,'bank','STATED','2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into working_memory (id, content, source, timestamp, session_id, importance, "
            "metadata_json, veracity, memory_type, recall_count, scope, trust_tier, created_at) "
            "values ('w2','Narrative working memory','coding-agent-retain',?,"
            "'default',0.6,'{}','unknown','episode',1,'bank','STATED','2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into episodic_memory (id, content, source, timestamp, session_id, importance, "
            "metadata_json, summary_of, veracity, tier, memory_type, recall_count, scope, "
            "trust_tier, created_at) values ('ep1',"
            "'Episodic insight about queues and retries','sleep_consolidation',?,"
            "'default',0.6,'{}','w1','tool',2,'unknown',5,'session','STATED','2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into episodic_memory (id, content, source, timestamp, session_id, importance, "
            "metadata_json, summary_of, veracity, tier, memory_type, recall_count, scope, "
            "trust_tier, created_at) values ('ep2',"
            "'Security finding: password=supersecretvalue123','sleep_consolidation',?,"
            "'default',0.6,'{}','w1','tool',2,'unknown',1,'session','STATED','2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into gists (id, text, timestamp, memory_id, created_at) "
            "values ('gist_ep1','Episodic insight about queues',?,'ep1','2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into gists (id, text, timestamp, memory_id, created_at) "
            "values ('gist_u1','A uniquely summarized gist about deploys',?,'ep1','2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into graph_edges (source, target, edge_type, weight, timestamp, created_at) "
            "values ('ep1','gist_u1','ctx',0.9,?, '2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into graph_edges (source, target, edge_type, weight, timestamp, created_at) "
            "values ('ep1','missing_target','related_to',0.5,?, '2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into annotations (memory_id, kind, value, source, confidence, created_at) "
            "values ('w1','occurred_on','2027-01-01','',1.0,'2027-01-01')"
        )
        conn.execute(
            "insert into annotations (memory_id, kind, value, source, confidence, created_at) "
            "values ('w1','has_source','coding-agent-retain','',1.0,'2027-01-01')"
        )
        conn.execute(
            "insert into annotations (memory_id, kind, value, source, confidence, created_at) "
            "values ('missing_mem','occurred_on','2027-01-01','',1.0,'2027-01-01')"
        )
        conn.execute(
            "insert into triples (subject, predicate, object, valid_from, source, confidence, "
            "created_at) values ('Thing','related_to','Other',?,'ep1',0.65,'2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into memoria_kg (session_id, subject, predicate, object, message_idx, "
            "confidence, source_memory_id) values ('default','Thing','related_to','Other',0,"
            "0.65,'ep1')"
        )
        conn.execute(
            "insert into memoria_timelines (session_id, date, message_idx, description, source, "
            "source_memory_id) values ('default','2026-09-10',0,'Timeline event about queues',"
            "'extraction','ep1')"
        )
        conn.execute(
            "insert into memoria_instructions (session_id, message_idx, instruction, active, "
            "topic, context_snippet, source_memory_id) values ('default',0,"
            "'Always run the focused tests',1,null,'Always run the focused tests','w1')"
        )
        conn.execute(
            "insert into memoria_preferences (session_id, message_idx, preference, topic, "
            "evolution, context_snippet, source_memory_id) values ('default',0,"
            "'User prefers concise code',null,null,'User prefers concise code','w1')"
        )
        conn.execute(
            "insert into memory_embeddings (memory_id, embedding_json, model, created_at) "
            "values ('w1','[0.1,0.2]','BAAI/bge-base-en-v1.5','2027-01-01')"
        )
        conn.execute(
            "insert into consolidation_log (session_id, items_consolidated, summary_preview, "
            "created_at) values ('default',2,'1 summaries','2027-01-01')"
        )
        conn.execute("insert into graph_meta (key, value) values ('link_compaction_done','1')")
        conn.commit()
    finally:
        conn.close()

    bank = source / "banks" / "dotfiles-abc123def4567" / "mnemopi.db"
    bank.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(bank)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "insert into facts (fact_id, session_id, subject, predicate, object, timestamp, "
            "source_msg_id, confidence, created_at) values "
            "('fb1','default','fact','entity','Bank insight about dotfiles',?,'wb1',0.7,"
            "'2027-01-01')",
            (now,),
        )
        conn.execute(
            "insert into working_memory (id, content, source, timestamp, session_id, importance, "
            "metadata_json, veracity, memory_type, recall_count, scope, trust_tier, created_at) "
            "values ('wb1','Bank working fact','coding-agent-retain',?,'default',0.75,'{}',"
            "'tool','fact',1,'bank','STATED','2027-01-01')",
            (now,),
        )
        conn.commit()
    finally:
        conn.close()
    return source


def _snapshot(conn) -> dict:
    tables = [
        "entity",
        "claim",
        "document",
        "chunk",
        "episode",
        "source",
        "alias",
    ]
    out = {}
    for table in tables:
        out[table] = int(conn.execute(f"select count(*) as n from {table}").fetchone()["n"])
    out["claim_digest"] = conn.execute(
        "select md5(string_agg(id::text || coalesce(statement,''), '|' order by id)) as d "
        "from claim"
    ).fetchone()["d"]
    out["doc_digest"] = conn.execute(
        "select md5(string_agg(id::text || hash, '|' order by id)) as d from document"
    ).fetchone()["d"]
    return out


class DescribeMnemopiHelpers:
    def it_normalizes_and_redacts_secrets(self):
        assert normalize_text("  A\tB\nC ") == "a b c"
        fake_token = "ghp_" + "A" * 24
        cleaned, kinds = redact_secrets(
            f"token {fake_token} and password=hunter2secret"
        )
        assert fake_token not in cleaned
        assert "hunter2secret" not in cleaned
        assert "[REDACTED:github_token]" in cleaned
        assert "[REDACTED:assignment_secret]" in cleaned
        assert set(kinds) == {"github_token", "assignment_secret"}
        fake_bearer = "B" * 20
        cleaned, info = assess_text(f"Use a bearer {fake_bearer} token")
        assert info["sensitive"] and "token" in info["keywords"]
        assert fake_bearer not in cleaned

    def it_maps_edge_types_and_bank_prefixes_and_prefix_gists(self):
        assert map_edge_type("ctx") == "context_of"
        assert map_edge_type("references") == "references"
        assert map_edge_type("rel") == "related_to"
        assert bank_prefix("dotfiles-abc123def4567") == "dotfiles"
        assert is_prefix_duplicate(
            "[coding-agent-retain] Episodic insight about queues",
            "Episodic insight about queues and retries",
        )
        assert not is_prefix_duplicate(
            "A uniquely summarized gist about deploys",
            "Episodic insight about queues and retries",
        )


class DescribeMnemopiImport:
    def it_maps_dedupes_redacts_and_reviews(self, scratch_db, tmp_path):
        conn, _dsn = scratch_db
        source = _build_source(tmp_path)
        project_id = writes.resolve_or_create_entity(
            conn, "dotfiles", kind="Project", access="private", scopes=None
        )
        writes.assert_claim(
            conn,
            "Mnemopi root",
            "learned",
            statement="Prefer deterministic cache keys in tests",
            access="private",
            source_uri="kg://seed/near",
            status="active",
            asserted_by="seed",
        )
        conn.commit()
        report = MnemopiImporter(conn, source_root=source).run()
        assert report["dry_run"] is False
        assert report["source_row_counts"]["facts"] == 6
        assert report["source_row_counts"]["memory_embeddings"] == 1
        assert report["outcomes"]["embedding_dropped"] == 1
        assert report["outcomes"]["deduped"] >= 3
        assert report["outcomes"]["quarantined"] == 2
        assert report["db_counts"]["content_dbs"] == 2

        # Access rule: everything imported is private, zero public rows.
        for table, where in (
            ("source", "kind = 'mnemopi'"),
            ("claim", "asserted_by like 'mnemopi:%'"),
            ("document", "path like 'mnemopi/%'"),
            ("episode", "file_uri like 'mnemopi://%'"),
        ):
            rows = conn.execute(
                f"select access, count(*) as n from {table} where {where} group by 1"
            ).fetchall()
            assert {r["access"] for r in rows} == {"private"}, (table, rows)

        # Mapping: facts/working -> claims, bank anchors, episodic -> episode+document.
        learned = conn.execute(
            "select c.*, s.name as subject_name from claim c join entity s on s.id=c.subject_id "
            "where c.asserted_by='mnemopi:fact' and c.predicate='learned' "
            "and c.statement='Use deterministic cache keys'"
        ).fetchone()
        assert learned and learned["subject_name"] == "Mnemopi root"
        date_claim = conn.execute(
            "select * from claim where asserted_by='mnemopi:fact' and predicate='date'"
        ).fetchone()
        assert date_claim and date_claim["valid_from"] is not None
        bank_claim = conn.execute(
            "select c.*, s.id as sid from claim c join entity s on s.id=c.subject_id "
            "where c.statement='Bank insight about dotfiles'"
        ).fetchone()
        assert bank_claim and str(bank_claim["sid"]) == project_id
        working_claim = conn.execute(
            "select * from claim where asserted_by='mnemopi:working' "
            "and statement='Working memory fact about caches'"
        ).fetchone()
        assert working_claim and working_claim["predicate"] == "learned"
        insight_doc = conn.execute(
            "select * from document where path='mnemopi/root/episodic_memory/ep1.md'"
        ).fetchone()
        assert insight_doc and insight_doc["type"] == "insight"
        ep = conn.execute(
            "select * from episode where file_uri='mnemopi://root/episodic_memory/ep1'"
        ).fetchone()
        assert ep and "queues and retries" in ep["summary"]

        # Gist prefix dedupe + unique gist document/gist_of claim.
        assert (
            conn.execute(
                "select 1 from document where path like 'mnemopi/root/gists/gist_ep1%'"
            ).fetchone()
            is None
        )
        assert any(d["reason"] == "prefix_of_parent" for d in report["deduped"])
        gist_doc = conn.execute(
            "select * from document where path='mnemopi/root/gists/gist_u1.md'"
        ).fetchone()
        assert gist_doc and gist_doc["type"] == "gist"
        assert conn.execute(
            "select 1 from claim where asserted_by='mnemopi:gist' and predicate='gist_of'"
        ).fetchone()

        # Edges/annotations claims and quarantine.
        edge_claim = conn.execute(
            "select * from claim where asserted_by='mnemopi:edge' and predicate='context_of'"
        ).fetchone()
        assert edge_claim
        assert any(
            q["reason"] == "unresolved_target" for q in report["quarantined"]
        )
        annotation_preds = {
            r["predicate"]
            for r in conn.execute(
                "select predicate from claim where asserted_by='mnemopi:annotation'"
            ).fetchall()
        }
        assert {"occurred_on", "has_source"} <= annotation_preds
        assert any(q["reason"] == "unresolved_memory_id" for q in report["quarantined"])

        # Triples/memoria_kg candidate dedupe + review queue.
        triple_rows = conn.execute(
            "select * from claim where asserted_by like 'mnemopi:%' "
            "and statement='Thing related_to Other'"
        ).fetchall()
        assert len(triple_rows) == 1 and triple_rows[0]["status"] == "candidate"
        assert any(d["reason"] == "exact_triple_sha256" for d in report["deduped"])
        review = writes.review(conn, PRIVATE, limit=100)
        assert review["counts"]["candidates"] >= 1
        assert any(
            c["statement"] == "Thing related_to Other" for c in review["candidates"]
        )

        # Sensitivity: redacted secret, candidate claim, sensitive review document claim.
        sensitive_claim = conn.execute(
            "select * from claim where asserted_by='mnemopi:fact' "
            "and statement like '%REDACTED:github_token%'"
        ).fetchone()
        assert sensitive_claim and sensitive_claim["status"] == "candidate"
        assert "ghp_" not in sensitive_claim["statement"]
        secret_doc = conn.execute(
            "select * from document where path='mnemopi/root/episodic_memory/ep2.md'"
        ).fetchone()
        assert secret_doc and "supersecretvalue123" not in secret_doc["body"]
        assert "[REDACTED:assignment_secret]" in secret_doc["body"]
        assert conn.execute(
            "select 1 from claim where predicate='sensitivity_review' and status='candidate'"
        ).fetchone()
        assert any(
            s["proposed_access"] == "restricted" and s["uri"].endswith("/ep2")
            for s in report["sensitive_candidates"]
        )

        # Near-duplicate against an existing claim goes to review.
        near = conn.execute(
            "select * from claim where statement='Prefer deterministic cache keys in tests' "
            "and asserted_by='mnemopi:fact'"
        ).fetchone()
        assert near and near["status"] == "candidate"
        assert any(n["kind"] == "claim" for n in report["near_duplicates"])

        # Instructions/preferences/timeline preserved; extra tables export-only.
        kinds = {
            r["asserted_by"]
            for r in conn.execute(
                "select distinct asserted_by from claim where asserted_by like 'mnemopi:%'"
            ).fetchall()
        }
        assert {"mnemopi:instruction", "mnemopi:preference"} <= kinds
        assert conn.execute(
            "select 1 from document where path='mnemopi/root/memoria_timelines/1.md'"
        ).fetchone()
        assert report["by_table"]["graph_meta"] == {"export_only": 1}
        assert report["by_table"]["consolidation_log"] == {"export_only": 1}

        # Idempotent second run: no new rows, no digest change.
        before = _snapshot(conn)
        second = MnemopiImporter(conn, source_root=source).run()
        after = _snapshot(conn)
        assert before == after
        assert second["outcomes"].get("imported", 0) == 0
        assert second["outcomes"].get("candidate", 0) == 0
        assert second["outcomes"].get("deduped", 0) == 0
        assert second["outcomes"]["unchanged"] >= 10
        assert second["unchanged_by_outcome"]

    def it_dry_run_rolls_back_and_writes_export(self, scratch_db, tmp_path):
        conn, _dsn = scratch_db
        source = _build_source(tmp_path)
        export_path = tmp_path / "export" / "rows.jsonl"
        report = MnemopiImporter(conn, source_root=source, dry_run=True).run(
            export_path=export_path
        )
        assert report["dry_run"] is True
        assert report["outcomes"]["embedding_dropped"] == 1
        assert export_path.exists()
        assert report["export"]["rows"] == report["rows_total"]
        assert len(export_path.read_text(encoding="utf-8").splitlines()) == report["rows_total"]
        first_line = json.loads(export_path.read_text(encoding="utf-8").splitlines()[0])
        assert {"db", "table", "pk", "row"} <= set(first_line)
        for table in ("entity", "claim", "document", "episode", "source"):
            count = conn.execute(f"select count(*) as n from {table}").fetchone()["n"]
            assert int(count) == 0, table
