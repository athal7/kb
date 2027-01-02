"""Vault filesystem policy shared by import, sync and dual-read.

- Only Markdown under the managed note directories is indexed.
- Machine-local churn (``.obsidian/workspace*``, ``kb.db``, locks, ``.DS_Store``,
  archived ``.cq-*`` artifacts, hidden files) is excluded from indexing.
- iCloud conflict copies (``note 2.md``, ``note (conflicted copy).md``,
  ``note (1).md``) are not new notes; the sync worker records them in the
  conflict queue instead of importing them.

The live vault is expected to live in iCloud Drive with
``~/.local/share/kb`` as a symlink, so nothing here assumes the vault path is a
real directory and Postgres remains the local-only store of record.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

MANAGED_DIRS = (
    "people",
    "projects",
    "products",
    "decisions",
    "evaluations",
    "journal",
    "desks",
    "desk-surfaced",
)

IGNORED_NAMES = {".DS_Store", "kb.db", "Thumbs.db", ".lock"}
IGNORED_SUFFIXES = (".lock", ".tmp", ".swp", "~")
IGNORED_DIRS = {"conflicts", ".obsidian", ".trash", ".git", "__pycache__"}
ARCHIVE_PREFIXES = (".cq-", "cq-", "private-cq", ".kb-")

_CONFLICT_COPY_RE = re.compile(r"\s*\(\s*conflicted copy[^)]*\)\s*$", re.I)
_CONFLICT_PAREN_RE = re.compile(r"\s*\(\d+\)\s*$")
_CONFLICT_NUMBERED_RE = re.compile(r"^(?P<base>.+?)\s+\d+$")


def is_ignored_rel(rel: str) -> bool:
    """True when a vault-relative path is machine-local churn or archived state."""
    parts = PurePosixPath(rel).parts
    if not parts:
        return True
    for part in parts:
        if part in IGNORED_DIRS:
            return True
        if part.startswith("."):
            return True
    name = parts[-1]
    if name in IGNORED_NAMES:
        return True
    if name.endswith(IGNORED_SUFFIXES):
        return True
    # Archived CQ/kb state files ride in the vault root; never hide Markdown notes.
    if name.startswith(ARCHIVE_PREFIXES) and not name.endswith(".md"):
        return True
    return False


def _strip_conflict_suffix(stem: str) -> str | None:
    for regex in (_CONFLICT_COPY_RE, _CONFLICT_PAREN_RE):
        if regex.search(stem):
            base = regex.sub("", stem).strip()
            if base:
                return base
    return None


def conflict_copy_base(path: Path, vault_root: Path) -> str | None:
    """Return the base vault-relative path if ``path`` is an iCloud conflict copy.

    ``note 2.md`` only counts when ``note.md`` exists alongside it; bracketed
    markers like ``note (conflicted copy).md`` or ``note (1).md`` are always
    conflict copies.
    """
    try:
        rel = path.relative_to(vault_root).as_posix()
    except ValueError:
        return None
    if is_ignored_rel(rel):
        return None
    stem = path.stem
    base_stem = _strip_conflict_suffix(stem)
    if base_stem:
        candidate = path.with_name(base_stem + path.suffix)
        return candidate.relative_to(vault_root).as_posix()
    m = _CONFLICT_NUMBERED_RE.match(stem)
    if m:
        candidate = path.with_name(m.group("base").strip() + path.suffix)
        if candidate.exists():
            return candidate.relative_to(vault_root).as_posix()
    return None


def iter_managed_markdown(vault_root: Path) -> list[Path]:
    """All Markdown files under managed dirs, minus ignored paths and conflict copies."""
    root = Path(vault_root)
    files: list[Path] = []
    for subdir in MANAGED_DIRS:
        folder = root / subdir
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.md")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if is_ignored_rel(rel):
                continue
            if conflict_copy_base(path, root) is not None:
                continue
            files.append(path)
    return files


def is_indexable_markdown(path: Path, vault_root: Path) -> bool:
    try:
        rel = path.relative_to(vault_root).as_posix()
    except ValueError:
        return False
    if not rel.endswith(".md"):
        return False
    if is_ignored_rel(rel):
        return False
    return conflict_copy_base(path, vault_root) is None
