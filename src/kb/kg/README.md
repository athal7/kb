# `kb.kg` — Postgres knowledge graph (phase 2: live vault sync, DB-first kb writes)

Implements the migration plan
(`~/.local/share/kb/evaluations/kg-migration-3-to-1-2027-01-01.md`, sections 1
and 4). The local Postgres database `knowledge` is the canonical write core and
index; the Obsidian vault stays the human editing surface and the `kb` CLI uses
the kg-backed adapters by default, with `VaultIndex` kept as the soak fallback.

## Vault location (iCloud requirement)

The maintainer requires the new kb vault to live in iCloud Drive with a
symlink at `~/.local/share/kb`:

- target vault path: `~/Library/Mobile Documents/com~apple~CloudDocs/kb`
- symlink: `~/.local/share/kb -> ~/Library/Mobile Documents/com~apple~CloudDocs/kb`
  so `KB_ROOT`, the `kb` CLI, OMP `vault://` and the importer keep working.
- **Postgres stays local and never goes in iCloud.** Only Markdown/attachment
  files live in iCloud.
- The move is **not performed in phase 1** (plan item for phase 2 cutover).
- Machine-local churn is excluded from indexing (`vaultfs.py`, `.obsidian/workspace*`,
  `kb.db`, locks, `.DS_Store`, hidden `.cq-*`/`.kb-*` archives, `conflicts/`).
- iCloud conflict copies (`file 2.md`, `file (conflicted copy).md`,
  `file (1).md`) are never imported as new notes; the sync worker records them
  in the conflict queue (`sync_conflict` + candidate review claim) and leaves
  them untouched.

## Store

- Postgres 16 database `knowledge` on the local socket (`dbname=knowledge`).
- Extensions: `vector`, `pg_trgm`, `btree_gin`.
- Tables: `source`, `entity`, `alias`, `claim` (bitemporal:
  `valid_from`/`valid_to`, `recorded_at`/`invalidated_at`, `status`,
  `superseded_by`), `document`, `chunk` (tsv + `vector(384)`), `mention`,
  `episode`, `ingest_file`, `sync_state`, `sync_conflict`,
  `schema_version`, plus the `current_claim` view.
- Every entity, claim, document and episode carries a mandatory `access`
  (`public` | `private` | `restricted`); queries filter on it.
- Schema migrations are idempotent (`create table if not exists`,
  `alter table ... add column if not exists`, `schema_version`).
- Phase-1 schema additions:
  - `sync_state(file_uri pk, path, file_sha, db_sha, db_frontmatter jsonb,
    db_frontmatter_text, last_synced_at, state)` — per-file hash + DB frontmatter
    snapshot for 3-way sync.
  - `alias(alias_norm, kind, source, alias, entity_id, ord, status, ...)` —
    person/project/product/repo aliases, resolved before creating entities;
    dangling entries are kept with `status='dangling'` and surface in review.
  - `ActionItem` entity kind (`VALID_KINDS`), imported from optional
    `action-items.md` (absent in the current vault).
  - `document.invalidated_at` for tombstoned/deleted notes (no hard deletes).

## Access model

Caller scopes are a set of allowed access labels, default **`public`** only
(default deny when unknown). The MCP server scope comes from `KG_SCOPES`; a
tool call may pass `scope` to narrow it, never widen it. Write tools default
`access` to `private` and cannot write a label outside the server scope. The
CLI takes `--scope` / `KG_SCOPES`; local human writes accept any valid access
label. Import classification:

- vault notes: frontmatter `access` if valid, else `private`;
- desk items/feeds: `restricted` when the title/about/feed says restricted,
  otherwise `private`;
- PR cache and derived entities: `private`;
- alias tables: no access label of their own; resolution follows the entity.

## Import (read-only, hash-keyed incremental)

```sh
uv sync --dev
uv run python -m kb.kg init
KG_EMBED_BACKEND=hash uv run python -m kb.kg import
uv run python -m kb.kg --scope public,private,restricted status
```

Importers read `KB_ROOT` (default `~/.local/share/kb`) across:

- `people/`, `projects/`, `products/`, `decisions/` (existing prototype);
- `journal/` (160 notes → document type `journal` + chunks + mentions);
- `evaluations/` (5 → document type `evaluation`);
- `desks/` (17) and `desk-surfaced/` (4) → document types `desk` /
  `desk-surfaced`;
- root alias tables `names.json`, `projects.json`, `product-labels.json`,
  `github-repos.json` → `alias` table (dangling entries kept + warned);
- optional root `action-items.md` → `ActionItem` entities + `has_status`
  claims;
- `KG_DESKS_ROOT` desk stores (`*/desk.json`, `.prs/*.json`).

Every file is keyed by SHA-256 in `ingest_file`; unchanged files are skipped
with no rows written (`--force` re-imports). A changed file invalidates its own
old claims (`invalidated_at`, `status='superseded'`) and replaces its document
in place — no hard deletes. An import of the current vault yields ~326
Markdown documents (140 existing + 160 journal + 17 desks + 4 desk-surfaced + 5
evaluations). Embeddings use a local 384-d `all-MiniLM-L6-v2` when available,
otherwise a deterministic hashed-embedding fallback (`KG_EMBED_BACKEND=hash`).

## Mnemopi import (phase 3)

```sh
uv run python -m kb.kg mnemopi-import --dry-run
uv run python -m kb.kg mnemopi-import \
  --export ~/Backups/kg-migration/mnemopi-source-rows.jsonl \
  --report ~/Backups/kg-migration/mnemopi-import-report.json
```

Reads `~/.config/omp/agent/memories/mnemopi` (root `mnemopi.db` + `banks/*/mnemopi.db`)
strictly read-only. All source rows are exported to JSONL (with SHA-256 in the
report) before mapping. Every imported row is `private` (never `public`);
sensitivity keywords and secret-looking strings are redacted and become
candidate review claims with `proposed_access='restricted'`. Exact normalized
text SHA-256 dedupe collapses duplicates while keeping a `source` row per
original row; pg_trgm near-duplicates (> 0.7) and candidate triples go to
`kg review`. Unresolvable edges/annotations are listed in the report's
`quarantined` section. `memory_embeddings` are dropped (the kg backend
re-embeds chunks/episodes) and operational logs/meta are export-only. Re-runs
are no-ops keyed by `(source uri, row sha256)`.

## Write verbs (CLI + MCP)

All writes carry provenance (a `source` row), nullable `valid_from`/`valid_to`,
mandatory access (default `private`) and confidence; supersession/invalidation
update rows, never delete.

```sh
S=public,private,restricted
# episode (session/work summary)
uv run python -m kb.kg remember "Reviewed schema migration" --desk kb --session-key s1
# claim (object and/or value)
uv run python -m kb.kg --scope $S assert "Alice" has_title --value '{"value":"Staff Engineer"}' \
  --confidence 0.9
uv run python -m kb.kg assert "Alice" has_title --value '{"value":"Principal Engineer"}' --supersede
# entity-to-entity edge (resolves aliases before creating entities)
uv run python -m kb.kg link "Alice" works_on "KB Tool" --object-kind Project
# provenance chain for a claim id or entity
uv run python -m kb.kg --scope $S explain <claim-id>
# review queue: candidate/low-confidence claims, open conflicts, dangling aliases
uv run python -m kb.kg --scope $S review
# tombstone a claim without deleting
uv run python -m kb.kg --scope $S invalidate <claim-id> --reason "wrong"
```

MCP tools: the original five read-only tools `kg_resolve`, `kg_facts`,
`kg_traverse`, `kg_search`, `kg_context`, plus phase-1 writes `kg_remember`,
`kg_assert`, `kg_link`, `kg_explain`, `kg_review` and `kg_invalidate`.

```sh
KG_SCOPES=public,private,restricted uv run python -m kb.kg mcp
```

Speaks newline-delimited JSON-RPC 2.0 on stdin/stdout (no extra dependency).
Example client config:

```json
{
  "command": "uv",
  "args": ["run", "kb-kg", "mcp"],
  "env": {"KG_SCOPES": "public,private"}
}
```

## Two-way sync worker + conflict queue

`kg sync` runs one vault <-> DB pass (`--vault PATH`; use a scratch copy in
tests) under the Postgres advisory lock `kg_sync`. `--allow-live` is required
to point it at the live vault; tests never do. On the live vault the worker is
run as a long-lived polling process (`--watch --allow-live`), persisted by the
`kg-sync` LaunchAgent in dotfiles (`dot_config/launchd-yaml/agents.yaml.tmpl`).

- File -> DB: hash the file; skip when equal to `sync_state.file_sha`; parse and
  apply in one transaction; snapshot `db_frontmatter`.
- DB -> File: render deterministically per note type; write atomically (temp +
  rename) only when the rendered hash differs from `db_sha`, re-checking the
  file hash before rename. The renderer preserves key order, unknown/custom
  keys and the entire body verbatim; it touches only managed keys (`type,
  aliases, status, email, slack, github, title, team, product, projects,
  last_updated, access`) and only when the DB value changed.
- Both changed: body file-wins; structured keys field-wise 3-way merge against
  `db_frontmatter` (DB wins only for keys DB changed); same key changed on both
  sides → conflict copy under `<vault>/conflicts/<rel>.<UTC>.md` (outside indexed
  dirs), `sync_conflict` row and candidate review claim; live file untouched.
- Deletions: tombstone the document + invalidate file-sourced claims; no hard
  deletes.

```sh
# test against a scratch copy only
uv run python -m kb.kg sync --vault /tmp/kb-copy --once
```

## Dual-read diff

`kg dualcheck` compares the legacy `VaultIndex`/markdown (`people`, `projects`,
`products`, `journal`, action items + every managed note body hash) against the
kg-backed adapters and prints differences:

```sh
uv run python -m kb.kg dualcheck --vault ~/.local/share/kb
```

It ignores churn/conflict copies. After a full import of the current vault the
diff count is 0.

## CLI (`kg` / `kb-kg` / `python -m kb.kg`)

```sh
S=public,private,restricted
uv run python -m kb.kg --scope $S resolve "0DIN Platform"
uv run python -m kb.kg --scope $S traverse "0DIN Platform" --pattern owns --direction in --depth 1
uv run python -m kb.kg --scope $S facts "agent-of-empires#8694" --predicate reviewed --history
uv run python -m kb.kg --scope $S facts "agent-of-empires/agent-of-empires#8694" --predicate reviewed --as-of 2027-01-01T02:00:00Z
uv run python -m kb.kg --scope $S traverse athal7 --pattern requested_review --direction in --depth 1
uv run python -m kb.kg --scope $S search "Odin auth OIDC SAML"
uv run python -m kb.kg --scope $S context "context pack for reviewing odin#1627" --max-tokens 1200
```

`traverse` uses a recursive CTE over `claim` (depth 1–3, cycle-guarded).
`search` combines `tsvector` rank with pgvector cosine distance and returns
provenance links. `context` resolves PR/entity anchors, gathers current facts,
review history from work items, decisions, hybrid prose chunks and neighbors
inside a token budget; every line carries access, confidence and source URI.

## kb CLI adapter shims (default ON in phase 2)

`src/kb/kg/adapters.py` implements kg-backed replacements for the old kb
queries (`people/projects/products/journal` list/show, action items) with the
same JSON shapes, plus DB-first write shims (`journal_append_db`,
`action_item_set_status_db`) wired into `kb journal append` and `kb
action-items` status updates. `KB_KG_ADAPTER=1` is the default; set
`KB_KG_ADAPTER=0` or `KB_LEGACY_INDEX=1` to fall back to `VaultIndex` during
the soak. If the kg database is unreachable the CLI also falls back to
`VaultIndex` automatically. DB-first journal documents are projected to
Markdown by the sync worker on its next pass.

## Tests

`uv run pytest tests/unit/test_kg.py tests/unit/test_kg_phase1.py -q` runs pure
tests everywhere and DB-dependent tests only when local Postgres is reachable
(each creates/drops its own scratch database; sync tests use a scratch vault
copy). `test_kg.py` acceptance tests check the local `knowledge` database and
skip when it is not reachable or not imported. Run `import` first.
