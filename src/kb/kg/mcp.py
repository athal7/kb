"""Thin MCP stdio server exposing the read-only kg tools.

Uses newline-delimited JSON-RPC 2.0 with no external MCP dependency. The server
scope comes from ``KG_SCOPES`` (default ``public``); each tool call may narrow
it with a ``scope`` argument but can never widen it.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import queries
from .embed import active_backend
from .schema import connect

TOOLS: list[dict[str, Any]] = [
    {
        "name": "kg_resolve",
        "description": "Find entity candidates by name, alias or ID (access-filtered).",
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
        "description": "Assemble a token-bounded context pack for a task.",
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
]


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
                        "Read-only knowledge graph. Access scope is "
                        f"{','.join(sorted(self.scopes))}; private/restricted rows "
                        "are hidden unless scope was granted."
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

    def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        scopes = queries.narrow_scopes(args.get("scope"), self.scopes)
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
