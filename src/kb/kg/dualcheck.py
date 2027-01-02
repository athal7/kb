"""Dual-read diff: old VaultIndex/markdown vs the kg-backed adapters.

Compares the list/detail queries the kb CLI uses (people, projects, products,
journal, action items) plus every managed vault note's body hash. Conflict
copies and machine-local churn are excluded on both sides via ``vaultfs``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg

from kb.core.actionitems import load_action_items
from kb.core.frontmatter import split as split_frontmatter
from kb.core.index import VaultIndex

from . import adapters
from .importer import sha256_text
from .vaultfs import conflict_copy_base, is_ignored_rel, iter_managed_markdown


def _display(entity: Any) -> str:
    for section in entity.sections:
        if section.level == 1 and section.heading:
            return section.heading
    return Path(entity.file).stem


def _person_dict(person: Any) -> dict[str, Any]:
    return {
        "name": _display(person),
        "title": person.title,
        "team": person.team,
        "email": person.email,
        "slack_id": person.slack_id,
        "github": person.github,
        "aliases": person.aliases,
    }


def _project_dict(project: Any) -> dict[str, Any]:
    return {
        "name": _display(project),
        "status": project.status,
        "product": project.product_link.raw_text if project.product_link else None,
        "github": project.github,
        "linear": project.linear,
        "aliases": project.aliases,
        "people": [link.raw_text for link in project.people_links],
    }


def _product_dict(product: Any) -> dict[str, Any]:
    return {
        "name": _display(product),
        "status": product.status,
        "repos": product.repos,
        "linear": product.linear_label,
        "aliases": product.aliases,
    }


def _skip(root: Path, file: str) -> bool:
    if is_ignored_rel(file):
        return True
    return conflict_copy_base(root / file, root) is not None


def _diff_named(
    diffs: list[dict[str, Any]],
    kind: str,
    old_list: list[dict[str, Any]],
    new_list: list[dict[str, Any]],
) -> None:
    old_map = {item["name"]: item for item in old_list}
    new_map = {item["name"]: item for item in new_list}
    for name in sorted(set(old_map) | set(new_map)):
        if name not in new_map:
            diffs.append(
                {"kind": kind, "name": name, "issue": "missing_in_kg", "vault": old_map[name]}
            )
        elif name not in old_map:
            diffs.append(
                {"kind": kind, "name": name, "issue": "extra_in_kg", "kg": new_map[name]}
            )
        else:
            old_item, new_item = old_map[name], new_map[name]
            for field in sorted(set(old_item) | set(new_item)):
                if old_item.get(field) != new_item.get(field):
                    diffs.append(
                        {
                            "kind": kind,
                            "name": name,
                            "issue": "field_diff",
                            "field": field,
                            "vault": old_item.get(field),
                            "kg": new_item.get(field),
                        }
                    )
    old_order = [item["name"] for item in old_list]
    new_order = [item["name"] for item in new_list]
    if old_order != new_order and set(old_order) == set(new_order):
        diffs.append({"kind": kind, "issue": "order_diff", "vault": old_order, "kg": new_order})


def _action_item_dict(item: Any) -> dict[str, Any]:
    status = "todo"
    if item.checked:
        status = "completed"
    elif item.in_progress:
        status = "in_progress"
    return {
        "line_no": item.line_no,
        "source_group": item.source_group,
        "status": status,
        "text": item.text,
    }


def dualcheck(
    conn: psycopg.Connection,
    vault_root: str | Path,
    scopes: set[str] | None = None,
) -> dict[str, Any]:
    root = Path(vault_root)
    scope_set = scopes or set(adapters.ALL_SCOPES)
    index = VaultIndex.build(root)
    diffs: list[dict[str, Any]] = []

    old_people = [
        _person_dict(p) for p in index.all_people() if not _skip(root, p.file)
    ]
    old_projects = [
        _project_dict(p) for p in index.all_projects() if not _skip(root, p.file)
    ]
    old_products = [
        _product_dict(p) for p in index.all_products() if not _skip(root, p.file)
    ]
    new_people = adapters.people_list(conn, scope_set)
    new_projects = adapters.projects_list(conn, scope_set)
    new_products = adapters.products_list(conn, scope_set)
    _diff_named(diffs, "people", old_people, new_people)
    _diff_named(diffs, "projects", old_projects, new_projects)
    _diff_named(diffs, "products", old_products, new_products)

    old_journal = [
        entry for entry in index.journal_entries() if not _skip(root, entry.file)
    ]
    old_journal_list = [{"date": e.date, "file": e.file} for e in old_journal]
    new_journal_list = adapters.journal_list(conn, scope_set)
    diff_journal_lists(
        diffs,
        "journal_list",
        old_journal_list,
        new_journal_list,
        key="date",
    )
    for entry in old_journal:
        old_detail = {
            "date": entry.date,
            "file": entry.file,
            "sections": [
                {"heading": s.heading, "level": s.level, "lines": list(s.lines)}
                for s in entry.sections
            ],
        }
        new_detail = adapters.journal_show(conn, entry.date, scope_set)
        if new_detail is None:
            diffs.append(
                {"kind": "journal_show", "date": entry.date, "issue": "missing_in_kg"}
            )
        elif old_detail != new_detail:
            diffs.append(
                {
                    "kind": "journal_show",
                    "date": entry.date,
                    "issue": "detail_diff",
                    "vault": old_detail,
                    "kg": new_detail,
                }
            )

    old_ai = [
        _action_item_dict(item) for item in load_action_items(root)
    ]
    new_ai = adapters.action_items(conn, scope_set, include_completed=True)
    if old_ai != new_ai:
        diffs.append({"kind": "action_items", "issue": "diff", "vault": old_ai, "kg": new_ai})

    # Body hashes and document presence for every managed vault note.
    managed_files = iter_managed_markdown(root)
    managed_rels = {path.relative_to(root).as_posix() for path in managed_files}
    for path in managed_files:
        rel = path.relative_to(root).as_posix()
        raw = path.read_text(encoding="utf-8", errors="replace")
        body = split_frontmatter(raw).body
        expected = sha256_text(body)
        row = conn.execute(
            """
            select body, access from document
            where path = %s and invalidated_at is null
            """,
            (f"vault://{rel}",),
        ).fetchone()
        if not row:
            diffs.append({"kind": "vault_document", "path": rel, "issue": "missing_in_kg"})
            continue
        if row["access"] not in scope_set:
            diffs.append(
                {
                    "kind": "vault_document",
                    "path": rel,
                    "issue": "access_outside_scope",
                    "access": row["access"],
                }
            )
        if sha256_text(str(row["body"])) != expected:
            diffs.append({"kind": "vault_document", "path": rel, "issue": "body_hash_diff"})
    extra_rows = conn.execute(
        """
        select path from document
        where path like 'vault://%%' and invalidated_at is null
        order by path
        """
    ).fetchall()
    for row in extra_rows:
        rel = str(row["path"]).removeprefix("vault://")
        if rel == "action-items.md":
            if not (root / "action-items.md").is_file():
                diffs.append({"kind": "vault_document", "path": rel, "issue": "extra_in_kg"})
            continue
        if rel not in managed_rels:
            diffs.append({"kind": "vault_document", "path": rel, "issue": "extra_in_kg"})

    vault_docs = conn.execute(
        "select count(*) as n from document where path like 'vault://%%' and invalidated_at is null"
    ).fetchone()["n"]
    return {
        "ok": not diffs,
        "diff_count": len(diffs),
        "diffs": diffs,
        "scopes": sorted(scope_set),
        "counts": {
            "people": len(old_people),
            "projects": len(old_projects),
            "products": len(old_products),
            "journal": len(old_journal),
            "action_items": len(old_ai),
            "vault_files": len(managed_files),
            "vault_documents": int(vault_docs),
        },
    }


def diff_journal_lists(
    diffs: list[dict[str, Any]],
    kind: str,
    old_list: list[dict[str, Any]],
    new_list: list[dict[str, Any]],
    *,
    key: str,
) -> None:
    old_entries = {item[key]: item for item in old_list}
    new_entries = {item[key]: item for item in new_list}
    for value in sorted(set(old_entries) | set(new_entries)):
        if value not in new_entries:
            diffs.append({"kind": kind, "date": value, "issue": "missing_in_kg"})
        elif value not in old_entries:
            diffs.append({"kind": kind, "date": value, "issue": "extra_in_kg"})
        elif old_entries[value] != new_entries[value]:
            diffs.append(
                {
                    "kind": kind,
                    "date": value,
                    "issue": "diff",
                    "vault": old_entries[value],
                    "kg": new_entries[value],
                }
            )


__all__ = ["dualcheck", "diff_journal_lists"]
