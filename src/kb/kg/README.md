# `kb.kg` — Postgres knowledge-graph prototype

Read-only prototype of the knowledge graph scoped in
`~/.local/share/kb/evaluations/knowledge-graph-first-principles-2027-01-01.md`
(sections 2–4). Desk stores and the vault stay sources of truth;
`codebase-memory` stays a separate code index. No write API is exposed yet.

## Store

- Postgres 16 database `knowledge` on the local socket (`dbname=knowledge`).
- Extensions: `vector`, `pg_trgm`, `btree_gin`.
- Tables: `source`, `entity`, `claim` (bitemporal: `valid_from`/`valid_to`,
  `recorded_at`/`invalidated_at`, `status`, `superseded_by`), `document`,
  `chunk` (tsv + `vector(384)`), `mention`, `episode`, plus `ingest_file` for
  per-file content hashes and the `current_claim` view.
- Every entity, claim, document and episode carries a mandatory `access`
  (`public` | `private` | `restricted`); queries filter on it.

## Access model

Caller scopes are a set of allowed access labels, default **`public`** only
(default deny when unknown). The MCP server scope comes from `KG_SCOPES`; a
tool call may pass `scope` to narrow it, never widen it. The CLI takes
`--scope` / `KG_SCOPES`. Import classification:

- vault notes: frontmatter `access` if valid, else `private`;
- desk items/feeds: `restricted` when the title/about/feed says restricted,
  otherwise `private`;
- PR cache and derived entities: `private`.

## Import (read-only)

```sh
uv sync --dev
uv run python -m kb.kg init
KG_EMBED_BACKEND=hash uv run python -m kb.kg import
uv run python -m kb.kg --scope public,private,restricted status
```

Importers read `KB_ROOT` (default `~/.local/share/kb`: `people`, `projects`,
`products`, `decisions`) and `KG_DESKS_ROOT` (default
`~/.agent-of-empires/plugin-data/agent-of-empires.desks`: `*/desk.json`,
`.prs/*.json`). Each file is keyed by SHA-256 in `ingest_file`; unchanged files
are skipped (`--force` re-imports). A changed file replaces only its own
rows. Embeddings use a local 384-d `all-MiniLM-L6-v2` when
`sentence-transformers` is installed and cached, otherwise a deterministic
384-d hashed-embedding fallback (`KG_EMBED_BACKEND=hash` forces it). Both keep
hybrid search working offline.

## CLI (`kg` / `kb-kg` / `python -m kb.kg`)

```sh
S=public,private,restricted
uv run python -m kb.kg --scope $S resolve "0DIN Platform"
uv run python -m kb.kg --scope $S traverse "0DIN Platform" --pattern owns --direction in --depth 1
uv run python -m kb.kg --scope $S facts "agent-of-empires#8694" --predicate reviewed --history
uv run python -m kb.kg --scope $S facts "agent-of-empires/agent-of-empires#8694" --predicate reviewed --as-of 2027-01-01T02:00:00Z
uv run python -m kb.kg --scope $S traverse athal7 --pattern requested_review --direction in --depth 1
uv run python -m kb.kg --scope $S traverse auth --pattern tagged --direction in --depth 1
uv run python -m kb.kg --scope $S search "Odin auth OIDC SAML"
uv run python -m kb.kg --scope $S context "context pack for reviewing odin#1627" --max-tokens 1200
```

`traverse` uses a recursive CTE over `claim` (depth 1–3, cycle-guarded).
`search` combines `tsvector` rank with pgvector cosine distance and returns
provenance links. `context` resolves PR/entity anchors, gathers current facts,
review history from work items, decisions, hybrid prose chunks and neighbors
inside a token budget; every line carries access, confidence and source URI.

## MCP server

```sh
KG_SCOPES=public,private,restricted uv run python -m kb.kg mcp
```

Speaks newline-delimited JSON-RPC 2.0 on stdin/stdout (no extra dependency)
and exposes `kg_resolve`, `kg_facts`, `kg_traverse`, `kg_search`,
`kg_context`. CLI: `uv run kb-kg mcp` (or `kb-kg --scope ... mcp`).

Example client config:

```json
{
  "command": "uv",
  "args": ["run", "kb-kg", "mcp"],
  "env": {"KG_SCOPES": "public,private,restricted"}
}
```

## Tests

`uv run pytest tests/unit/test_kg.py` runs pure tests everywhere; the local
Postgres acceptance tests skip when the `knowledge` database is not reachable
or not imported. Run `import` first to execute them.
