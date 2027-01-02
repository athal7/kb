"""Thin MCP stdio server exposing the kg read and write tools.

Uses newline-delimited JSON-RPC 2.0 with no external MCP dependency. The server
scope comes from ``KG_SCOPES`` (default ``public``); each tool call may narrow
it with a ``scope`` argument but can never widen it. The original five read
tools stay read-only; write tools default access to ``private`` and cannot write
a label outside the server scope.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import queries, writes
from .embed import active_backend
from .schema import connect

TOOLS: list[dict[str, Any]] = [
    {
        "name": "kg_resolve",
        "description": "Find entity candidates by name, alias or ID (read-only, access-filtered).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "kinds": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 10},
                "scope": {"type": "string", "description": "Narrow comma-separated access scope"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "kg_facts",
        "description": "Current or historical claims for an entity, with provenance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "predicate": {"type": "string"},
                "as_of": {"type": "string"},
                "history": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 100},
                "scope": {"type": "string"},
            },
            "required": ["entity"],
        },
    },
    {
        "name": "kg_traverse",
        "description": "Typed subgraph traversal over claims (depth 1-3, recursive CTE).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start": {"type": "string"},
                "pattern": {"type": "string"},
                "direction": {"type": "string", "enum": ["in", "out", "both"]},
                "depth": {"type": "integer", "default": 2},
                "as_of": {"type": "string"},
                "limit": {"type": "integer", "default": 200},
                "scope": {"type": "string"},
            },
            "required": ["start"],
        },
    },
    {
        "name": "kg_search",
        "description": "Hybrid BM25/tsvector + pgvector search over prose, chunks and claims.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "kinds": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 10},
                "scope": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "kg_context",
        "description": "Assemble a token-bounded context pack for a task (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "anchors": {"type": "array", "items": {"type": "string"}},
                "max_tokens": {"type": "integer", "default": 1200},
                "scope": {"type": "string"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "kg_remember",
        "description": (
            "Append an episode (session/work summary) with provenance. "
            "Access defaults to private; no hard deletes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "session_key": {"type": "string"},
                "desk": {"type": "string"},
                "episode_scope": {"type": "string"},
                "at": {"type": "string"},
                "access": {"type": "string", "enum": ["public", "private", "restricted"]},
                "confidence": {"type": "number", "default": 0.7},
                "source_uri": {"type": "string"},
                "metadata": {"type": "object"},
                "scope": {
                    "type": "string",
                    "description": "Narrow comma-separated caller access scope",
                },
            },
            "required": ["summary"],
        },
    },
    {
        "name": "kg_assert",
        "description": (
            "Assert a claim (subject, predicate, object/value) with provenance, "
            "dedupe, optional supersession; default access private; no hard deletes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "predicate": {"type": "string"},
                "object": {"type": "string"},
                "value": {},
                "statement": {"type": "string"},
                "access": {"type": "string", "enum": ["public", "private", "restricted"]},
                "confidence": {"type": "number", "default": 0.8},
                "source_uri": {"type": "string"},
                "source_kind": {"type": "string", "default": "kg_assert"},
                "quote": {"type": "string"},
                "valid_from": {"type": "string"},
                "valid_to": {"type": "string"},
                "asserted_by": {"type": "string", "default": "agent:kg"},
                "status": {
                    "type": "string",
                    "enum": ["active", "candidate", "rejected", "superseded"],
                    "default": "active",
                },
                "supersedes": {"type": "string"},
                "supersede": {"type": "boolean", "default": False},
                "subject_kind": {"type": "string"},
                "object_kind": {"type": "string"},
                "scope": {
                    "type": "string",
                    "description": "Narrow comma-separated caller access scope",
                },
            },
            "required": ["subject", "predicate"],
        },
    },
    {
        "name": "kg_link",
        "description": (
            "Assert an entity-to-entity edge with provenance; resolves aliases before "
            "creating entities; default access private; no hard deletes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "predicate": {"type": "string"},
                "object": {"type": "string"},
                "access": {"type": "string", "enum": ["public", "private", "restricted"]},
                "confidence": {"type": "number", "default": 0.85},
                "statement": {"type": "string"},
                "source_uri": {"type": "string"},
                "source_kind": {"type": "string", "default": "kg_link"},
                "quote": {"type": "string"},
                "valid_from": {"type": "string"},
                "valid_to": {"type": "string"},
                "asserted_by": {"type": "string", "default": "agent:kg"},
                "status": {
                    "type": "string",
                    "enum": ["active", "candidate", "rejected", "superseded"],
                    "default": "active",
                },
                "supersedes": {"type": "string"},
                "supersede": {"type": "boolean", "default": False},
                "subject_kind": {"type": "string"},
                "object_kind": {"type": "string"},
                "scope": {
                    "type": "string",
                    "description": "Narrow comma-separated caller access scope",
                },
            },
            "required": ["subject", "predicate", "object"],
        },
    },
    {
        "name": "kg_explain",
        "description": "Explain provenance for a claim id or an entity's claims (access-filtered).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "claim": {"type": "string"},
                "predicate": {"type": "string"},
                "scope": {"type": "string"},
            },
            "required": ["claim"],
        },
    },
    {
        "name": "kg_review",
        "description": (
            "Review queue: candidate/low-confidence claims, open conflicts, dangling aliases."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 50},
                "confidence_threshold": {"type": "number", "default": 0.55},
                "include_dangling": {"type": "boolean", "default": True},
                "scope": {"type": "string"},
            },
        },
    },
    {
        "name": "kg_invalidate",
        "description": "Invalidate (tombstone) a claim without deleting it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "claim_id": {"type": "string"},
                "reason": {"type": "string"},
                "scope": {"type": "string"},
            },
            "required": ["claim_id"],
        },
    },
]

READ_TOOLS = {"kg_resolve", "kg_facts", "kg_traverse", "kg_search", "kg_context"}
WRITE_TOOLS = {"kg_remember", "kg_assert", "kg_link", "kg_invalidate"}


class KgMcpServer:
    def __init__(self, *, dsn: str | None = None, scopes: set[str] | None = None) -> None:
        self.dsn = dsn
        self.scopes = scopes or queries.parse_scopes()

    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        method = request.get("method")
        req_id = request.get("id")
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method == "initialize":
            protocol = (request.get("params") or {}).get("protocolVersion") or "2024-11-05"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": protocol,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "kg", "version": "0.1.0"},
                    "instructions": (
                        "Knowledge graph (read + write). Access scope is "
                        f"{','.join(sorted(self.scopes))}; private/restricted rows "
                        "are hidden unless scope was granted. Writes default to "
                        "private, cannot exceed the server scope, and never hard-delete."
                    ),
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            params = request.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                result = self.call_tool(str(name), args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(result, default=str)}
                        ],
                        "isError": False,
                    },
                }
            except Exception as exc:  # noqa: BLE001 - return MCP tool error to caller
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                            }
                        ],
                        "isError": True,
                    },
                }
        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def _write_access(self, args: dict[str, Any]) -> str:
        access = str(args.get("access") or "private")
        if access not in self.scopes:
            raise PermissionError(
                f"requested access '{access}' exceeds server scope "
                f"({', '.join(sorted(self.scopes))})"
            )
        return access

    def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        scopes = queries.narrow_scopes(args.get("scope"), self.scopes)
        if name in WRITE_TOOLS:
            access = self._write_access(args)
        with connect(self.dsn) as conn:
            if name == "kg_resolve":
                return queries.resolve(
                    conn,
                    str(args.get("query") or ""),
                    scopes,
                    kinds=args.get("kinds"),
                    limit=int(args.get("limit", 10)),
                )
            if name == "kg_facts":
                return queries.facts(
                    conn,
                    str(args.get("entity") or ""),
                    scopes,
                    predicate=args.get("predicate"),
                    as_of=args.get("as_of"),
                    include_history=bool(args.get("history", False)),
                    limit=int(args.get("limit", 100)),
                )
            if name == "kg_traverse":
                return queries.traverse(
                    conn,
                    str(args.get("start") or ""),
                    scopes,
                    pattern=args.get("pattern"),
                    direction=str(args.get("direction") or "both"),
                    depth=int(args.get("depth", 2)),
                    as_of=args.get("as_of"),
                    limit=int(args.get("limit", 200)),
                )
            if name == "kg_search":
                return queries.search(
                    conn,
                    str(args.get("query") or ""),
                    scopes,
                    kinds=args.get("kinds"),
                    limit=int(args.get("limit", 10)),
                )
            if name == "kg_context":
                return queries.context(
                    conn,
                    str(args.get("task") or ""),
                    scopes,
                    anchors=args.get("anchors") or [],
                    max_tokens=int(args.get("max_tokens", 1200)),
                )
            if name == "kg_remember":
                return writes.remember(
                    conn,
                    str(args.get("summary") or ""),
                    session_key=args.get("session_key"),
                    desk=args.get("desk"),
                    scope=args.get("episode_scope"),
                    at=args.get("at"),
                    access=access,
                    confidence=float(args.get("confidence", 0.7)),
                    source_uri=args.get("source_uri"),
                    metadata=args.get("metadata"),
                )
            if name == "kg_assert":
                return writes.assert_claim(
                    conn,
                    str(args.get("subject") or ""),
                    str(args.get("predicate") or ""),
                    obj=args.get("object"),
                    value=args.get("value"),
                    statement=args.get("statement"),
                    access=access,
                    confidence=float(args.get("confidence", 0.8)),
                    source_uri=args.get("source_uri"),
                    source_kind=str(args.get("source_kind") or "kg_assert"),
                    quote=args.get("quote"),
                    valid_from=args.get("valid_from"),
                    valid_to=args.get("valid_to"),
                    asserted_by=str(args.get("asserted_by") or "agent:kg"),
                    status=str(args.get("status") or "active"),
                    supersedes=args.get("supersedes"),
                    supersede=bool(args.get("supersede", False)),
                    subject_kind=args.get("subject_kind"),
                    object_kind=args.get("object_kind"),
                    scopes=scopes,
                )
            if name == "kg_link":
                return writes.link(
                    conn,
                    str(args.get("subject") or ""),
                    str(args.get("predicate") or ""),
                    str(args.get("object") or ""),
                    access=access,
                    confidence=float(args.get("confidence", 0.85)),
                    statement=args.get("statement"),
                    source_uri=args.get("source_uri"),
                    source_kind=str(args.get("source_kind") or "kg_link"),
                    quote=args.get("quote"),
                    valid_from=args.get("valid_from"),
                    valid_to=args.get("valid_to"),
                    asserted_by=str(args.get("asserted_by") or "agent:kg"),
                    status=str(args.get("status") or "active"),
                    supersedes=args.get("supersedes"),
                    supersede=bool(args.get("supersede", False)),
                    subject_kind=args.get("subject_kind"),
                    object_kind=args.get("object_kind"),
                    scopes=scopes,
                )
            if name == "kg_explain":
                return writes.explain(
                    conn,
                    str(args.get("claim") or ""),
                    scopes,
                    predicate=args.get("predicate"),
                )
            if name == "kg_review":
                return writes.review(
                    conn,
                    scopes,
                    limit=int(args.get("limit", 50)),
                    confidence_threshold=float(args.get("confidence_threshold", 0.55)),
                    include_dangling=bool(args.get("include_dangling", True)),
                )
            if name == "kg_invalidate":
                return writes.invalidate_claim(
                    conn,
                    str(args.get("claim_id") or ""),
                    reason=args.get("reason"),
                    scopes=scopes,
                )
        raise ValueError(f"unknown tool: {name}")

    def info(self) -> dict[str, Any]:
        return {
            "name": "kg",
            "version": "0.1.0",
            "scopes": sorted(self.scopes),
            "embed_backend": active_backend(),
        }


def serve(*, dsn: str | None = None, scopes: set[str] | None = None) -> None:
    server = KgMcpServer(dsn=dsn, scopes=scopes)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }
        else:
            response = server.handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, default=str) + "\n")
            sys.stdout.flush()
