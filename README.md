# Coffer

Coffer is a small versioned JSON document store: an HTTP service in front of Postgres, and a command line tool.

- Every change to a document is a new version. Nothing is overwritten or deleted, so any accident can be undone.
- A writer says which version it started from. If someone else saved in between, the write is refused.
- Access is by tokens scoped to paths: one document, one collection or a subtree, for reading or for writing.

It is meant for small datasets that several people and programs edit, and that must have exactly one home.

**Status: being built.** The design is in [`docs/design.md`](docs/design.md); its section 12 says what works today.
Steps 1 and 2 are built: the service checks tokens, and stores collections and versioned documents with the version
check and the limits of design.md §5. Minting tokens over the API, backup and restore, and the `coffer` command line
tool come in the next steps.

## What it needs

- Python 3.9 or later, with the two packages in `requirements.txt` (`psycopg` and `psycopg-pool`, pinned with hashes).
- Postgres 15 or later (tested on 16 and 18), a database whose encoding is `UTF8`, and two roles in it:
  - an **owner**, who owns the database and runs the migrations;
  - the **service login**, which the service connects as. It gets exactly the rights of `db/grants.sql` (design.md
    §7): it can add rows and change two columns, and never delete or rewrite anything. Give it nothing else. The
    grants script and the service's own start check (design.md §7, §8) refuse a login with any role attribute
    beyond `LOGIN`, a member of any other role or a login another role is a member of (a member can `SET ROLE`), the
    owner of the database, the schema or a table, a login that can create objects (`CREATE` on the database or on the
    schema `public`, including through `PUBLIC`), and a login with a schema named after it.

Neither connection string holds a password: give each login a password in Postgres and put it in that login's
password file (`~/.pgpass`, or `passfile=` in the connection string), or use a local `peer` login.

## Preparing the database

As a Postgres superuser, once, in this order:

```sql
create role coffer_owner login;
create database coffer owner coffer_owner encoding 'UTF8' locale 'C' template template0;
\c coffer
revoke create on schema public from public;
create role coffer login;          -- the service login, made last
```

The order matters. Postgres 15 and later do not let `PUBLIC` create in the schema `public` of a new database, but a
database made from an older template or restored from an older dump may still allow it, and a revoke does not remove
an object made before it. A login that could create in `public`, even for a moment, could leave there a function
that matches some later call better than the built-in one, and the owner's next migration would run it with the
owner's rights. So the login is made only once nobody but the owner can create in `public`.

The migrations and the grants check this before they run anything (design.md §7): they refuse, naming what they
found, while the schema `public` holds an object that belongs to neither the role running them nor a superuser, or
while another role can create there. Objects a superuser owns, such as an extension installed in `public`, are
allowed. Run them as the database's owner: run as a superuser, they would refuse the objects the owner made, since
a superuser running the owner's functions would give the owner a superuser's rights.

When you run SQL by hand in this database as the owner or a superuser, give your session a safe `search_path` and
write Coffer's names in full, so that no object another role could create is picked up by an unqualified name:

```sql
set search_path = pg_catalog, pg_temp;
select count(*) from public.versions;
```

Then, as the owner, apply the migrations and the grants (again after every upgrade; it applies only what is new):

```sh
python3 migrate.py "host=localhost dbname=coffer user=coffer_owner" --grant coffer
```

`migrate.py` needs only the standard library and `psql` (from `$PSQL` or the `PATH`). It checks the schema `public`
first (above), and refuses a database whose encoding is not `UTF8`, or a run by a role other than the database's owner
(it then says to run it as the owner). Every script it runs uses the `search_path` `pg_catalog, pg_temp` and names
Coffer's objects in full, so nothing another role puts in `public` can be picked up by it; it uses its bookkeeping
table (`public.schema_migrations`) only when that is an ordinary table of the owner, and the grants call the login check
only when the owner made it. A statement waits at most 30 seconds for a lock, then the run stops and says so: look for an
unfinished or prepared transaction (`pg_prepared_xacts`). Each migration runs in one transaction together with the row that records it, an applied migration that has changed since is refused, and the
grants leave the login with exactly the rights of `db/grants.sql`, taking back anything else it held on the three
tables and refusing a login that could reach more.

## Settings

The service reads one JSON file. An unknown key, a key given twice or a value out of range stops the start, and so
does a connection string with a password in it.

```json
{
  "database": "host=localhost dbname=coffer user=coffer",
  "listen_address": "127.0.0.1",
  "listen_port": 8080,
  "serves_admin": true
}
```

| Key | Required | Default | Meaning |
| --- | --- | --- | --- |
| `database` | yes | | libpq connection string of the service login, without a password |
| `listen_address` | yes | | address to listen on |
| `listen_port` | yes | | port to listen on (0 picks a free one, which the start-up log line names) |
| `serves_admin` | yes | | `true` on the admin instance, `false` on a public one, which answers any token with the `admin` scope with 403 `admin_not_served` (design.md §8). No default, so a public instance never serves admin by omission |
| `max_document_bytes` | no | 262144 (256 KiB) | largest document, both as sent and as stored (design.md §2, §5); also the largest body of creating a collection |
| `max_restore_bytes` | no | 16777216 (16 MiB) | largest restore file (§5, step 4), and the largest listing answer |
| `writes_per_minute` | no | 30 | writes a non-admin token may make in any 60 seconds, counted per instance in memory (§5) |
| `max_database_bytes` | no | 1073741824 (1 GiB) | database size above which calls that add a row get 507, admin included; measured at most once a minute (§5) |
| `pool_size` | no | 8 | database connections the service keeps open at most |
| `max_connections` | no | 32 | requests served at once; one more gets 503 `busy` at once |

## Running

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
.venv/bin/python -m coffer_service settings.json
```

Before it serves anything it checks its own login's rights against design.md §7 and refuses to start, listing what
is wrong, if they are wider or narrower than that (a right granted to `PUBLIC` after the grants, say). It waits up to
30 seconds for the database for this check and does not start without it. If the database goes down later,
`GET /v1/health` answers 503 `unavailable`. It logs to standard error, one line per request: method, route, status, the token's id and label, the reason a token was refused, and
the duration. It never logs a token, a request body or the connection string. SIGTERM or Ctrl-C stops it: it stops
accepting, lets the requests it has accepted finish (up to 30 seconds) and exits 0.

Every answer is JSON with `Cache-Control: no-store`, errors are `{"error": "<code>", "message": "<text>"}`, and there
are no CORS headers (design.md §5). A request must arrive whole within 30 seconds, however slowly its bytes come,
or it gets 408 `request_timeout`; that keeps a slow client from holding one of the `max_connections` slots.

In front of a public instance put a reverse proxy (design.md §8) that:

- ends TLS;
- limits how long a request's headers and body may take to arrive;
- caps the request body: a little above `max_document_bytes` on the document calls, and `max_restore_bytes` on the
  restore call.

Back the database up as well.

## Using it: collections and documents

The whole API is in design.md §5; this is what a client author needs first. Every call sends
`Authorization: Bearer <token>`. An admin makes a collection; then documents in it are read and written with tokens
scoped to it (design.md §3).

```sh
# As an admin: create a collection (201), list collections, drop one and bring it back.
curl -X POST -H "Authorization: Bearer $ADMIN" -d '{"path": "games/sheets"}' http://localhost:8080/v1/collections
curl -H "Authorization: Bearer $ADMIN" http://localhost:8080/v1/collections
curl -X DELETE -H "Authorization: Bearer $ADMIN" http://localhost:8080/v1/collections/games/sheets
curl -X POST -H "Authorization: Bearer $ADMIN" http://localhost:8080/v1/collections/games/sheets/undrop

# Create a document (201), read it, change it from the etag it was read at, delete it.
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'If-None-Match: *' -d '{"hp": 7}' \
     http://localhost:8080/v1/docs/games/sheets/alice
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/v1/docs/games/sheets/alice
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'If-Match: "1-3fa9c2e1"' -d '{"hp": 6}' \
     http://localhost:8080/v1/docs/games/sheets/alice
curl -X DELETE -H "Authorization: Bearer $TOKEN" -H 'If-Match: "2-0b1c2d3e"' \
     http://localhost:8080/v1/docs/games/sheets/alice

# The collection's documents (add ?expand=1 for bodies, ?deleted=1 for deleted ones), and one document's history.
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/v1/docs/games/sheets
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8080/v1/history/games/sheets/alice?limit=20'
```

What a client must handle:

- **Every write names the version it is based on.** Send `If-Match` with the etag you read, or `If-None-Match: *` to
  create. Neither gets 428. If someone saved in between, you get 412 `version_conflict` with `current` (what is there
  now) and nothing is written: show the user the difference rather than writing again blindly. Read the etag from the
  JSON, not the `ETag` header, which a proxy may rewrite.
- **Coffer keeps the value, not the text** (design.md §2): key order and spacing come back in the store's own form,
  so compare documents as values. A document must be a JSON object: no key twice, no `\u0000`, nesting at most 100
  deep, and at most 256 KiB both as sent and as stored (with the store's spacing, and each number written out in
  full). Send compact UTF-8; what a read returns can always be sent back as it is.
- **404 says why**: `not_found`, `deleted` (with the tombstone's `version` and `etag`; `If-None-Match: *` creates the
  document again), or `collection_dropped`.
- **A token without the scope gets 403 `forbidden`** whether or not anything is at the path.
- **Limits** (design.md §5): 413 for a document that is too large, 429 `too_many_writes` with `Retry-After` after a
  token's writes a minute (every write request counts, refused ones too), and 507 `database_full` when the database
  has passed its size limit.
- **History is paged**, newest first: follow `next` with `?before=<next>`.

An operator whose database has passed `max_database_bytes` makes room as design.md §5 says: revoke the token that
caused it, delete its `versions` rows in SQL as the owner, and run `VACUUM FULL` on `versions`. The service measures
the size at most once a minute, so writes resume within a minute.

## The first admin token

On the server, with the service's own settings file:

```sh
.venv/bin/python -m coffer_service.admin_token settings.json --label "Operator"
```

It connects as the service login (which may add rows to `tokens`), so it needs nothing the service does not, and it
first makes the same check of the login as the service's start. Until step 3 adds minting over the API, a token with
narrower scopes is made the same way only in the tests (`tests/harness.py`). It prints the token's secret once, alone on standard output, and the token's id on standard error. Only the secret's
SHA-256 hash is stored, so a secret that is lost cannot be shown again: run the command again for a new admin token.
Every token after the first is meant to be minted over the API (step 3 of design.md §12).

## Tests

```sh
bash ci/setup.sh     # installs requirements.txt into the current Python, and Postgres on Linux if it is missing
bash ci/check.sh     # the whole check; ends with "check: OK" or "check: FAILED"
```

Run them inside a virtualenv (`python` must be the one with the packages). The tests start their own throwaway
Postgres cluster in a temporary folder and remove it at the end. They need the server binaries (`initdb`, `pg_ctl`,
`postgres`, `psql`) from one install: set `PG_BIN` to their folder, or have Homebrew's `postgresql@18` or
`/usr/lib/postgresql/<version>/bin`. Each test gets its own database; the service under test runs on a free port and
connects as a login that holds exactly the rights of `db/grants.sql`, and tests make their tokens with the same code
as the admin token command. Without the binaries or the packages the tests fail rather than skip.

## Licence

MIT, see [`LICENSE`](LICENSE).
