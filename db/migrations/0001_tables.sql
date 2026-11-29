-- Coffer's three tables (design.md §7). Run by the database's owner through migrate.py, never by the service's
-- login; db/grants.sql then gives the login what it may do.
--
-- It runs with the search_path pg_catalog, pg_temp, so every name in public is written in full and every other name
-- is the catalog's own: nothing another role put in public can be picked by an unqualified name here.
--
-- Paths are compared byte by byte (collation "C"): they are ASCII by the rules of §2, and this way a listing's order
-- and a prefix search do not depend on the database's locale.
-- The checks below are backstops: the service refuses a bad value before it gets here.

create table public.collections (
  path       text collate "C" primary key
             check (length(path) <= 200
                    and path ~ '^[a-z0-9][a-z0-9._-]{0,63}(/[a-z0-9][a-z0-9._-]{0,63})*$'),
  created_at timestamptz not null default now(),
  -- set while the collection is dropped (§4); the only column of this table the service may change
  dropped_at timestamptz
);

create table public.tokens (
  -- random, made by the service (no sequence): the handle a token is listed and revoked by
  id         text primary key check (id ~ '^[0-9a-f]{16}$'),
  -- SHA-256 of the secret; the secret itself is never stored
  token_hash bytea not null unique check (octet_length(token_hash) = 32),
  label      text not null check (length(label) between 1 and 200),
  scopes     text[] not null check (cardinality(scopes) >= 1 and array_position(scopes, null) is null),
  -- the token that minted this one; null for a token made on the server (the first admin token)
  minted_by  text references public.tokens (id),
  created_at timestamptz not null default now(),
  expires_at timestamptz,
  -- set when the token is revoked; the only column of this table the service may change
  revoked_at timestamptz
);

create table public.versions (
  path       text collate "C" not null
             check (length(path) <= 200
                    and path ~ '^[a-z0-9][a-z0-9._-]{0,63}(/[a-z0-9][a-z0-9._-]{0,63})+$'),
  version    integer not null check (version >= 1),
  -- the random part of the etag (§4): `<version>-<write_id>`
  write_id   text not null check (write_id ~ '^[0-9a-f]{8}$'),
  -- the document; null for a tombstone
  body       jsonb check (jsonb_typeof(body) = 'object'),
  kind       text not null check (kind in ('put', 'delete')),
  written_at timestamptz not null default now(),
  -- the token that wrote it; null for a version loaded from a backup
  token_id   text references public.tokens (id),
  -- the token's label, kept as text so history survives a revoked token or a restore elsewhere
  writer     text not null,
  primary key (path, version),
  check ((kind = 'put') = (body is not null))
);
