# Coffer

Coffer is a small versioned JSON document store: an HTTP service in front of Postgres, and a command line tool.

- Every change to a document is a new version. Nothing is overwritten or deleted, so any accident can be undone.
- A writer says which version it started from. If someone else saved in between, the write is refused.
- Access is by tokens scoped to paths: one document, one collection or a subtree, for reading or for writing.

It is meant for small datasets that several people and programs edit, and that must have exactly one home.

**Status: being built.** The design is in [`docs/design.md`](docs/design.md); its section 12 says what works today.
Steps 1 to 3 are built: the service checks tokens, stores collections and versioned documents with the version check
and the limits of design.md §5, and mints, lists and revokes tokens over the API. Of step 4, the service's backup and
restore calls (design.md §6) and the `coffer` command line tool are built, except for the tool's `backup` and
`restore` commands, which come next.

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

**Who may run `migrate.py`: the database's owner**, reached in one of three ways:

- the owner's own login, as above;
- a superuser session that sets its role to the owner, for example
  `python3 migrate.py "host=localhost dbname=coffer user=postgres options='-c role=coffer_owner'" --grant coffer`;
- a login that is a member of the owner **without inherited rights**, with the same `options='-c role=coffer_owner'`.
  Grant the membership as `grant coffer_owner to alice with inherit false` (on Postgres 15, where a grant has no
  `inherit` option, make the member `alter role alice noinherit`).

A member that inherits the owner's rights is refused: through the owner it can create objects in `public` that are
its own, which is exactly what the check of `public` below forbids. The refusal names the membership and says to grant
it with `inherit false` and set the role; revoking `CREATE` from the member would not help, since the right comes
from the owner.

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
| `max_restore_bytes` | no | 16777216 (16 MiB) | largest restore file, and the largest backup and listing answer (design.md §5, §6) |
| `max_restore_documents` | no | 10000 | most collection entries and documents together in one restore file, and in one backup, so that every backup can be restored (design.md §6) |
| `max_bulk_requests` | no | 2 | backups and restores (dry runs included) in flight at once in an instance; a token may have one at a time; one more gets 503 `busy` once its body has arrived (design.md §5) |
| `writes_per_minute` | no | 30 | writes a non-admin token may make in any 60 seconds, counted per instance in memory (§5) |
| `max_database_bytes` | no | 1073741824 (1 GiB) | database size above which calls that add a row get 507, admin included; measured at most once a minute (§5) |
| `pool_size` | no | 8 | database connections the service keeps open at most |
| `max_connections` | no | 32 | requests served at once; one more gets 503 `busy` at once |

A restore in flight costs up to about 30 MiB for a 16 MiB file, a hostile one included (it is refused as soon as a
field or a body passes its bound); a backup or a listing holds its answer about twice over while it is built, up to
about 32 MiB. `max_bulk_requests` bounds backups and restores together (about 65 MiB with the default 2). Listings,
answers being sent and bodies still being received (each at most `max_restore_bytes`) are bounded by
`max_connections` (up to about 1 GiB with the default 32 at worst). Size these and `max_restore_bytes` with that in
mind (design.md §8).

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

## Two instances: keeping admin off the internet

Run the same program twice against the same database (design.md §8), each with its own settings file:

- the **admin instance**, `"serves_admin": true`, listening only on a private address (or `127.0.0.1`);
- the **public instance**, `"serves_admin": false`, behind the reverse proxy. It answers any token holding `admin`
  with 403 `admin_not_served`, on every call, the token calls included; everything a `mint`, `write` or `read` token
  may do works there.

Mint tokens with an admin token on the admin instance; they work on the public one within their scopes, and a `mint`
token made there can mint, list and revoke its own tokens on the public one. The write limit is counted in each
instance separately.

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
- **Who wrote a version**: `writer` is the writing token's label, chosen by whoever minted it and not verified;
  `writer_id` is the token's id (`null` for a version no token wrote). A restore is a write by the restoring token,
  and its versions record that token, whatever the file says.

## Using it: backup and restore

A backup is one JSON file of the collections at or below each path you name; a restore loads such a file back
(design.md §6). A backup needs `read` on every path it names; with `history=1` it carries every version and needs an
admin token.

```sh
# Back up two collections (or a subtree such as games); add &history=1 for every version (admin only).
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8080/v1/backup?path=games/sheets&path=games/notes' > backup.json
# See what a restore would do, then do it.
curl -X POST -H "Authorization: Bearer $TOKEN" --data-binary @backup.json 'http://localhost:8080/v1/restore?dry_run=1'
curl -X POST -H "Authorization: Bearer $TOKEN" --data-binary @backup.json http://localhost:8080/v1/restore
```

What a client must handle:

- **The file a restore takes** (design.md §6 gives it in full): `{"format": "coffer-backup/1", "collections": [{"path":
  "games/sheets", "documents": [{"path": "games/sheets/alice", "etag": "7-3fa9c2e1", "body": {...}}]}]}`. A document
  needs `path` and `body`; `etag` says which version its content came from, and a new document may leave it out. A
  backup's own output is such a file. Send each body compact: a document must fit 256 KiB both as its bytes in the file
  and as stored. A file with history cannot be loaded yet (400).
- **Each document by the table of design.md §6**: a new one is created; the same content (compared as a value) is
  unchanged; a file nobody edited, where the store has moved on, is left alone (`newer`); a file edited from the newest
  version adds a version on top (`updated`); anything else is a conflict.
- **All or nothing.** One conflict, a dropped collection, a missing collection (with `no_create`, or for a token
  without admin, which cannot create one) or a collection whose path would clash stops the whole restore: 409
  `restore_stopped` with the report under `report`, and nothing is written. A restore never deletes and leaves alone
  every document the file does not name.
- **The report** lists paths under `collections` (`created`, `missing`, `dropped`, `clash`) and `documents`
  (`created`, `updated`, `unchanged`, `skipped`, `newer`, `conflicts`, each conflict with `current`, what is there now).
  It never holds a body. `dry_run=1` gives the same report and status and writes nothing.
- **Options.** `skip_existing=1` leaves every existing document alone, a deleted one too; `force=1` writes over
  conflicts; `no_create=1` stops instead of creating a collection. `skip_existing` and `force` together are 400.
- **`force` does not roll back to an older snapshot.** Where the store is newer than an unedited file, the document is
  left alone even with `force`. To go back to an older backup, take the `etag` out of each of its documents and restore
  it with `force=1` (a document with no etag is a conflict, which `force` writes over), or put back single documents
  with `coffer restore-version`. The old versions stay in history either way.
- **Who may restore**: `write` on every document the file names (and on a collection the file lists with no
  documents); creating a collection needs admin. Otherwise 403, the same whatever is stored.
- **Limits.** A restore file is at most 16 MiB and 10,000 collection entries and documents together (413); a key or
  field outside the bodies is at most 4,096 bytes (400). At most two backups and restores run at once in an instance,
  and one per token: one more gets 503 `busy` with `Retry-After` once its body has arrived, so run them one after
  another and retry a `busy` after a short wait. Each document a restore writes counts toward the token's 30 writes a
  minute: the request takes one slot, and a restore writing n documents takes n − 1 more before it writes, or is
  refused whole with 429. **A dry run can answer 200 where the real restore then gets 429**, because a dry run takes
  only its one slot and checks no further. A backup over 16 MiB or 10,000 collections and documents is 413: back up
  fewer paths at a time. Admin tokens are exempt from the write limit; a restore gets 507 when the database is full, a
  dry run does not.

## Using it: tokens

An admin, or a token with a `mint:<path>` scope, makes other tokens (design.md §3). The secret is in the mint answer
only, once: keep it then.

```sh
# An admin makes an organiser's token that may change games/sheets and mint tokens for it, valid until a date.
curl -X POST -H "Authorization: Bearer $ADMIN" \
     -d '{"label": "Organiser", "scopes": ["write:games/sheets", "mint:games/sheets"], "expires": "2027-06-30T00:00:00Z"}' \
     http://localhost:8080/v1/tokens
# The organiser makes a member's token for one document (201, with "token": the secret).
curl -X POST -H "Authorization: Bearer $ORGANISER" \
     -d '{"label": "Sheet of alice", "scopes": ["write:games/sheets/alice"]}' http://localhost:8080/v1/tokens
# List the tokens it may see (newest first; follow "next" with ?before=<next>), and revoke one by its id.
curl -H "Authorization: Bearer $ORGANISER" 'http://localhost:8080/v1/tokens?limit=50'
curl -X DELETE -H "Authorization: Bearer $ORGANISER" http://localhost:8080/v1/tokens/0123456789abcdef
```

What a client must handle:

- **A token is never stronger than its minter.** A `mint:<path>` token mints only `read:` or `write:` scopes at or below
  `<path>` that it holds itself; only an admin mints `admin` or `mint:`. Asking for anything else is 403 `forbidden`
  for the whole request. A label has 1 to 200 characters, without control or invisible format characters (such as
  bidirectional overrides or zero-width spaces); a token holds 1 to 32 distinct scopes.
- **A label is not proof of who wrote.** Whoever mints a token chooses its label, so a `mint` token can label a child
  "Operator". Every version also carries `writer_id`, the writing token's id, which is what identifies it; look it up
  in the token list.
- **Read `expires` from the answer; do not assume the one you asked for.** A minted token expires no later than its
  minter, an admin minter included, and when you ask for no expiry it gets the minter's: an admin token that expires
  in a day mints only tokens that expire within that day. An admin token without expiry mints tokens without expiry.
  An expiry is an RFC 3339 time with its zone (`2027-06-30T00:00:00Z`); one in the past, or a leap second, is 400.
- **A minted token lives only as long as its minter.** Revoking a `mint` token, or its expiry, ends every token it
  minted at once; replacing it means minting them again. A token an admin minted does not depend on that admin token's
  revocation (only its expiry was capped by the admin's when it was minted).
- **Listing and revoking.** A `mint` token sees and revokes only the tokens it minted, an admin all of them. Each entry
  has the id, label, scopes, minter, `created_at`, the effective `expires`, `revoked_at` and `active` (whether the
  token works now). Revoking a token you may not see, and an id that does not exist, both answer 404; revoking twice
  answers 200 with the first time.
- **Limits.** A mint counts toward the token's writes a minute and gets 507 when the database is full; listing and
  revoking do neither, so a leaked token can always be revoked.

An operator whose database has passed `max_database_bytes` makes room as design.md §5 says: revoke the token that
caused it, delete its `versions` rows in SQL as the owner, and run `VACUUM FULL` on `versions`. The service measures
the size at most once a minute, so writes resume within a minute.

## The command line tool

`coffer` is one Python script, `bin/coffer`, for Python 3.9 or later with the standard library only. It needs
nothing else from this repository, so install it by copying that one file:

```sh
install -m 755 bin/coffer ~/.local/bin/coffer      # any folder on your PATH
coffer --help
```

Its behaviour is specified in design.md §9 (and the directory form of backup in §6).

### Configuration

The address and the token come from `~/.config/coffer/config`, a JSON file of named servers:

```json
{
  "default": "public",
  "servers": {
    "public": {"url": "https://coffer.example.org", "token": "coffer_..."},
    "admin":  {"url": "http://admin.example.org:8081", "token": "coffer_...", "plain_http": true}
  }
}
```

- The tool refuses the file unless it is a regular file of yours that nobody else can read or change. Create it
  private from the start, rather than writing it and then running `chmod`, which leaves a moment when it is
  readable (and an editor's backup copy beside it may keep the wider mode):

  ```sh
  mkdir -m 700 -p ~/.config/coffer
  (umask 077 && "${EDITOR:-vi}" ~/.config/coffer/config)
  ```
- `--server NAME` picks a profile; otherwise the pair `COFFER_URL` and `COFFER_TOKEN` is used when set (both are
  needed: an address and a token always come from the same place); otherwise the file's `default`. Admin commands
  (`collections`, and minting admin or `mint` tokens) go to the admin instance: `coffer --server admin collections ls`.
- A profile may also hold `timeout` (seconds for a whole request, 30 by default; `--timeout` overrides it),
  `ca_file` and `plain_http`. The options `--server`, `--json` and `--timeout` go before the command, after it, or
  between `collections` or `tokens` and its action; `--server` and `--timeout` may each be given once.
- **There is no option to pass a token on the command line**: arguments are visible to other users in the process
  list and stay in your shell's history. The tool never prints the token, in any output or error: if an answer
  holds the token in use (a document someone stored it in, say), nothing is printed and the tool exits 6; revoke
  that token.
- **TLS is always verified**, against the system's authorities. For an instance whose certificate comes from a
  private authority, set `ca_file` to the absolute path of that authority's certificate (PEM): it is then the only
  authority trusted for that server, and verification is never turned off. No environment variable changes what is
  trusted (`SSL_CERT_FILE` and `SSL_CERT_DIR` are ignored), and `SSLKEYLOGFILE` is ignored too: the tool writes no
  file but the backups you ask for.
- **Every request ends within its timeout**, whatever it is waiting on: the name lookup, the connection, the TLS
  handshake or a slow answer.
- **Plain `http://` is refused except to loopback** (`localhost`, `127.0.0.1`, `::1`), so a token cannot cross a
  network in the clear by mistake. The one exception is a profile with `"plain_http": true`, meant for an admin
  instance on a private address reached over a network that is already encrypted, such as a VPN. On every run
  that uses it the tool warns that the token is sent without TLS to that host. It can only be set in the config
  file, never from the environment, and an `https://` profile may not carry it.
- No proxy is used (`HTTP_PROXY`, `HTTPS_PROXY` and the system's settings are ignored) and no redirect is followed:
  the token goes to the configured address and nowhere else.

### Commands

```sh
coffer whoami                                     # which server and token: id, label, scopes, expiry
coffer --server admin collections create games/sheets   # also: drop, undrop, ls
coffer --server admin tokens mint --label "Alice's sheet" --scope write:games/sheets/alice --expires 90d
coffer tokens ls [--limit N]                      # tokens revoke <id>
coffer ls games/sheets [--deleted]
coffer get games/sheets/alice > alice.json        # the body alone
coffer get games/sheets/alice --meta              # version, etag, time, writer
coffer put games/sheets/alice alice.json --if-match 7-3fa9c2e1    # or --create, or --force; - reads stdin
coffer rm games/sheets/alice --if-match 8-0b1c2d3e
coffer history games/sheets/alice [--limit N]
coffer restore-version games/sheets/alice 7
coffer backup games/sheets games/notes -o backup.json    # one file; --history for every version (admin)
coffer backup games --dir ./snapshot                     # one file per document, for a git repository
coffer restore backup.json [--dry-run] [--skip-existing | --force] [--no-create]
coffer restore --dir ./snapshot [games/sheets]           # paths restore only what is at or below them
```

- **A write always names a version.** `put` needs exactly one of `--if-match <etag>` (the etag `get --meta` showed
  when you read it), `--create` (a new document) or `--force` (on top of whatever is there now: the tool reads the
  current etag and sends it). If someone saves in between, the write fails with exit code 14 and shows what is
  there now; nothing is retried. `restore-version` works the same way: it puts an old version's body on top of the
  current one, undeletes a deleted document, refuses a version that is a deletion, and writes nothing when the
  version asked for is already the newest.
- `put` checks that the file is one JSON object, and that it does not hold the token in use, before sending, and
  sends it as compact UTF-8 with its numbers exactly as written. A write that runs out of time may still have
  reached the server: check with `coffer get --meta` before trying again.
- **Backups are written carefully.** Every file goes to a private temporary file (mode 600) in the same folder and is
  renamed into place, so a failure never leaves a half-written backup under the real name. `-o FILE` refuses an
  existing file without `--replace`, and never writes through a symbolic link; `-o -` writes to a pipe, never to a
  terminal. A backup that holds the token in use is written nowhere (exit 6).
- **`--dir` is meant for git.** Each document becomes `games/sheets/alice.json`, holding the body alone, with a final
  newline, beside an index `coffer-backup.json` of each version and etag (no times, no server address), so backing
  up an unchanged store twice shows no diff. A second backup updates the folder and removes the files of documents
  gone from the store. It never replaces or removes a file it did not write, or one whose value you changed since
  (line endings, spacing and key order do not count), without `--replace`: it stops first and lists them all. Other
  files are left alone. The files hold the documents' text exactly, control characters included: look at them with
  a viewer that shows such characters.
- **Restoring from a folder** sends only what the folder's index knows, plus what you name after the folder: a file
  in a collection the index does not list stops the restore unless you name that collection or document, and a
  collection is created only when you name it (`coffer restore --dir ./snapshot games/new`; when one is missing,
  the report prints the command that names them all). A document you name by its path is remembered in the index as
  that document, not as its whole collection. Each etag comes from the
  index: an edited file becomes a new version if the store has not changed since, and a conflict (exit 20, nothing
  written) if it has. A new file in a listed collection can create a document but never overwrite one without
  `--force`. It reads only `.json` files inside collection folders, skips dot-folders such as `.git`, and refuses
  symbolic links and any file that is not a valid document, naming them all before anything is sent. Once the
  restore is applied, the files it sent whose value now equals the store's are rewritten in the tool's form with
  their new versions in the index; any other file is left exactly as it is and named (`--no-refresh` to skip this).
- **The report** of a restore lists what was created, updated, left alone and in conflict (with who wrote the current
  version); `--json` gives the server's answer. `--dry-run` writes nothing, but the real restore can still be refused
  by the write limit, which a dry run does not count. **`--force` writes over conflicts only**: where the store is
  newer than an unedited file, it leaves the document alone, and the output says how to roll back instead.
- **One large collection.** A backup names collections, so a collection whose backup is larger than the server's
  `max_restore_bytes` cannot be backed up through the API: raise that setting, and keep the database's own backups.
- **Large restores.** The tool refuses, before sending, a restore over the service's default limits (16 MiB, 10,000
  collections and documents), listing each collection's size: name collections or subtrees to restore part at a time.
  `--no-local-limits` skips the check for a server set to larger limits. A backup or restore answered 503 `busy` is
  tried again a few times after a short wait. Over a slow link, give a longer `--timeout`.
- **Output** is for people by default; `--json` prints the server's answer as JSON (paged lists joined into one).
  `tokens mint` prints the new token's secret alone on standard output, once (`coffer tokens mint ... >
  token.txt`), and everything else on standard error. Labels, paths and messages from the server are printed with
  control and invisible characters escaped, so they cannot change your terminal.

### Exit codes

| Code | Name | Meaning |
| --- | --- | --- |
| 0 | `ok` | success (also when standard output closes early, as in coffer history | head) |
| 1 | `bug` | the tool itself failed (a bug: please report the type and line it prints) |
| 2 | `usage` | a usage error: the arguments, or a path, scope or file checked before sending |
| 3 | `config` | a configuration error: no or bad configuration, a file others can read, a refused address |
| 4 | `unreachable` | could not reach the server: name lookup, connection, TLS, or no whole answer in time |
| 5 | `bad_answer` | the answer is not usable: a redirect, not JSON, malformed, or an unexpected status |
| 6 | `token_in_output` | the answer holds the token in use, so nothing was printed (revoke a stored token) |
| 7 | `secret_not_shown` | a token was minted but its secret could not be written: revoke it (id on stderr) |
| 8 | `output_failed` | standard output, or a file the tool writes, could not be written: closed, disk full, no permission, or file too large |
| 10 | `bad_request` | the server refused the request as malformed (400, 411, 428) |
| 11 | `unauthorized` | the token is missing, unknown, revoked or expired (401) |
| 12 | `forbidden` | the token may not do this, or the instance does not serve admin (403) |
| 13 | `not_found` | not found, deleted, or in a dropped collection (404) |
| 14 | `version_conflict` | the document is not at the version named (412): nothing was written |
| 15 | `collection_conflict` | a collection path clashes, or the collection is not dropped (409) |
| 16 | `too_large` | too large (413) |
| 17 | `rate_limited` | too many writes; the message says how many seconds to wait (429) |
| 18 | `database_full` | the database is full until an admin makes room (507) |
| 19 | `unavailable` | the service is busy or its database unavailable; try again (503, 408) |
| 20 | `restore_stopped` | a restore stopped and wrote nothing: a conflict, or a missing, dropped or clashing collection (409); the report says which |
| 130 | `interrupted` | interrupted (Ctrl-C) |

### Testing the tool

Its tests are part of `bash ci/check.sh`: `tests/test_cli_units.py` loads the script as a module and tests its
parsing, configuration and output; `tests/test_cli.py` runs the real script as a subprocess against the real
service started by the test harness, and against small stand-in servers for redirects, slow and malformed answers,
and checks every run's output for the tokens in use. `tests/test_cli_backup.py` and `tests/test_cli_backup_units.py` do
the same for `backup` and `restore`.

## The first admin token

On the server, with the service's own settings file:

```sh
.venv/bin/python -m coffer_service.admin_token settings.json --label "Operator"
```

It connects as the service login (which may add rows to `tokens`), so it needs nothing the service does not, and it
first makes the same check of the login as the service's start. It prints the token's secret once, alone on standard
output, and the token's id on standard error. Only the secret's SHA-256 hash is stored, so a secret that is lost cannot
be shown again: run the command again for a new admin token (also after revoking the last one over the API). Every
other token is minted over the API (above), and the mint call makes its secret with the same code as this command.

## Tests

```sh
bash ci/setup.sh     # installs requirements.txt into the current Python, and Postgres on Linux if it is missing
bash ci/check.sh     # the whole check; ends with "check: OK" or "check: FAILED"
```

Run them inside a virtualenv (`python`, or `python3` where there is no `python`, must be the one with the
packages). The tests start their own throwaway
Postgres cluster in a temporary folder and remove it at the end. They need the server binaries (`initdb`, `pg_ctl`,
`postgres`, `psql`) from one install: set `PG_BIN` to their folder, or have Homebrew's `postgresql@18` or
`/usr/lib/postgresql/<version>/bin`. Each test gets its own database; the service under test runs on a free port and
connects as a login that holds exactly the rights of `db/grants.sql`, and tests make their tokens with the same code
as the admin token command. Without the binaries or the packages the tests fail rather than skip.

## Licence

MIT, see [`LICENSE`](LICENSE).
