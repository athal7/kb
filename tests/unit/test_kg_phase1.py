"""Phase-1 tests: write verbs, importers, sync worker, access and dual-read.

DB-dependent tests create and drop a scratch Postgres database and skip cleanly
when local Postgres is unavailable. The sync worker always runs against a
scratch vault copy, never the live vault.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg.rows import dict_row  # noqa: E402

from kb.kg import adapters, dualcheck, queries, sync, writes  # noqa: E402
from kb.kg.importer import Importer  # noqa: E402
from kb.kg.projection import split_raw_frontmatter  # noqa: E402
from kb.kg.schema import apply_schema  # noqa: E402
from kb.kg.vaultfs import (  # noqa: E402
    conflict_copy_base,
    is_ignored_rel,
    iter_managed_markdown,
)

ALL = {"public", "private", "restricted"}


@pytest.fixture(autouse=True)
def _hash_embeddings(monkeypatch):
    monkeypatch.setenv("KG_EMBED_BACKEND", "hash")


@pytest.fixture
def scratch_db():
    """A fresh scratch database with the kg schema; dropped after the test."""
    name = f"kg_p1_test_{uuid.uuid4().hex[:10]}"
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


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


ALICE_NOTE = """---
type: person
email: alice@example.com
slack: U0ALICE
github: alice
title: Staff Engineer
team: Engineering
aliases:
  - Alice
  - alice-dev
projects:
  - "[[KB Tool]]"
custom_key: keep-me
last_updated: 2027-01-01
---

# Alice Example

## Notes
Original body paragraph.
"""

PROJECT_NOTE = """---
type: project
status: active
github: https://github.com/example/kb-tool
aliases:
  - KB Tool
  - kb tooling
people:
  - "[[Alice Example]]"
last_updated: 2027-01-01
---

# KB Tool

Project body.
"""

PRODUCT_NOTE = """---
type: product
status: active
linear: label:example
repos:
  - kb-tool
aliases:
  - Example Platform
last_updated: 2027-01-01
---

# Example Platform

Product body.
"""

JOURNAL_NOTE = """# 2027-01-01

## Work
- Did the thing with [[KB Tool]].
"""


@pytest.fixture
def scratch_vault(tmp_path):
    root = tmp_path / "kb"
    _write(root / "people" / "alice.md", ALICE_NOTE)
    _write(root / "projects" / "kb-tool.md", PROJECT_NOTE)
    _write(root / "products" / "example.md", PRODUCT_NOTE)
    _write(root / "journal" / "2027-01-01.md", JOURNAL_NOTE)
    return root


def _import(conn, vault: Path, *, force: bool = False) -> dict:
    importer = Importer(conn, vault_root=vault, desks_root=vault.parent / "no-desks", force=force)
    stats = importer.run()
    return stats


class DescribePhase1Import:
    def it_imports_all_managed_dirs_and_is_idempotent(self, scratch_db, scratch_vault):
        conn, _dsn = scratch_db
        first = _import(conn, scratch_vault)
        assert first["vault_documents"] == 4
        assert first["files_imported"] >= 4
        doc_types = {
            r["type"]
            for r in conn.execute("select type from document where path like 'vault://%'").fetchall()
        }
        assert doc_types == {"person", "project", "product", "journal"}

        def snapshot():
            tables = [
                "entity",
                "claim",
                "document",
                "chunk",
                "episode",
                "source",
                "alias",
                "ingest_file",
            ]
            out = {}
            for table in tables:
                row = conn.execute(f"select count(*) as n from {table}").fetchone()
                out[table] = int(row["n"])
            digest = conn.execute(
                """
                select md5(string_agg(id::text || coalesce(statement, ''), '|'
                                  order by id)) as d
                from claim
                """
            ).fetchone()["d"]
            out["claim_digest"] = digest
            doc_digest = conn.execute(
                "select md5(string_agg(path || hash, '|' order by path)) as d from document"
            ).fetchone()["d"]
            out["doc_digest"] = doc_digest
            return out

        before = snapshot()
        second = _import(conn, scratch_vault)
        assert second["files_imported"] == 0
        assert second["files_skipped"] >= 4
        assert snapshot() == before

    def it_skips_icloud_conflict_copies_and_machine_churn(self, scratch_db, scratch_vault):
        root = scratch_vault
        _write(root / "people" / "alice 2.md", ALICE_NOTE.replace("Staff Engineer", "Copy"))
        _write(
            root / "people" / "alice (conflicted copy).md",
            ALICE_NOTE.replace("Staff Engineer", "Conflicted"),
        )
        _write(root / ".obsidian" / "workspace.json", "{}")
        _write(root / "kb.db", "not a db")
        _write(root / ".DS_Store", "junk")
        _write(root / "people" / ".DS_Store", "junk")
        _write(root / ".cq-projects-old.json", "{}")
        conn, _dsn = scratch_db
        assert is_ignored_rel(".obsidian/workspace.json")
        assert is_ignored_rel("kb.db")
        assert is_ignored_rel(".cq-projects-old.json")
        assert conflict_copy_base(root / "people" / "alice 2.md", root) == "people/alice.md"
        assert (
            conflict_copy_base(root / "people" / "alice (conflicted copy).md", root)
            == "people/alice.md"
        )
        managed = {p.relative_to(root).as_posix() for p in iter_managed_markdown(root)}
        assert managed == {
            "people/alice.md",
            "projects/kb-tool.md",
            "products/example.md",
            "journal/2027-01-01.md",
        }
        stats = _import(conn, root)
        assert stats["conflict_copies_skipped"] == 2
        assert stats["vault_documents"] == 4
        names = {r["name"] for r in conn.execute("select name from entity").fetchall()}
        assert "Alice Example" in names
        assert not any("Copy" in n or "Conflicted" in n for n in names)


class DescribePhase1RoundTripAndSync:
    def it_round_trips_file_to_db_to_file_and_projects_db_changes(self, scratch_db, scratch_vault):
        conn, _dsn = scratch_db
        root = scratch_vault
        note = root / "people" / "alice.md"
        original = note.read_text(encoding="utf-8")

        stats = sync.run_once(conn, root, wait_lock=True)
        assert stats["file_to_db"] >= 4
        assert note.read_text(encoding="utf-8") == original

        # DB change projects back to the file, preserving custom keys and body.
        conn.execute("update claim set status = 'superseded' where predicate = 'has_title'")
        writes.assert_claim(
            conn,
            "Alice Example",
            "has_title",
            value={"value": "Principal Engineer"},
            access="private",
        )
        conn.commit()
        stats = sync.run_once(conn, root, wait_lock=True)
        assert stats["db_to_file"] >= 1
        updated = note.read_text(encoding="utf-8")
        assert "title: Principal Engineer" in updated
        assert "custom_key: keep-me" in updated
        assert "# Alice Example\n\n## Notes\nOriginal body paragraph.\n" in updated
        old_fm, old_body, _ = split_raw_frontmatter(original)
        new_fm, new_body, _ = split_raw_frontmatter(updated)
        assert new_body == old_body
        # aliases order preserved
        assert "  - Alice\n  - alice-dev\n" in new_fm

        # Second pass is a no-op and byte-stable.
        again = sync.run_once(conn, root, wait_lock=True)
        assert again["db_to_file"] == 0
        assert again["file_to_db"] == 0
        assert note.read_text(encoding="utf-8") == updated

        # File -> DB manual edit (title + body) applies to the DB without rewriting the file.
        edited = updated.replace("title: Principal Engineer", "title: Staff Engineer")
        edited = edited.replace("Original body paragraph.", "Edited body paragraph.")
        note.write_text(edited, encoding="utf-8")
        stats = sync.run_once(conn, root, wait_lock=True)
        assert stats["file_to_db"] >= 1
        assert note.read_text(encoding="utf-8") == edited
        row = conn.execute(
            "select body from document where path = 'vault://people/alice.md'"
        ).fetchone()
        assert "Edited body paragraph." in row["body"]
        title_claim = conn.execute(
            """
            select c.value from claim c join entity e on e.id = c.subject_id
            where e.name = 'Alice Example' and c.predicate = 'has_title'
              and c.status = 'active' and c.valid_to is null
            """
        ).fetchone()
        assert title_claim["value"]["value"] == "Staff Engineer"

    def it_writes_a_conflict_copy_and_queues_review_when_both_sides_change(
        self, scratch_db, scratch_vault
    ):
        conn, _dsn = scratch_db
        root = scratch_vault
        note = root / "people" / "alice.md"
        sync.run_once(conn, root, wait_lock=True)
        base_raw = note.read_text(encoding="utf-8")

        # Both sides change the same managed key (title).
        conn.execute("update claim set status = 'superseded' where predicate = 'has_title'")
        writes.assert_claim(
            conn,
            "Alice Example",
            "has_title",
            value={"value": "DB Engineer"},
            access="private",
        )
        conn.commit()
        file_raw = base_raw.replace("title: Staff Engineer", "title: File Engineer")
        file_raw = file_raw.replace("Original body paragraph.", "File body change.")
        note.write_text(file_raw, encoding="utf-8")

        stats = sync.run_once(conn, root, wait_lock=True)
        assert stats["conflicts"] == 1
        assert note.read_text(encoding="utf-8") == file_raw  # live file untouched
        conflict_row = conn.execute(
            "select * from sync_conflict where status = 'open'"
        ).fetchone()
        assert conflict_row is not None
        assert conflict_row["path"] == "people/alice.md"
        assert "title" in list(conflict_row["conflict_keys"])
        conflict_copy = root / conflict_row["conflict_path"]
        assert conflict_copy.is_file()
        copy_text = conflict_copy.read_text(encoding="utf-8")
        assert "DB Engineer" in copy_text and "File Engineer" in copy_text
        assert conflict_row["claim_id"] is not None
        claim = conn.execute(
            "select status, confidence from claim where id = %s",
            (conflict_row["claim_id"],),
        ).fetchone()
        assert claim["status"] == "candidate"
        review = writes.review(conn, ALL)
        assert review["counts"]["conflicts"] >= 1
        assert any(c["id"] == str(conflict_row["id"]) for c in review["conflicts"])
        # DB keeps its current body; conflict was not silently imported.
        doc = conn.execute(
            "select body from document where path = 'vault://people/alice.md'"
        ).fetchone()
        assert "File body change." not in doc["body"]

        # A repeat sync pass does not duplicate the open conflict.
        again = sync.run_once(conn, root, wait_lock=True)
        count = conn.execute(
            "select count(*) as n from sync_conflict where status = 'open'"
        ).fetchone()["n"]
        assert count == 1
        assert again["conflicts"] == 0

    def it_merges_non_conflicting_file_and_db_changes(self, scratch_db, scratch_vault):
        conn, _dsn = scratch_db
        root = scratch_vault
        note = root / "people" / "alice.md"
        sync.run_once(conn, root, wait_lock=True)
        base_raw = note.read_text(encoding="utf-8")

        # DB changes title; file changes email.
        conn.execute("update claim set status = 'superseded' where predicate = 'has_title'")
        writes.assert_claim(
            conn,
            "Alice Example",
            "has_title",
            value={"value": "DB Engineer"},
            access="private",
        )
        conn.commit()
        edited = base_raw.replace("email: alice@example.com", "email: alice2@example.com")
        edited = edited.replace("Original body paragraph.", "Merged body paragraph.")
        note.write_text(edited, encoding="utf-8")
        stats = sync.run_once(conn, root, wait_lock=True)
        assert stats["conflicts"] == 0
        merged = note.read_text(encoding="utf-8")
        assert "title: DB Engineer" in merged
        assert "email: alice2@example.com" in merged
        doc = conn.execute(
            "select body from document where path = 'vault://people/alice.md'"
        ).fetchone()
        assert "Merged body paragraph." in doc["body"]

    def it_records_icloud_conflict_copies_in_conflict_queue_not_as_notes(
        self, scratch_db, scratch_vault
    ):
        conn, _dsn = scratch_db
        root = scratch_vault
        sync.run_once(conn, root, wait_lock=True)
        copy_path = root / "people" / "alice 2.md"
        copy_path.write_text(ALICE_NOTE.replace("Staff Engineer", "iCloud copy"), encoding="utf-8")
        stats = sync.run_once(conn, root, wait_lock=True)
        assert stats["conflict_copies"] == 1
        rows = conn.execute(
            "select * from sync_conflict where resolution = 'icloud-conflict-copy'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["conflict_path"] == "people/alice 2.md"
        assert rows[0]["path"] == "people/alice.md"
        # Not imported as a new note/entity.
        assert (
            conn.execute(
                "select count(*) as n from document where path = 'vault://people/alice 2.md'"
            ).fetchone()["n"]
            == 0
        )
        review = writes.review(conn, ALL)
        assert any(c["resolution"] == "icloud-conflict-copy" for c in review["conflicts"])
        # dualcheck ignores the conflict copy and still reports zero diffs.
        report = dualcheck.dualcheck(conn, root)
        assert report["diff_count"] == 0, report["diffs"]

    def it_enforces_single_sync_lock(self, scratch_db):
        conn, dsn = scratch_db
        assert sync.acquire_lock(conn) is True
        with psycopg.connect(dsn, row_factory=dict_row) as other:
            assert sync.acquire_lock(other) is False
        sync.release_lock(conn)
        with psycopg.connect(dsn, row_factory=dict_row) as other:
            assert sync.acquire_lock(other) is True
            sync.release_lock(other)


class DescribePhase1Access:
    def it_hides_vault_private_rows_from_default_public_scope_and_cannot_widen(
        self, scratch_db, scratch_vault, monkeypatch
    ):
        conn, dsn = scratch_db
        _import(conn, scratch_vault)
        assert queries.resolve(conn, "Alice Example", {"public"})["results"] == []
        assert queries.facts(conn, "Alice Example", {"public"})["claims"] == []
        assert queries.traverse(conn, "KB Tool", {"public"})["results"] == []
        assert queries.search(conn, "Original body paragraph", {"public"})["results"] == []
        counts = queries.graph_counts(conn, {"public"})["counts"]
        assert counts["entity"]["visible"] == 0
        assert counts["claim"]["visible"] == 0
        assert counts["document"]["visible"] == 0
        assert counts["chunk"]["visible"] == 0
        with pytest.raises(PermissionError):
            queries.narrow_scopes("private", {"public"})
        with pytest.raises(PermissionError):
            queries.narrow_scopes("restricted", {"public", "private"})

        # Default MCP scope (KG_SCOPES unset -> public) sees zero vault rows.
        monkeypatch.delenv("KG_SCOPES", raising=False)
        from kb.kg.mcp import KgMcpServer

        server = KgMcpServer(dsn=dsn)
        payload = server.call_tool("kg_resolve", {"query": "Alice Example"})
        assert payload["results"] == []
        review = server.call_tool("kg_review", {})
        assert review["candidates"] == []
        # A public-only server cannot write private rows.
        with pytest.raises(PermissionError):
            server.call_tool(
                "kg_assert",
                {"subject": "Alice Example", "predicate": "has_title", "value": "X"},
            )
        ok = server.call_tool(
            "kg_assert",
            {
                "subject": "Public Thing",
                "predicate": "has_status",
                "value": {"value": "active"},
                "access": "public",
            },
        )
        assert ok["access"] == "public"


class DescribePhase1WriteVerbs:
    def it_remembers_asserts_links_explains_supersedes_and_never_deletes(self, scratch_db):
        conn, _dsn = scratch_db
        ep = writes.remember(
            conn,
            "Reviewed the schema migration plan.",
            session_key="s1",
            desk="kb",
            at="2027-01-01T10:00:00Z",
            access="private",
        )
        assert ep["access"] == "private"
        source = conn.execute(
            "select * from source where id = %s", (ep["source_id"],)
        ).fetchone()
        assert source["uri"].startswith("kg://episode/")
        assert ep["episode_id"] in {
            str(r["id"]) for r in conn.execute("select id from episode").fetchall()
        }

        ent_id = writes.resolve_or_create_entity(
            conn, "Alice Example", kind="Person", aliases=["Alice", "alice-dev"]
        )
        # Alias resolution happens before creating a new entity.
        claim1 = writes.assert_claim(
            conn,
            "Alice",
            "has_title",
            value={"value": "Staff Engineer"},
            confidence=0.95,
        )
        assert claim1["subject_id"] == ent_id
        assert conn.execute("select count(*) as n from entity where kind='Person'").fetchone()[
            "n"
        ] == 1
        assert claim1["access"] == "private"
        assert claim1["source"]["uri"].startswith("kg://")

        claim2 = writes.assert_claim(
            conn,
            "Alice Example",
            "has_title",
            value={"value": "Principal Engineer"},
            supersede=True,
            confidence=0.95,
        )
        old = conn.execute("select * from claim where id = %s", (claim1["id"],)).fetchone()
        assert old["status"] == "superseded"
        assert str(old["superseded_by"]) == claim2["id"]
        assert old["valid_to"] is not None
        # No hard delete: both rows remain.
        assert conn.execute("select count(*) as n from claim").fetchone()["n"] >= 2

        explained = writes.explain(conn, claim2["id"], ALL)
        assert explained["claim"]["id"] == claim2["id"]
        assert any(c["id"] == claim1["id"] for c in explained["supersedes"])

        link = writes.link(
            conn,
            "Alice Example",
            "works_on",
            "KB Tool",
            object_kind="Project",
            confidence=0.9,
        )
        assert link["object"]["name"] == "KB Tool"
        assert writes.explain(conn, link["id"], ALL)["claim"]["predicate"] == "works_on"

        candidate = writes.assert_claim(
            conn,
            "KB Tool",
            "has_status",
            value={"value": "maybe-active"},
            status="candidate",
            confidence=0.4,
        )
        queue = writes.review(conn, ALL)
        cand_ids = {c["id"] for c in queue["candidates"]}
        assert candidate["id"] in cand_ids

        total_claims = conn.execute("select count(*) as n from claim").fetchone()["n"]
        inv = writes.invalidate_claim(conn, claim2["id"], reason="superseded by test")
        assert inv["status"] == "rejected"
        assert conn.execute("select count(*) as n from claim").fetchone()["n"] == total_claims
        facts_now = queries.facts(conn, "Alice Example", ALL, predicate="has_title")
        assert facts_now["claims"] == []

    def it_exposes_write_tools_over_mcp_and_cli(self, scratch_db):
        conn, dsn = scratch_db
        from click.testing import CliRunner

        from kb.kg.cli import cli as kg_cli
        from kb.kg.mcp import TOOLS, KgMcpServer

        names = {tool["name"] for tool in TOOLS}
        assert {
            "kg_resolve",
            "kg_facts",
            "kg_traverse",
            "kg_search",
            "kg_context",
            "kg_remember",
            "kg_assert",
            "kg_link",
            "kg_explain",
            "kg_review",
        } <= names

        server = KgMcpServer(dsn=dsn, scopes=ALL)
        res = server.call_tool(
            "kg_assert",
            {
                "subject": "MCP Subject",
                "predicate": "has_status",
                "value": {"value": "active"},
                "access": "private",
            },
        )
        assert res["predicate"] == "has_status"
        exp = server.call_tool("kg_explain", {"claim": res["id"]})
        assert exp["claim"]["id"] == res["id"]
        rev = server.call_tool("kg_review", {})
        assert "candidates" in rev

        runner = CliRunner()
        r = runner.invoke(
            kg_cli,
            ["--dsn", dsn, "remember", "CLI episode summary", "--desk", "kb"],
        )
        assert r.exit_code == 0, r.output
        payload = json.loads(r.output)
        assert payload["summary"] == "CLI episode summary"
        r = runner.invoke(
            kg_cli,
            [
                "--dsn",
                dsn,
                "assert",
                "CLI Subject",
                "has_status",
                "--value",
                '{"value": "active"}',
            ],
        )
        assert r.exit_code == 0, r.output
        claim = json.loads(r.output)
        r = runner.invoke(kg_cli, ["--dsn", dsn, "link", "CLI Subject", "part_of", "CLI Parent"])
        assert r.exit_code == 0, r.output
        r = runner.invoke(
            kg_cli,
            ["--dsn", dsn, "--scope", "public,private,restricted", "explain", claim["id"]],
        )
        assert r.exit_code == 0, r.output
        assert json.loads(r.output)["claim"]["id"] == claim["id"]
        r = runner.invoke(
            kg_cli,
            ["--dsn", dsn, "--scope", "public,private,restricted", "review"],
        )
        assert r.exit_code == 0, r.output
        assert "counts" in json.loads(r.output)


class DescribePhase1DualRead:
    def it_reports_zero_diffs_after_import(self, scratch_db, scratch_vault):
        conn, _dsn = scratch_db
        _import(conn, scratch_vault)
        report = dualcheck.dualcheck(conn, scratch_vault)
        assert report["diff_count"] == 0, report["diffs"]
        assert report["counts"]["people"] == 1
        assert report["counts"]["projects"] == 1
        assert report["counts"]["products"] == 1
        assert report["counts"]["journal"] == 1
        assert report["counts"]["vault_files"] == 4

    def it_reads_back_the_same_shapes_through_adapters_and_flag_is_off_by_default(
        self, scratch_db, scratch_vault, monkeypatch
    ):
        conn, _dsn = scratch_db
        _import(conn, scratch_vault)
        assert adapters.adapter_enabled() is True
        monkeypatch.setenv("KB_KG_ADAPTER", "0")
        assert adapters.adapter_enabled() is False
        monkeypatch.setenv("KB_KG_ADAPTER", "1")
        assert adapters.adapter_enabled() is True
        people = adapters.people_list(conn, ALL)
        assert people == [
            {
                "name": "Alice Example",
                "title": "Staff Engineer",
                "team": "Engineering",
                "email": "alice@example.com",
                "slack_id": "U0ALICE",
                "github": "alice",
                "aliases": ["Alice", "alice-dev"],
            }
        ]
        project = adapters.projects_list(conn, ALL)[0]
        assert project["product"] is None
        assert project["people"] == ["Alice Example"]
        assert adapters.journal_show(conn, "2027-01-01", ALL) is not None
