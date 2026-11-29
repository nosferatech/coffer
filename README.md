# Coffer

Coffer is a small versioned JSON document store: an HTTP service in front of Postgres, and a command line tool.

- Every change to a document is a new version. Nothing is overwritten or deleted, so any accident can be undone.
- A writer says which version it started from. If someone else saved in between, the write is refused.
- Access is by tokens scoped to paths: one document, one collection or a subtree, for reading or for writing.

It is meant for small datasets that several people and programs edit, and that must have exactly one home.

**Status: being built.** The design is in [`docs/design.md`](docs/design.md); its section 12 says what works today.
Step 1 is built: the service starts, checks tokens and answers `GET /v1/health` and `GET /v1/whoami`. Documents,
collections, minting over the API, backup and the `coffer` command line tool come in the next steps.

## What it needs

- Python 3.9 or later, with the two packages in `requirements.txt` (`psycopg` and `psycopg-pool`, pinned with hashes).
- Postgres 15 or later (tested on 16 and 18), a database, and two roles in it:
  - an **owner**, who owns the database and runs the migrations;
  - the **service login**, which the service connects as. It gets exactly the rights of `db/grants.sql` (design.md
    §7): it can add rows and change two columns, and never delete or rewrite anything. Give it nothing else. The
    grants script and the service's own start check (design.md §7, §8) refuse a login with any role attribute
    beyond `LOGIN`, a member of any other role (a member can `SET ROLE` to it), the owner of the database, the schema
    or a table, a login that can create objects (`CREATE` on the database or on the schema `public`, including
    through `PUBLIC`), and a login with a schema named after it.

Neither connection string holds a password: give each login a password in Postgres and put it in that login's
password file (`~/.pgpass`, or `passfile=` in the connection string), or use a local `peer` login.

## Preparing the database

As a Postgres superuser, once, in this order:

```sql
create role coffer_owner login;
create database coffer owner coffer_owner;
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
first (above). Each migration runs in one transaction together with the row that records it, an applied migration that has changed since is refused, and the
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
| `max_document_bytes` | no | 262144 (256 KiB) | largest document (design.md §5; enforced from step 2) |
| `max_restore_bytes` | no | 16777216 (16 MiB) | largest restore file (§5; from step 2) |
| `writes_per_minute` | no | 30 | writes a non-admin token may make per minute (§5; from step 2) |
| `max_database_bytes` | no | 1073741824 (1 GiB) | database size above which calls that add a row get 507 (§5; from step 2) |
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

## The first admin token

On the server, with the service's own settings file:

```sh
.venv/bin/python -m coffer_service.admin_token settings.json --label "Operator"
```

It connects as the service login (which may add rows to `tokens`), so it needs nothing the service does not, and it
first makes the same check of the login as the service's start. It prints the token's secret once, alone on standard output, and the token's id on standard error. Only the secret's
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
