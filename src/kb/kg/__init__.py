"""Postgres knowledge-graph prototype (read-only import + query surface).

See ``kg/README.md`` for usage. Desk stores and the vault remain sources of
truth; this package only reads them and indexes into the local ``knowledge``
database.
"""

from __future__ import annotations

from .queries import context, facts, parse_scopes, resolve, search, traverse
from .schema import ACCESS_LEVELS, DEFAULT_DB, connect, ensure_database

__all__ = [
    "ACCESS_LEVELS",
    "DEFAULT_DB",
    "connect",
    "context",
    "ensure_database",
    "facts",
    "parse_scopes",
    "resolve",
    "search",
    "traverse",
]
