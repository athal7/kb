"""Postgres schema for the knowledge-graph prototype.

One database (``knowledge``) holds sources, entities, bitemporal claims,
prose documents/chunks, mentions and episodes. Every row carries an ``access``
classification (public | private | restricted); query code filters on it.
"""

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row

DEFAULT_DB = "knowledge"
ACCESS_LEVELS = ("public", "private", "restricted")
VALID_KINDS = (
    "Person",
    "Org",
    "Team",
    "Project",
    "Product",
    "Repo",
    "System",
    "WorkItem",
    "Session",
    "Decision",
    "Document",
    "Topic",
    "Source",
    "ActionItem",
)

SCHEMA_VERSION = 2

SCHEMA_SQL = """
create extension if not exists vector;
create extension if not exists pg_trgm;
create extension if not exists btree_gin;

create table if not exists schema_version (
  version int primary key,
  applied_at timestamptz not null default now()
);
insert into schema_version (version) values (2) on conflict (version) do nothing;

create table if not exists ingest_file (
  file_uri text primary key,
  sha256 text not null,
  imported_at timestamptz not null default now()
);

create table if not exists source (
  id uuid primary key,
  kind text not null,
  uri text not null,
  file_uri text not null default '',
  locator jsonb not null default '{}',
  sha256 text not null,
  access text not null check (access in ('public','private','restricted')),
  retrieved_at timestamptz not null default now(),
  unique (kind, uri, sha256)
);
create index if not exists source_file on source (file_uri);

create table if not exists entity (
  id uuid primary key,
  kind text not null,
  name text not null,
  aliases text[] not null default '{}',
  props jsonb not null default '{}',
  access text not null default 'private'
    check (access in ('public','private','restricted')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (kind, name)
);
create index if not exists entity_name_trgm on entity using gin (name gin_trgm_ops);
create index if not exists entity_aliases_gin on entity using gin (aliases);
create index if not exists entity_access on entity (access);

create table if not exists alias (
  alias_norm text not null,
  kind text not null default '',
  alias text not null,
  entity_id uuid references entity(id),
  source text not null default '',
  ord int not null default 0,
  status text not null default 'resolved'
    check (status in ('resolved','dangling','unmapped')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (alias_norm, kind, source)
);
create index if not exists alias_entity on alias (entity_id);
create index if not exists alias_status on alias (status);

create table if not exists claim (
  id uuid primary key,
  subject_id uuid not null references entity(id),
  predicate text not null,
  object_id uuid references entity(id),
  value jsonb,
  statement text not null,
  valid_from timestamptz,
  valid_to timestamptz,
  recorded_at timestamptz not null default now(),
  invalidated_at timestamptz,
  source_id uuid references source(id),
  quote text,
  confidence real not null default 0.5,
  asserted_by text not null,
  status text not null default 'active'
    check (status in ('active','candidate','rejected','superseded')),
  superseded_by uuid references claim(id),
  access text not null check (access in ('public','private','restricted'))
);
create index if not exists claim_subject_pred on claim (subject_id, predicate);
create index if not exists claim_object_pred on claim (object_id, predicate);
create index if not exists claim_access on claim (access);
create index if not exists claim_valid on claim (valid_from, valid_to);
create unique index if not exists claim_dedupe on claim (
  subject_id, predicate,
  coalesce(object_id, '00000000-0000-0000-0000-000000000000'::uuid),
  statement,
  coalesce(source_id, '00000000-0000-0000-0000-000000000000'::uuid)
);
create index if not exists claim_statement_tsv on claim
  using gin (to_tsvector('english', statement));

create table if not exists document (
  id uuid primary key,
  path text unique not null,
  type text not null,
  title text,
  body text not null,
  hash text not null,
  file_uri text not null default '',
  updated_at timestamptz not null default now(),
  invalidated_at timestamptz,
  access text not null check (access in ('public','private','restricted'))
);
alter table document add column if not exists invalidated_at timestamptz;
create index if not exists document_file on document (file_uri);
create index if not exists document_access on document (access);
create index if not exists document_type on document (type);

create table if not exists chunk (
  id uuid primary key,
  document_id uuid not null references document(id) on delete cascade,
  ord int not null,
  text text not null,
  tsv tsvector not null,
  embedding vector(384)
);
create index if not exists chunk_tsv on chunk using gin (tsv);
create index if not exists chunk_document on chunk (document_id);
create index if not exists chunk_embedding on chunk
  using hnsw (embedding vector_cosine_ops);

create table if not exists mention (
  document_id uuid not null references document(id) on delete cascade,
  entity_id uuid not null references entity(id),
  kind text not null default 'mentions',
  primary key (document_id, entity_id, kind)
);
create index if not exists mention_entity on mention (entity_id);

create table if not exists episode (
  id uuid primary key,
  session_key text,
  desk text,
  scope text,
  at timestamptz,
  summary text not null,
  embedding vector(384),
  source_id uuid references source(id),
  file_uri text not null default '',
  access text not null check (access in ('public','private','restricted'))
);
create index if not exists episode_file on episode (file_uri);
create index if not exists episode_at on episode (at desc);
create index if not exists episode_access on episode (access);

create table if not exists sync_state (
  file_uri text primary key,
  path text not null default '',
  file_sha text,
  db_sha text,
  db_frontmatter jsonb not null default '{}',
  db_frontmatter_text text not null default '',
  last_synced_at timestamptz not null default now(),
  state text not null default 'synced'
    check (state in ('synced','conflict','deleted')),
  updated_at timestamptz not null default now()
);
alter table sync_state add column if not exists db_frontmatter_text text not null default '';
create index if not exists sync_state_path on sync_state (path);

create table if not exists sync_conflict (
  id uuid primary key,
  file_uri text not null,
  path text not null,
  detected_at timestamptz not null default now(),
  file_sha text,
  db_sha text,
  base_sha text,
  file_frontmatter jsonb not null default '{}',
  db_frontmatter jsonb not null default '{}',
  base_frontmatter jsonb not null default '{}',
  conflict_keys text[] not null default '{}',
  conflict_path text,
  status text not null default 'open' check (status in ('open','resolved')),
  claim_id uuid references claim(id),
  resolved_at timestamptz,
  resolution text
);
create index if not exists sync_conflict_open on sync_conflict (status, path);

create or replace view current_claim as
  select * from claim
  where status = 'active' and valid_to is null and invalidated_at is null;
"""


def connect(dsn: str | None = None, *, dbname: str | None = None) -> psycopg.Connection:
    """Open a connection to the knowledge database (or another db for admin)."""
    if dsn is None:
        dsn = f"dbname={dbname or DEFAULT_DB}"
    elif dbname is not None:
        dsn = f"{dsn} dbname={dbname}"
    return psycopg.connect(dsn, autocommit=False, row_factory=dict_row)


def ensure_database(dsn: str | None = None, dbname: str = DEFAULT_DB) -> None:
    """Create the database if missing, then apply the schema."""
    admin_dsn = dsn or f"dbname={dbname}"
    try:
        with connect(admin_dsn) as conn:
            conn.execute("select 1")
    except psycopg.OperationalError:
        with psycopg.connect("dbname=postgres", autocommit=True) as admin:
            exists = admin.execute(
                "select 1 from pg_database where datname = %s", (dbname,)
            ).fetchone()
            if not exists:
                admin.execute(f'create database "{dbname}"')
    with connect(dsn, dbname=None) as conn:
        conn.execute(SCHEMA_SQL)
        conn.commit()


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA_SQL)
    conn.commit()
