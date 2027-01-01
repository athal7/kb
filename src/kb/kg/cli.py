"""`kg` CLI for the knowledge-graph prototype (read-only queries + import)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import click

from . import queries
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
