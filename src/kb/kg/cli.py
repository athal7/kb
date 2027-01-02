"""`kg` CLI: read queries, write verbs, import, sync and dual-read checks."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import click

from . import queries, writes
from .embed import active_backend
from .importer import Importer
from .schema import DEFAULT_DB, apply_schema, connect, ensure_database


def _dsn(ctx: click.Context) -> str | None:
    return (ctx.obj or {}).get("dsn")


def _scopes(ctx: click.Context, scope: str | None) -> set[str]:
    server_scopes = (ctx.obj or {}).get("scopes")
    if server_scopes is None:
        server_scopes = queries.parse_scopes(os.environ.get("KG_SCOPES"))
    if scope is None:
        return set(server_scopes)
    try:
        return queries.narrow_scopes(scope, server_scopes)
    except (PermissionError, ValueError) as exc:
        raise click.BadParameter(str(exc), param_hint="--scope") from exc


def _emit(data: Any) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


@click.group()
@click.option("--dsn", default=None, help="Postgres DSN (default: dbname=knowledge).")
@click.option(
    "--scope",
    "scope",
    default=None,
    help=(
        "Allowed access labels, comma-separated (public,private,restricted). "
        "Default: KG_SCOPES or public."
    ),
)
@click.pass_context
def cli(ctx: click.Context, dsn: str | None, scope: str | None) -> None:
    """Knowledge graph CLI: resolve, facts, traverse, search, context, import."""
    try:
        server_scopes = queries.parse_scopes(os.environ.get("KG_SCOPES"))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if scope is not None:
        try:
            requested = queries.parse_scopes(scope)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--scope") from exc
        # CLI caller may choose any valid access set explicitly; env KG_SCOPES
        # caps the MCP server, not the human CLI.
        server_scopes = requested
    ctx.ensure_object(dict)
    ctx.obj["dsn"] = dsn
    ctx.obj["scopes"] = server_scopes


@cli.command("init")
@click.option("--dbname", default=DEFAULT_DB, show_default=True)
@click.pass_context
def init_cmd(ctx: click.Context, dbname: str) -> None:
    """Create the database and schema."""
    ensure_database(_dsn(ctx), dbname=dbname)
    with connect(_dsn(ctx)) as conn:
        apply_schema(conn)
    _emit({"ok": True, "database": dbname})


@cli.command("import")
@click.option("--vault", default=None, help="Vault root (default: KB_ROOT or ~/.local/share/kb).")
@click.option("--desks", default=None, help="Desk stores root (default: KG_DESKS_ROOT).")
@click.option("--force", is_flag=True, help="Re-import files even when their hash is unchanged.")
@click.option("--scope", "scope", default=None, help="(ignored; import classifies access per row)")
@click.pass_context
def import_cmd(
    ctx: click.Context, vault: str | None, desks: str | None, force: bool, scope: str | None
) -> None:
    """Read-only import of vault notes, desk stores and the PR cache."""
    del scope
    with connect(_dsn(ctx)) as conn:
        apply_schema(conn)
        importer = Importer(conn, vault_root=vault, desks_root=desks, force=force)
        stats = importer.run()
    _emit({"ok": True, "stats": stats})


@cli.command("mnemopi-import")
@click.option(
    "--source-root",
    default=None,
    help="Mnemopi root dir (default: KG_MNEMOPI_ROOT or ~/.config/omp/agent/memories/mnemopi).",
)
@click.option(
    "--export",
    "export_path",
    default=None,
    help="Write a JSONL export of all source rows to this path before importing.",
)
@click.option("--report", "report_path", default=None, help="Write the JSON report to this path.")
@click.option("--dry-run", is_flag=True, help="Run in a transaction and roll back all DB writes.")
@click.pass_context
def mnemopi_import_cmd(
    ctx: click.Context,
    source_root: str | None,
    export_path: str | None,
    report_path: str | None,
    dry_run: bool,
) -> None:
    """Read-only Mnemopi SQLite -> kg import (private access, dedupe, review queue)."""
    from .mnemopi_import import run_mnemopi_import

    with connect(_dsn(ctx)) as conn:
        report = run_mnemopi_import(
            conn,
            source_root=source_root,
            dry_run=dry_run,
            export_path=export_path,
        )
    if report_path:
        target = Path(report_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    _emit(report)


@cli.command("status")
@click.pass_context
def status_cmd(ctx: click.Context) -> None:
    """Show row counts visible to the current scope."""
    with connect(_dsn(ctx)) as conn:
        data = queries.graph_counts(conn, _scopes(ctx, None))
    data["embed_backend"] = active_backend()
    _emit(data)


@cli.command("resolve")
@click.argument("query")
@click.option("--kind", "kinds", multiple=True, help="Filter entity kind (repeatable).")
@click.option("--limit", default=10, show_default=True)
@click.pass_context
def resolve_cmd(ctx: click.Context, query: str, kinds: tuple[str, ...], limit: int) -> None:
    """Resolve entity candidates by name, alias or ID."""
    with connect(_dsn(ctx)) as conn:
        data = queries.resolve(
            conn, query, _scopes(ctx, None), kinds=list(kinds) or None, limit=limit
        )
    _emit(data)


@cli.command("facts")
@click.argument("entity")
@click.option("--predicate", default=None)
@click.option("--as-of", "as_of", default=None)
@click.option("--history", is_flag=True)
@click.option("--limit", default=100, show_default=True)
@click.pass_context
def facts_cmd(
    ctx: click.Context,
    entity: str,
    predicate: str | None,
    as_of: str | None,
    history: bool,
    limit: int,
) -> None:
    """Current or historical claims for an entity."""
    with connect(_dsn(ctx)) as conn:
        data = queries.facts(
            conn,
            entity,
            _scopes(ctx, None),
            predicate=predicate,
            as_of=as_of,
            include_history=history,
            limit=limit,
        )
    _emit(data)


@cli.command("traverse")
@click.argument("start")
@click.option("--pattern", default=None, help="Predicate(s), e.g. 'part_of>owns' or 'about'.")
@click.option("--direction", type=click.Choice(["in", "out", "both"]), default="both")
@click.option("--depth", default=2, show_default=True, type=click.IntRange(1, 3))
@click.option("--as-of", "as_of", default=None)
@click.option("--limit", default=200, show_default=True)
@click.pass_context
def traverse_cmd(
    ctx: click.Context,
    start: str,
    pattern: str | None,
    direction: str,
    depth: int,
    as_of: str | None,
    limit: int,
) -> None:
    """Recursive-CTE traversal over claims."""
    with connect(_dsn(ctx)) as conn:
        data = queries.traverse(
            conn,
            start,
            _scopes(ctx, None),
            pattern=pattern,
            direction=direction,
            depth=depth,
            as_of=as_of,
            limit=limit,
        )
    _emit(data)


@cli.command("search")
@click.argument("query")
@click.option("--kind", "kinds", multiple=True, help="Document type filter (repeatable).")
@click.option("--limit", default=10, show_default=True)
@click.pass_context
def search_cmd(ctx: click.Context, query: str, kinds: tuple[str, ...], limit: int) -> None:
    """Hybrid tsvector + pgvector search (access-filtered)."""
    with connect(_dsn(ctx)) as conn:
        data = queries.search(
            conn, query, _scopes(ctx, None), kinds=list(kinds) or None, limit=limit
        )
    _emit(data)


@cli.command("context")
@click.argument("task")
@click.option("--anchor", "anchors", multiple=True, help="Extra anchor entity or PR ref.")
@click.option("--max-tokens", default=1200, show_default=True, type=click.IntRange(200, 8000))
@click.pass_context
def context_cmd(
    ctx: click.Context, task: str, anchors: tuple[str, ...], max_tokens: int
) -> None:
    """Assemble a token-bounded context pack for a task."""
    with connect(_dsn(ctx)) as conn:
        data = queries.context(
            conn,
            task,
            _scopes(ctx, None),
            anchors=list(anchors),
            max_tokens=max_tokens,
        )
    _emit(data)


@cli.command("remember")
@click.argument("summary")
@click.option("--session-key", default=None)
@click.option("--desk", default=None)
@click.option("--episode-scope", "episode_scope", default=None)
@click.option("--at", default=None, help="ISO timestamp (default: now/null).")
@click.option("--access", default="private", show_default=True)
@click.option("--confidence", default=0.7, type=float, show_default=True)
@click.option("--source-uri", default=None)
@click.option("--metadata", default=None, help="JSON object stored in the source locator.")
@click.pass_context
def remember_cmd(
    ctx: click.Context,
    summary: str,
    session_key: str | None,
    desk: str | None,
    episode_scope: str | None,
    at: str | None,
    access: str,
    confidence: float,
    source_uri: str | None,
    metadata: str | None,
) -> None:
    """Append an episode (session/work summary) with provenance."""
    meta = None
    if metadata:
        try:
            meta = json.loads(metadata)
        except json.JSONDecodeError as exc:
            raise click.BadParameter(f"invalid JSON: {exc}", param_hint="--metadata") from exc
    with connect(_dsn(ctx)) as conn:
        apply_schema(conn)
        data = writes.remember(
            conn,
            summary,
            session_key=session_key,
            desk=desk,
            scope=episode_scope,
            at=at,
            access=access,
            confidence=confidence,
            source_uri=source_uri,
            metadata=meta,
            asserted_by="human:cli",
        )
        conn.commit()
    _emit(data)


@cli.command("assert")
@click.argument("subject")
@click.argument("predicate")
@click.argument("obj", required=False, metavar="[OBJECT]")
@click.option("--value", default=None, help="Scalar/JSON value (parsed as JSON when possible).")
@click.option("--statement", default=None)
@click.option("--access", default="private", show_default=True)
@click.option("--confidence", default=0.8, type=float, show_default=True)
@click.option("--source-uri", default=None)
@click.option("--quote", default=None)
@click.option("--valid-from", "valid_from", default=None)
@click.option("--valid-to", "valid_to", default=None)
@click.option("--asserted-by", "asserted_by", default="human:cli", show_default=True)
@click.option("--status", default="active", show_default=True)
@click.option("--supersedes", default=None, help="Claim id to supersede.")
@click.option("--supersede", is_flag=True, help="Close prior active claims for subject+predicate.")
@click.option("--subject-kind", default=None)
@click.option("--object-kind", default=None)
@click.pass_context
def assert_cmd(
    ctx: click.Context,
    subject: str,
    predicate: str,
    obj: str | None,
    value: str | None,
    statement: str | None,
    access: str,
    confidence: float,
    source_uri: str | None,
    quote: str | None,
    valid_from: str | None,
    valid_to: str | None,
    asserted_by: str,
    status: str,
    supersedes: str | None,
    supersede: bool,
    subject_kind: str | None,
    object_kind: str | None,
) -> None:
    """Assert a claim with provenance, dedupe and optional supersession."""
    parsed_value: Any = value
    if value is not None:
        try:
            parsed_value = json.loads(value)
        except json.JSONDecodeError:
            parsed_value = value
    with connect(_dsn(ctx)) as conn:
        apply_schema(conn)
        data = writes.assert_claim(
            conn,
            subject,
            predicate,
            obj=obj,
            value=parsed_value,
            statement=statement,
            access=access,
            confidence=confidence,
            source_uri=source_uri,
            quote=quote,
            valid_from=valid_from,
            valid_to=valid_to,
            asserted_by=asserted_by,
            status=status,
            supersedes=supersedes,
            supersede=supersede,
            subject_kind=subject_kind,
            object_kind=object_kind,
        )
        conn.commit()
    _emit(data)


@cli.command("link")
@click.argument("subject")
@click.argument("predicate")
@click.argument("obj")
@click.option("--access", default="private", show_default=True)
@click.option("--confidence", default=0.85, type=float, show_default=True)
@click.option("--statement", default=None)
@click.option("--source-uri", default=None)
@click.option("--quote", default=None)
@click.option("--valid-from", "valid_from", default=None)
@click.option("--valid-to", "valid_to", default=None)
@click.option("--asserted-by", "asserted_by", default="human:cli", show_default=True)
@click.option("--status", default="active", show_default=True)
@click.option("--supersedes", default=None)
@click.option("--supersede", is_flag=True)
@click.option("--subject-kind", default=None)
@click.option("--object-kind", default=None)
@click.pass_context
def link_cmd(
    ctx: click.Context,
    subject: str,
    predicate: str,
    obj: str,
    access: str,
    confidence: float,
    statement: str | None,
    source_uri: str | None,
    quote: str | None,
    valid_from: str | None,
    valid_to: str | None,
    asserted_by: str,
    status: str,
    supersedes: str | None,
    supersede: bool,
    subject_kind: str | None,
    object_kind: str | None,
) -> None:
    """Assert an entity-to-entity edge (resolves aliases before creating entities)."""
    with connect(_dsn(ctx)) as conn:
        apply_schema(conn)
        data = writes.link(
            conn,
            subject,
            predicate,
            obj,
            access=access,
            confidence=confidence,
            statement=statement,
            source_uri=source_uri,
            quote=quote,
            valid_from=valid_from,
            valid_to=valid_to,
            asserted_by=asserted_by,
            status=status,
            supersedes=supersedes,
            supersede=supersede,
            subject_kind=subject_kind,
            object_kind=object_kind,
        )
        conn.commit()
    _emit(data)


@cli.command("explain")
@click.argument("claim")
@click.option("--predicate", default=None)
@click.pass_context
def explain_cmd(ctx: click.Context, claim: str, predicate: str | None) -> None:
    """Explain provenance for a claim id or an entity (access-filtered)."""
    with connect(_dsn(ctx)) as conn:
        try:
            data = writes.explain(conn, claim, _scopes(ctx, None), predicate=predicate)
        except PermissionError as exc:
            raise click.ClickException(str(exc)) from exc
    _emit(data)


@cli.command("review")
@click.option("--limit", default=50, show_default=True)
@click.option("--confidence-threshold", default=0.55, type=float, show_default=True)
@click.option("--no-dangling", is_flag=True)
@click.pass_context
def review_cmd(
    ctx: click.Context, limit: int, confidence_threshold: float, no_dangling: bool
) -> None:
    """Review queue: candidate/low-confidence claims, open conflicts, dangling aliases."""
    with connect(_dsn(ctx)) as conn:
        data = writes.review(
            conn,
            _scopes(ctx, None),
            limit=limit,
            confidence_threshold=confidence_threshold,
            include_dangling=not no_dangling,
        )
    _emit(data)


@cli.command("invalidate")
@click.argument("claim_id")
@click.option("--reason", default=None)
@click.pass_context
def invalidate_cmd(ctx: click.Context, claim_id: str, reason: str | None) -> None:
    """Tombstone a claim without deleting it."""
    with connect(_dsn(ctx)) as conn:
        try:
            data = writes.invalidate_claim(
                conn, claim_id, reason=reason, scopes=_scopes(ctx, None)
            )
        except (PermissionError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    _emit(data)


@cli.command("sync")
@click.option("--vault", default=None, help="Vault root (use a scratch copy in phase 1).")
@click.option("--watch", is_flag=True, help="Keep polling instead of one pass.")
@click.option("--interval", default=2.0, type=float, show_default=True)
@click.option("--allow-live", is_flag=True, help="Explicitly allow syncing the live vault.")
@click.pass_context
def sync_cmd(
    ctx: click.Context, vault: str | None, watch: bool, interval: float, allow_live: bool
) -> None:
    """Run one vault <-> DB sync pass (single-writer advisory lock)."""
    from .schema import apply_schema
    from .sync import run_worker

    root = vault or os.environ.get(
        "KB_ROOT", str(Path.home() / ".local/share/kb")
    )
    with connect(_dsn(ctx)) as conn:
        apply_schema(conn)
    try:
        data = run_worker(
            dsn=_dsn(ctx),
            vault_root=root,
            once=not watch,
            interval=interval,
            allow_live=allow_live,
        )
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit(data)


@cli.command("dualcheck")
@click.option("--vault", default=None, help="Vault root (default: KB_ROOT).")
@click.option("--allow-diffs", is_flag=True, help="Exit 0 even when differences exist.")
@click.pass_context
def dualcheck_cmd(ctx: click.Context, vault: str | None, allow_diffs: bool) -> None:
    """Diff vault list/detail queries against the kg-backed adapters."""
    from .dualcheck import dualcheck

    root = vault or os.environ.get(
        "KB_ROOT", str(Path.home() / ".local/share/kb")
    )
    with connect(_dsn(ctx)) as conn:
        report = dualcheck(conn, root)
    _emit(report)
    if report["diff_count"] and not allow_diffs:
        ctx.exit(1)


@cli.command("mcp")
@click.pass_context
def mcp_cmd(ctx: click.Context) -> None:
    """Run the thin kg MCP server on stdin/stdout (newline-delimited JSON-RPC)."""
    from .mcp import serve

    serve(dsn=_dsn(ctx), scopes=ctx.obj["scopes"])


def main() -> None:
    cli(prog_name="kg")


if __name__ == "__main__":
    sys.exit(main())
