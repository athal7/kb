"""Unit and local-Postgres acceptance tests for the kg prototype.

The pure tests always run. Integration tests use the local `knowledge` database
(or KG_TEST_DSN) and skip when it is not reachable or not imported.
"""

from __future__ import annotations

import json
import math

import pytest

from kb.kg import queries
from kb.kg.embed import DIM, embed_text
from kb.kg.importer import (
    chunk_text,
    classify_desk_text,
    parse_dt,
    stable_id,
    wikilink_targets,
)


class DescribePureHelpers:
    def it_defaults_scopes_to_public_only(self, monkeypatch):
        monkeypatch.delenv("KG_SCOPES", raising=False)
        assert queries.parse_scopes() == {"public"}
        assert queries.parse_scopes("private,restricted") == {"private", "restricted"}

    def it_rejects_unknown_scope_labels(self):
        with pytest.raises(ValueError):
            queries.parse_scopes("public,secret")

    def it_only_narrows_server_scopes(self):
        assert queries.narrow_scopes("private", {"public", "private"}) == {"private"}
        with pytest.raises(PermissionError):
            queries.narrow_scopes("restricted", {"public", "private"})

    def it_chunks_long_text_within_bounds(self):
        text = "\n\n".join(f"paragraph {i} " + "word " * 60 for i in range(8))
        chunks = chunk_text(text, max_chars=400, overlap=50)
        assert len(chunks) > 1
        assert max(len(c) for c in chunks) <= 400
        assert any(c.startswith("paragraph") for c in chunks)

    def it_produces_deterministic_384d_normalized_embeddings(self):
        vec = embed_text("odin auth OIDC SAML")
        assert len(vec) == DIM
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-6)
        assert vec == embed_text("odin auth OIDC SAML")

    def it_classifies_desk_text_private_by_default_and_restricted_marker(self):
        assert classify_desk_text("plain desk note") == "private"
        assert classify_desk_text("see restricted Linear 0DIN-1") == "restricted"
        assert classify_desk_text("private GitHub review") == "private"

    def it_parses_timestamps_and_wikilinks(self):
        dt = parse_dt("2026-12-18T15:53:20Z")
        assert dt is not None and dt.isoformat() == "2026-12-18T15:53:20+00:00"
        assert parse_dt("not a date") is None
        assert wikilink_targets("see [[0din|0DIN Platform]] and [[Andrew Thal]]") == [
            "0din",
            "Andrew Thal",
        ]

    def it_makes_stable_ids(self):
        assert stable_id("entity", "Person", "Andrew Thal") == stable_id(
            "entity", "Person", "Andrew Thal"
        )
        assert stable_id("entity", "Person", "Andrew Thal") != stable_id(
            "entity", "Person", "Raj Singh"
        )


def _connect_or_skip():
    from kb.kg.schema import connect

    try:
        conn = connect()
    except Exception as exc:  # pragma: no cover - depends on local Postgres
        pytest.skip(f"local knowledge database not available: {exc}")
    row = conn.execute(
        "select count(*) as n from information_schema.tables where table_name = 'claim'"
    ).fetchone()
    if not row or not row["n"]:
        conn.close()
        pytest.skip("knowledge database is not initialized")
    count = conn.execute("select count(*) as n from entity").fetchone()["n"]
    if not count:
        conn.close()
        pytest.skip("knowledge database has no imported rows")
    return conn


ALL = {"public", "private", "restricted"}


class DescribeAcceptanceOnLocalGraph:
    def it_answers_who_owns_0din_platform_with_provenance_and_scope_filtering(self):
        conn = _connect_or_skip()
        try:
            result = queries.traverse(
                conn, "0DIN Platform", ALL, pattern="owns", direction="in", depth=1
            )
            owners = {
                r["name"]
                for r in result["results"]
                if r["depth"] == 1 and r["predicates"] == ["owns"]
            }
            assert {"Andrew Thal", "Mahmoud Hafez", "Raj Singh"} <= owners
            claim = next(
                e for r in result["results"] for e in r["edges"] if e["predicate"] == "owns"
            )
            assert claim["source"]["uri"].startswith("file://")
            assert claim["source"]["sha256"]
            assert queries.traverse(
                conn, "0DIN Platform", {"public"}, pattern="owns", direction="in", depth=1
            )["start"] is None
        finally:
            conn.close()

    def it_lists_open_prs_awaiting_athal7_review(self):
        conn = _connect_or_skip()
        try:
            result = queries.traverse(
                conn, "athal7", ALL, pattern="requested_review", direction="in", depth=1
            )
            awaited = {
                r["name"] for r in result["results"] if r["depth"] == 1 and r["edges"]
            }
            assert "holmgang#71" in awaited
            assert "holmgang#72" in awaited
            # Restricted/private rows are hidden from a public-only caller.
            assert queries.traverse(
                conn, "athal7", {"public"}, pattern="requested_review", direction="in"
            )["start"] is None
            # Review state at current head is computed against the cached head SHA.
            current = queries.facts(
                conn,
                "agent-of-empires#8682",
                ALL,
                predicate="reviewed",
                include_history=False,
            )
            states = {
                (c["value"]["reviewer"], c["value"]["at_head"]) for c in current["claims"]
            }
            assert ("athal7", True) in states or ("athal7", False) in states
            assert all(c["source"]["uri"] for c in current["claims"])
        finally:
            conn.close()

    def it_tracks_supersession_and_as_of_for_review_claims(self):
        conn = _connect_or_skip()
        try:
            history = queries.facts(
                conn,
                "agent-of-empires/agent-of-empires#8694",
                ALL,
                predicate="reviewed",
                include_history=True,
            )["claims"]
            superseded = [c for c in history if c["status"] == "superseded"]
            assert superseded
            assert any(c["superseded_by"] for c in superseded)
            old = queries.facts(
                conn,
                "agent-of-empires/agent-of-empires#8694",
                ALL,
                predicate="reviewed",
                as_of="2027-01-01T02:00:00Z",
            )["claims"]
            assert all(c["value"]["commit_sha"].startswith("858c6182") for c in old)
        finally:
            conn.close()

    def it_builds_a_bounded_context_pack_for_reviewing_odin_1627(self):
        conn = _connect_or_skip()
        try:
            pack = queries.context(
                conn, "context pack for reviewing odin#1627", ALL, max_tokens=1200
            )
            assert pack["token_estimate"] <= pack["budget_tokens"]
            assert pack["latency_ms"] < 5000
            names = {a["name"] for a in pack["anchors"]}
            assert "odin#1627" in names
            assert "file://" in pack["markdown"]
            section_names = [s["name"] for s in pack["sections"]]
            assert "Work items" in section_names
            public_pack = queries.context(
                conn, "context pack for reviewing odin#1627", {"public"}, max_tokens=1200
            )
            assert "odin#1627" not in {a["name"] for a in public_pack["anchors"]}
        finally:
            conn.close()

    def it_finds_decisions_touching_odin_auth(self):
        conn = _connect_or_skip()
        try:
            about = queries.traverse(
                conn, "0DIN Platform", ALL, pattern="about", direction="in", depth=1, limit=500
            )
            auth = queries.traverse(
                conn, "auth", ALL, pattern="tagged", direction="in", depth=1, limit=500
            )
            about_ids = {r["id"] for r in about["results"] if r["kind"] == "Decision"}
            auth_ids = {r["id"] for r in auth["results"] if r["kind"] == "Decision"}
            both = about_ids & auth_ids
            assert len(both) >= 3
            # Private/restricted decisions stay hidden from public callers.
            assert queries.traverse(
                conn, "auth", {"public"}, pattern="tagged", direction="in"
            )["start"] is None
        finally:
            conn.close()

    def it_searches_hybrid_chunks_with_access_scope(self):
        conn = _connect_or_skip()
        try:
            result = queries.search(conn, "Odin auth OIDC SAML", ALL, limit=5)
            assert result["results"]
            assert all(r["access"] in ALL for r in result["results"])
            assert queries.search(conn, "Odin auth", {"public"}, limit=5)["results"] == []
        finally:
            conn.close()

    def it_exposes_thin_mcp_tools_and_denies_scope_widening(self):
        _connect_or_skip().close()
        from kb.kg.mcp import KgMcpServer

        server = KgMcpServer(scopes={"public", "private"})
        init = server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        assert init["result"]["serverInfo"]["name"] == "kg"
        tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in tools["result"]["tools"]}
        assert {
            "kg_resolve",
            "kg_facts",
            "kg_traverse",
            "kg_search",
            "kg_context",
        } <= names
        # Phase-1 write verbs are exposed as tools; the original five stay read-only.
        assert {
            "kg_remember",
            "kg_assert",
            "kg_link",
            "kg_explain",
            "kg_review",
        } <= names
        denied = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "kg_resolve",
                    "arguments": {"query": "0DIN Platform", "scope": "restricted"},
                },
            }
        )
        assert denied["result"]["isError"] is True
        assert "exceed server scope" in denied["result"]["content"][0]["text"]
        ok = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "kg_resolve", "arguments": {"query": "0DIN Platform"}},
            }
        )
        payload = json.loads(ok["result"]["content"][0]["text"])
        assert payload["results"][0]["name"] == "0DIN Platform"
