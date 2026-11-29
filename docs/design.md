# Coffer: design

Coffer is a small versioned JSON document store: an HTTP service in front of Postgres, and a command line tool. This document is the design and the contract: the code and its tests follow it, and a change to behaviour changes this document in the same pull request. Section 12 says what is built.

## 1. What Coffer is for

Some data is small, is edited by several people and programs, and must have exactly one home: a handful of JSON documents that a web page, a script and a person at a command line all read and change. Coffer is that home.

- **Every change is a new version, and nothing is overwritten or deleted.** A put adds a version and a delete adds a marker, so any accident can be undone from history.
- **A writer says which version it started from.** If someone else saved in between, the write is refused and nothing is lost silently.
- **Access is by tokens scoped to paths.** A token can be limited to one document, one collection or a subtree, to reading or to writing, and a token can be allowed to mint narrower tokens.
- **It is small on purpose.** One Python program with the standard library's HTTP server, one Postgres database, three tables. Coffer does not look inside a document: the application that uses it owns the format.

It is meant for small datasets: tens or hundreds of documents, each up to a few hundred kilobytes, with a few writes a minute.

## 2. Paths, collections and documents

A **document** is one JSON object. A **collection** is a folder of documents, created by an admin with a path. A document's path is its collection's path plus one more segment, the document id.

| Kind | Example |
| --- | --- |
| Collection | `games/sheets` |
| Document | `games/sheets/alice` |
| Another collection | `games/notes` |

Rules:
- A segment starts with `a-z` or `0-9` and continues with `a-z`, `0-9`, `-`, `_` and `.`, at most 64 characters. So `.` and `..` are not segments. A whole path is at most 200 characters. A request whose path breaks these rules, or contains a percent sign, gets 400.
- **No collection path is a prefix of another, compared a whole segment at a time.** So `games/sheets` and `games/sheets/old` cannot both exist, but `games/sheets` and `games/sheets-old` can. Every document path then belongs to exactly one collection: find the one collection that is a prefix of the path, and what is left must be a single segment. **A dropped collection still counts for this rule**, so its path, and the paths of its documents, stay reserved.
- A document has no children. It is a JSON object of at most 256 KiB (a setting). Coffer does not check what is inside; the application that uses it owns its own format.
- **What the size limit measures.** A document must fit it twice: as sent (the bytes of the body), and as stored, the text Postgres returns for the value (`jsonb`'s own form). So the body of any read, sent back byte for byte, is accepted, and no document reads back larger than the limit. The stored form has `", "` between the members of an object or array and `": "` after a key, and no other white space. Its strings are in double quotes, with `"`, `\`, and the controls `\b`, `\f`, `\n`, `\r` and `\t` as two characters, every other control character as six (`\u0001`), and everything else, `/` and non-ASCII included, as its UTF-8 bytes. Its numbers are written out in full: the 8-byte `1e131071` is stored as 131,072 digits. The stored length is computed while the body is parsed, by arithmetic from the literals, never by building the text or writing a number out. A body larger than the limit is refused before any of it is read (413, judged from `Content-Length`); one whose stored form is larger is refused once parsed (413). Since the store adds a space after each separator, a compact body near the limit can be refused for its stored form: `{"a":[0,0,…]}` stores about one and a half times its size.
- **Coffer keeps the JSON value, not its bytes.** Key order and white space are not preserved, and two documents are equal when their values are equal. Numbers keep their exact decimal value (they are never rounded to binary floating point); `-0` is stored and returned as `0`. A string that contains the character `\u0000` is refused (400), because Postgres cannot store it. The same holds for anything else Postgres cannot store, or whose meaning JSON leaves open. Each of these is refused with 400:
  - a lone surrogate escape such as `\ud800`, in a string or a key;
  - a number that Postgres `numeric` cannot hold: more than 131,072 digits before the decimal point or 16,383 after it;
  - a key given twice in one object (RFC 8259 leaves its meaning open, and Postgres would silently keep the last);
  - `NaN` and `Infinity`, which are not JSON;
  - a body that is not valid UTF-8, or that starts with a byte order mark;
  - nesting deeper than 100 arrays and objects.

## 3. Tokens and scopes

A token is `coffer_` followed by 43 random characters (32 random bytes), shown once when it is minted. Coffer stores only its SHA-256 hash, with a random id (the handle used to list and revoke it), a label, its scopes, an optional expiry, the token that minted it and the time it was created or revoked. It is sent as `Authorization: Bearer <token>`. A missing, unknown, expired or revoked token gets 401. A token is too long to guess, so failed attempts are not counted or limited.

- **The id** is 16 lowercase hexadecimal digits (64 random bits), made by the service.
- **The label** has 1 to 200 characters, no spaces at either end, no control character, no line or paragraph separator (U+2028, U+2029) and no format character (Unicode category Cf: the bidirectional overrides and isolates, zero-width characters, the soft hyphen, the byte order mark), because it is written into log lines and history, and a format character can make one label read as another. **A label is chosen by whoever minted the token and is not verified**: a `mint` token may label a child "Operator". What identifies a token is its id, which history shows next to the label (`writer_id`, section 4). An id is a handle, not a secret: it gives no access.
- **The 401 answer** is `unauthorized`, with `WWW-Authenticate: Bearer`. Its message says whether the header was missing or malformed, but not which of unknown, expired or revoked; the service's log line says which.

**One rule makes the scopes nest: a permission covers everything weaker or narrower than itself.**
- `admin` covers everything: every `write`, `read` and `mint` on every path, plus creating and dropping collections and managing every token.
- `write:<path>` covers `read:<path>`, and creating, changing and deleting documents at that path.
- A scope on a path covers the same scope on every path below it, a whole segment at a time. `read:games` covers every collection under `games`. `read:games/sheets/alice` covers one document.

**`mint:<path>` lets a token make other tokens, but never stronger than itself.**
- A token with `mint:<path>` can mint a token whose scopes are `read:<q>` or `write:<q>`, where `<q>` is at or below `<path>` **and the minting token itself holds that scope** (its own `write` covers `read`, so a token with `write:games/sheets` and `mint:games/sheets` can mint `read` or `write` at any path under `games/sheets`, and nothing wider).
- It can never mint `admin` or `mint`, so delegation stops after one step. Only an admin mints those.
- It can list and revoke only the tokens it minted. An admin sees and revokes all of them.
- **A token minted by a `mint` token lives only as long as its minter.** When the minter is revoked or expires, every token it minted stops working at once. A minted token's expiry cannot be later than its minter's: a later one asked for is shortened to the minter's, and the answer says the expiry it got. `whoami` and the token list report this effective expiry. (That cap holds for every minter, an admin included; see "Expiry" below.) So revoking a leaked minting token also ends every token made with it, including any a thief made. Replacing a minting token therefore means minting its tokens again. A token minted by an admin does not depend on that admin token's revocation, nor on anything after its minting; only its expiry was capped by the admin's when it was minted. The check follows the minters upwards until it reaches one that holds `admin` or one made on the server: every minter on the way must be neither revoked nor expired, and the earliest expiry among them caps the token's. In data the API writes that is one step, since only an admin mints a `mint` token; a chain that ends anywhere else is refused.

**Minting, listing and revoking over the API** (section 5; choices made in step 3 where this section had been silent):
- **What may be asked for.** A mint names a label (the rules above), one to 32 distinct scopes, and optionally an expiry. Whether the caller may mint them is judged from its scopes and the body alone (section 5, step 7). No collection is looked at: a scope is about a path, so a scope on a collection that does not exist yet, or is dropped, can be minted by a token that holds it, as a `write:games` token already covers a collection created later; and the answer to a refused mint cannot depend on what is stored.
- **The minter is judged again when the token is stored.** The mint reads the rows of the caller's chain of minters again under a shared row lock, in the transaction that inserts the new row, and judges them again at that moment. The rows locked are the ones the check depends on: the caller, and its minters up to, not including, the first that holds `admin`, so an organiser's mints take no lock on the admin that minted it. A revocation takes the row with an exclusive row lock before it reads the clock, so it waits for that lock and the mint waits for it: either the mint commits first (and a token minted by a `mint` token then stops working when the revocation commits), or the revocation does and the mint answers 401, storing nothing. Mints already in progress, or begun while the revocation waits for them, may commit first, and the revocation's time is then later than each of their creation times; from the moment the revocation commits, no mint by that token succeeds. This matters most for an admin minter, whose tokens do not depend on its revocation. Shared locks do not wait for each other and a revocation locks one row, so two mints and a revocation cannot deadlock.
- **A token that could never be accepted is not minted.** The new token is judged too, on the chain the token check will read for it, and the answer's `active` is that verdict. If the check would refuse it (its chain of minters would be longer than the check follows, which only rows the API does not write can produce), the mint is refused with 403 `forbidden` and nothing is stored.
- **Expiry.** A minted token gets the earlier of the expiry asked for and its minter's effective expiry; when none is asked for, it gets the minter's (no expiry counts as later than any). This holds for every minter, an admin included, so an expiry on an admin token bounds every token it mints, `admin` and `mint` tokens too, and not only itself. An admin token with no expiry, such as the first admin token, mints tokens with no expiry when none is asked for. The answer's `expires` is the expiry stored, so **a client reads `expires` from the answer and does not assume its request**. An expiry is an RFC 3339 time with its zone, `2026-11-28T10:00:00Z` or `2026-11-28T11:00:00+01:00`, with up to six digits of fraction; a time without a zone, a leap second (`23:59:60`), any other form, or a time at or after the start of the year 9999 in UTC (so that every time zone can still write it out) is refused with 400, as is an expiry, asked or capped, that is not after the database's current time. `null` or no `expires` asks for none.
- **Listing.** An admin lists every token, a `mint` token the ones it minted (not itself), revoked and expired ones included, newest first, a page at a time (section 5). Each entry gives the id, label, scopes, minter, creation time, effective expiry, revocation time and `active`, whether the token would be accepted now (false also when its minter is revoked or expired). The effective expiry and `active` come from the same judgement as the token check. No entry holds the secret or its hash.
- **Revoking** sets the revocation time and changes nothing else. A token that is not the caller's to revoke and an id that names no token get the same answer, 404 `not_found`, so a token cannot learn that another's id exists. Revoking a revoked token answers 200 with its entry and keeps the first time. An admin may revoke any token, itself included (a new admin token is then made on the server, section 8); a `mint` token cannot revoke itself or its minter, since it minted neither.

An example, for a group that keeps one document per member in `games/sheets`:

| Who | Token | What it can do |
| --- | --- | --- |
| A member's page | `write:games/sheets/alice` | Read and save that one document |
| The organiser's page | `write:games/sheets` and `mint:games/sheets` | Change any document, create and delete documents, and make and revoke the members' tokens |
| A script that reads | `read:games/sheets` | Read and back up the collection, change nothing |
| The operator | `admin` | Everything, from the private network (section 8) |

Scope a token to the collection it needs, not to a whole subtree, so that a collection added later under the same parent is not opened by it.

**The first admin token** is created by a command run on the server itself, not through the API. Every token after that is minted over the API.

## 4. Versions, history and conflicts

- Every document path has a series of versions numbered 1, 2, 3 and so on. A put adds the next version. A delete adds a **tombstone** version (no content). Old versions are never changed or removed.
- **Each version has an etag**: its number and a short random id made when it is written, for example `7-3fa9c2e1`. The random id is exactly 8 lowercase hexadecimal digits. The etag, not the bare number, says which version a writer is working from. A number alone can come back with different content, after a crash that loses the newest commit or after the database is restored from an older backup; the random id makes the two tell apart, so a client holding a stale copy sees a conflict instead of silently overwriting.
- **Reading** a document returns the newest version, unless it is a tombstone (404). `?version=N` returns an old one.
- **Restoring one version.** The tool reads an old version and puts it back as a new version on top (`coffer restore-version <path> <version>`). The old versions stay.
- **Each version records which token wrote it** and when, so history shows who changed what: the token's label (`writer`) and its id (`writer_id`, `null` for a version written by no token, such as one a restore loads). The label is whatever the token's minter chose and is not verified (section 3); the id is what identifies the token, and it can be looked up in the token list by whoever may see that token.
- **Etags, not clock times, decide conflicts.** Clocks on phones and laptops drift.
- **A put or delete must say which version it is based on.** It sends `If-Match: "<etag>"`. If the stored newest version's etag is not that one, Coffer answers 412 with the current version's number, etag, time and writer, and writes nothing. To create a document that does not exist (or whose newest version is a tombstone), the put sends `If-None-Match: *`. A put with neither header gets 428, and `If-Match: *` is refused (400): a writer always names the version it means. For a put, the document's state is judged only by this check: `If-Match` on a missing or deleted document gets 412 (with what is there now), and so does `If-None-Match: *` on a live one. A delete of a document that is missing or already deleted gets 404. The database enforces the check: the version number is part of the primary key, so of two saves racing to the same number one fails, and the loser gets 412.
- **A write is on disk before it is answered.** Each write transaction turns `synchronous_commit` on for itself, so a server that normally lets the last moments of commits go in a crash does not lose a save it has confirmed.
- **Dropping a collection sets a mark on the collection and writes nothing else.** While a collection is dropped, every read and write of it and of its documents answers 404 `collection_dropped`. Its history stays untouched, and a backup with history still includes it.
- **Bringing a collection back.** An admin undrops it, which clears the mark. Every document is exactly as it was, with the same versions and etags. A document that was deleted before the drop stays deleted. Because a dropped collection keeps its path reserved (section 2), nothing can have taken its place.
- **Order between concurrent calls.** A document write reads its collection's row with a shared lock and checks the dropped mark on the row that read returned; a drop or undrop takes the row exclusively. So a write cannot slip into a collection that is being dropped. Creating a collection takes one advisory lock shared by all creations (a lock that needs no table privilege), so two creations cannot both pass the prefix check.
- Real deletion of history happens only by an admin in SQL on the server.

## 5. The HTTP API

All paths start with `/v1`. Bodies are JSON. Errors are `{"error": "<code>", "message": "<text>"}`, with extra fields where noted. Every answer carries `Cache-Control: no-store`. The service sends no CORS headers: pages that use it are meant to be served from the same hostname (section 10). Times are written in ISO 8601, in UTC, with a `Z`.

**A document is always written in the same shape**, in a read, a listing, a history and a backup file:

```json
{ "path": "games/sheets/alice", "version": 7, "etag": "7-3fa9c2e1",
  "written_at": "2026-11-28T10:00:00Z", "writer": "Alice's sheet", "writer_id": "4f1c9a07d2b3e856",
  "body": { } }
```

A tombstone has `"deleted": true` and no `body`. A listing and a history leave `body` out. A put sends the bare document as its body, and the answer is the same shape without `body`. The etag is also sent as the HTTP `ETag` header, but clients read it from the JSON, because a proxy in front may rewrite the header. For the same reason `If-Match` accepts the etag with or without quotes and with a `W/` prefix.

| Call | Needs | What it does |
| --- | --- | --- |
| `GET /v1/health` | nothing | Answers 200 when the service and database are up |
| `GET /v1/whoami` | any token | `{"id": ..., "label": ..., "scopes": [...], "expires": ...}`: the token's id, label, scopes and effective expiry (`null` when it has none, section 3), so a page knows whether to offer saving |
| `GET /v1/docs/<document path>` | read | The newest version. `?version=N` for an old one (a tombstone version answers 200 with `deleted`) |
| `PUT /v1/docs/<document path>` | write | Adds a version (section 4) |
| `DELETE /v1/docs/<document path>` | write | Adds a tombstone (needs `If-Match`) |
| `GET /v1/docs/<collection path>` | read on the collection | `{"collection": "...", "documents": [...]}` without bodies. `?expand=1` includes each body. `?deleted=1` also lists documents whose newest version is a tombstone |
| `GET /v1/history/<document path>` | read | `{"path": "...", "versions": [...], "next": ...}`: every version without its body, newest first, a page at a time (below) |
| `GET /v1/backup?path=<p>&path=<q>` | read on every path | A backup file of the collections at or below each path (section 6). `&history=1` adds every version and needs admin |
| `POST /v1/restore` | write on every document; admin to create collections | Loads a backup file (section 6). Options: `dry_run=1`, `skip_existing=1`, `no_create=1`, `force=1` |
| `GET /v1/collections` | admin | Lists collections, including dropped ones |
| `POST /v1/collections` | admin | Creates one, body `{"path": "games/sheets"}`; refuses a path that is a prefix of an existing one, has one as its prefix, or equals one, dropped ones included (409) |
| `DELETE /v1/collections/<path>` | admin | Drops a collection |
| `POST /v1/collections/<path>/undrop` | admin | Brings a dropped collection back (section 4) |
| `POST /v1/tokens` | admin, or `mint` (section 3) | Mints a token, body `{"label": "...", "scopes": [...], "expires": "..."}` (`expires` optional), returns the secret once |
| `GET /v1/tokens` | admin, or `mint` | `{"tokens": [...], "next": ...}`: tokens without secrets, with scopes, expiry and revoked state (a `mint` token sees only its own), newest first, a page at a time (below) |
| `DELETE /v1/tokens/<id>` | admin, or `mint` | Revokes a token (a `mint` token only its own) |

`GET /v1/docs/<path>` decides what the path is from the collections: a collection's path lists it, a collection's path plus one segment is a document, and anything else is 404.

**The order of checks is fixed**, so an answer never tells a caller more than its token allows:

1. the route and method (404, 405);
2. the path's syntax (400);
3. the token (401);
4. the scope, for a call whose scope follows from its address (403); for the three token calls, the token must hold `admin` or at least one `mint` scope;
5. the limits (411 when a body comes without `Content-Length`, 413, 429, 507);
6. the body's syntax (400);
7. the scope, for the two calls whose scope follows from the body, restore and mint (403): a mint asking for any scope its token may not mint (section 3) is refused whole;
8. whether the collection exists and is not dropped, and for a read or a delete whether the document exists (404);
9. the version check (428, then 412).

A token without the scope for a path gets 403 whether or not anything is there, so it cannot find out which documents exist.

**Error codes a client can act on.** 404 comes as `not_found` (never existed), `deleted` (the newest version is a tombstone; the answer carries its `version` and `etag`) or `collection_dropped`. 412 is `version_conflict` with `current`: the current version in the document's shape without `body` (path, version, etag, time, writer and writer's id, and `deleted` when it is a tombstone), or `null` when the document has no version. 409 is `collection_clash`, a collection path that clashes with another, with `collection` naming the existing one; and `not_dropped`, an undrop of a collection that is not dropped. 400 is `bad_request`, with a message that says which: invalid JSON, a body that is not an object, a `\u0000` or anything else of section 2 that cannot be stored, a bad path, a bad query or a bad conditional header. 403 for a scope is `forbidden`, and its answer is the same, byte for byte, whatever is or is not at the path. 428 is `precondition_required`, 411 `length_required`, 413 `too_large`, 429 `too_many_writes` and 507 `database_full`.

**Answers that succeed.**
- A put answers 201 when it created the document (with `If-None-Match: *`), and 200 otherwise.
- A delete answers 200 with the tombstone's shape (`deleted: true`).
- Both send the new etag in the `ETag` header, quoted, as a read does.
- Creating a collection answers 201 with `{"path", "created_at", "dropped_at"}`. A drop and an undrop answer 200 with the same shape.
- `GET /v1/collections` answers `{"collections": [...]}`. A collection listing gives its documents in path order.
- `deleted` appears only on a tombstone.
- A mint answers 201 with the new token's entry (below) and `"token"`, its secret, which no other answer ever holds. A revocation answers 200 with the revoked token's entry.
- A token's entry, in a listing and in those two answers, is `{"id", "label", "scopes", "minted_by", "created_at", "expires", "revoked_at", "active"}`: `minted_by` is the minter's id (`null` for a token made on the server), `expires` the effective expiry (`null` for none), `revoked_at` `null` unless it is revoked, and `active` whether the token check would accept it now (section 3).

**A drop and an undrop in the wrong state.** Dropping a collection that is already dropped answers 404 `collection_dropped`, like every other call on it (section 4). Undropping one that is not dropped answers 409 `not_dropped`. Either call on a collection that does not exist answers 404 `not_found`.

**History comes a page at a time**, newest first: `?limit=N` (100 by default, at most 1000) and `?before=V` (only versions below V). The answer carries `"next"`: the `before` of the next page, or `null` when there is none. A listing is not paged, since a collection holds tens of documents (section 1). The whole answer, with or without `expand=1`, is at most the restore file limit (16 MiB), counting each body in its stored form (section 2); a larger one is refused with 413 `too_large` before it is all held in memory, and the client then lists without `expand` and reads the documents one at a time. This is the same rule, with the same code, as a backup that is too large (section 6).

**The token list comes a page at a time**, like history: newest first by creation time and then id, `?limit=N` (100 by default, at most 1000) and `?before=<id>` (only tokens after that one in this order). The answer carries `"next"`: the `before` of the next page, or `null`. A `before` that is not a token id is 400 at step 2, and one that names no token the caller may list is 400 too, the same whether it is another's or none at all. A `DELETE /v1/tokens/<id>` whose id is not 16 lowercase hexadecimal digits is 400 at step 2, before the token, like a bad path.

**Queries, headers and bodies.**
- A query parameter the call does not take, one given twice, or a bad value is 400. `version`, `before` and `limit` are whole numbers from 1 to 2,147,483,647 (and `limit` at most 1000); `expand` and `deleted` take `1` or `0`. A parameter that does not fit what the path turned out to be (`version` on a collection, `expand` or `deleted` on a document) is 400, decided after the scope. The two calls of step 1, health and whoami, ignore their query.
- `If-Match` holds one etag, `<version>-<8 hexadecimal digits>`, after the optional quotes and `W/` are taken off. A list of etags, a malformed etag, both headers at once, `If-None-Match` with anything but `*`, and `If-None-Match` on a delete are refused with 400. They are checked with the body's syntax (step 6); 428 and 412 come at step 9.
- A path of one segment on a put, a delete or a history is 400, since it can never be a document. A `GET` of one is a collection or a 404.
- A call that takes a body (a put, creating a collection, a mint) needs `Content-Length`. Any `Transfer-Encoding` header is 411, and a malformed or repeated `Content-Length` is 400. Creating a collection takes the body `{"path": "..."}` and nothing else, at most the document limit in size. A mint takes `label`, `scopes` and an optional `expires` and nothing else, at most the document limit in size; an unknown key, a missing one, a malformed or repeated scope, an empty list or one of more than 32 scopes, a label that breaks section 3's rules and a malformed expiry are 400 at step 6. No `Content-Type` is required. A body sent with a `GET`, a delete or an undrop is ignored.

**Error codes of the service itself.** An unknown address is 404 `not_found`, and a known address with another method is 405 `method_not_allowed` with `Allow`. 401 is `unauthorized` (section 3). A request that does not arrive whole within the service's request deadline (30 seconds, however slowly its bytes come) is 408 `request_timeout`. 503 is `busy` when every request slot is in use (the setting `max_connections`; the answer comes at once, with `Retry-After`), and `unavailable` when the database cannot be reached, gives no connection in time, or does not finish a statement within the service's statement limit (10 seconds, waiting for a lock included, for every call alike, so a row another session holds cannot keep a request slot longer). 500 is `internal`, for a fault of the service.

**Limits, all settings.** They exist so that a leaked token cannot fill the server's disk: every write adds a row that the API can never remove.
- A document is at most 256 KiB, also each document inside a restore file, and a restore file at most 16 MiB (413).
- A token may make 30 writes a minute (puts, deletes and mints together, and each document a restore would write; listing and revoking tokens are not counted), counted in memory; more get 429 with `Retry-After`, and a restore that would pass the limit is refused whole. Admin tokens are exempt. The minute is a sliding window of 60 seconds, and `Retry-After` is the whole seconds until a slot frees. Every write request that passes the limit checks takes a slot, whatever happens to it afterwards (a 400, 404 or 412 too), so a token that only hammers the database is throttled as well. A request refused with 429 or 507 takes none.
- When the database is larger than a set size (1 GiB by default, measured with `pg_database_size` at most once a minute), every call that adds a row (a put, a delete, a restore, a mint, creating a collection) gets 507 until an admin makes room. Admin tokens are not exempt from this one. Reads keep working, and so do the calls that add no row: revoking a token, dropping and undropping a collection. Making room is: revoke the token that caused it, delete its `versions` rows in SQL, and rewrite the table (`VACUUM FULL`), because Postgres does not give space back to the disk on a delete alone. The token's own row stays: it cannot be deleted while versions or tokens it minted point at it (section 7), and a revoked token is harmless.

## 6. Backup and restore of collections

**The backup file** is one JSON file:

```json
{
  "format": "coffer-backup/1",
  "made_at": "2026-11-28T10:00:00Z",
  "collections": [
    { "path": "games/sheets",
      "documents": [ { "path": "games/sheets/alice", "version": 7, "etag": "7-3fa9c2e1",
                       "written_at": "2026-11-28T09:55:00Z", "writer": "Alice's sheet",
                       "writer_id": "4f1c9a07d2b3e856", "body": { } } ] }
  ]
}
```

Each document is in the shape of section 5. With `history=1` each document carries a `versions` list instead, every version in that same shape (a tombstone with its mark); and each collection carries `dropped_at` when it is dropped. A backup larger than 16 MiB, counting each body in its stored form (section 2), is refused with 413 `too_large` and a message that says to back up fewer paths at a time. This is the same rule, with the same code, as a collection listing that is too large (section 5).

**Backup** needs `read` on every path it names (and `admin` when it includes history). A path may be one collection or a subtree such as `games`, which backs up every collection below it. Tombstoned documents and dropped collections are left out unless history is included.

**Restore** is all or nothing: one database transaction. It never deletes anything, and it leaves alone every document the file does not name.

*A backup without history (the default).* The etag in the file says which version the file's content came from. Coffer has that version in its history, so a restore can tell three cases apart: a file nobody edited while the store moved on, a file edited from the store's newest version, and a file edited from a version the store has since replaced. Only the last is a conflict.

| The store has | The file's document | Result |
| --- | --- | --- |
| No such collection | any | The collection is created, which needs `admin`. With `no_create` the restore stops instead. A dropped collection is never restored into: the restore stops |
| No such document, and never had | any | Created |
| The same content as its newest version | any | Unchanged |
| Other content | The same content as the version its etag names: nobody edited the file, and the store has moved on (or deleted the document) | **The store is newer.** Left alone, and reported |
| Other content | Edited, and its etag names the store's newest version | A new version on top |
| Other content, or a deleted document | Edited, and its etag names an older version; or its etag names no version of this store; or it has no etag | **A conflict. The whole restore stops and writes nothing**, with a report that names each such document |

`skip_existing` leaves every existing document alone and counts none of them as a conflict. `force` writes the file's content on top of a conflicting document; the version it covers stays in history. A restore needs `write` on every document it touches. A restore ignores the file's `writer_id`, since an id from another store could name a different token here, or none: a version loaded by a restore has a null `writer_id` and keeps the file's `writer` label as text.

*A backup with history (needs `admin`).* A backup with history is always available as a read-only copy. Loading one is specified here and not built yet (section 12); these are its rules:
- A document that does not exist in the target is created with all its versions, keeping their numbers, etags, times and writers' labels. The tokens that wrote them need not exist in the target, so the label is kept as plain text.
- A document whose target history is the beginning of the backup's (the same etag at every version number up to the target's newest) gets the missing newer versions appended. If the backup's history is instead the beginning of the target's, the backup is older and there is nothing to do for that document.
- **Any other document, whose history differs from the backup's, is a conflict, and the whole restore stops** with a report that names each document and the first version where the two histories differ. Nothing is merged and nothing is written. The operator then decides what to do. The ways out are: take a fresh backup, reconcile the documents offline and restore the result without history; or, when the old history really is to be replaced, an admin removes it in SQL on the server and the backup is restored into the empty path. Dropping the collection does not help, because a drop keeps history.

The answer is a report: collections created, documents created, updated, unchanged, skipped and in conflict. `dry_run` produces the same report and writes nothing.

**Uses.** Loading a first set of documents; taking a snapshot of a collection into a git repository; moving a dataset to another Coffer; and a full copy, with history, for safekeeping alongside the database's own backups.

**Directory form, for a git repository.** The command line tool can also write one file per document, mirroring the path (the document `games/sheets/alice` becomes a file of that name with `.json` added), holding only the document body, plus one index file at the top of the folder (named `coffer-backup`, with `.json` added) that records each document's version and etag. Git then shows clean diffs. Restoring from the folder follows the table above, taking each etag from the index; a file the index does not name counts as having no etag, so it can create a document but never overwrite one without `--force`. Backing up into a folder that already holds a snapshot updates the index for the paths backed up this time and keeps its other entries, and removes the file of a document that is gone from the store only when the document lies under one of those paths and the old index names the file. This form carries no history.

## 7. The database

One Postgres database. The service connects as a dedicated login.

- `collections`: `path` (primary key), `created_at`, `dropped_at`.
- `tokens`: `id`, `token_hash` (unique), `label`, `scopes` (text array), `minted_by` (a token id, empty for the first admin token), `created_at`, `expires_at`, `revoked_at`.
- `versions`: `path`, `version` (together the primary key), `write_id` (the random part of the etag), `body` (jsonb, empty for a tombstone), `kind` (`put` or `delete`), `written_at`, `token_id` (empty for a version loaded from a backup), `writer` (the token's label, kept as text so history survives a revoked token or a restore elsewhere).

**Checks and keys in the tables**, as a backstop behind the service's own checks:
- Paths follow the segment rules of section 2 (a version's path has at least two segments) and are compared byte by byte (collation `C`), so listings and prefix searches do not depend on the database's locale.
- `tokens.id` is 16 lowercase hexadecimal digits, `token_hash` 32 bytes, `label` 1 to 200 characters, and `scopes` holds at least one scope and no null.
- `versions.write_id` is 8 lowercase hexadecimal digits, `version` is at least 1, `kind` is `put` or `delete`, `body` is present exactly for a `put` and is then a JSON object.
- `tokens.minted_by` and `versions.token_id` are foreign keys to `tokens.id` (no action on delete). So a token row cannot be deleted while a version or a token it minted points at it; an abusive token is revoked, and its versions are what is deleted when room is made (section 5).

**The service's login can add rows and can change two columns, nothing more.** It gets `SELECT` and `INSERT` on the three tables, `UPDATE` on `tokens.revoked_at` only and on `collections.dropped_at` only, and no `DELETE` anywhere. The two column updates are also what lets it read a row of those tables with a row lock (`FOR SHARE`, `FOR UPDATE`), as a document write, a drop and a mint do (sections 3 and 4); Postgres allows that to a role that may update a column of the table. So even a bug or a stolen token cannot rewrite history or widen a token's scopes. The newest version of a path is the row with the highest `version`. The repository carries these grants as a SQL file that takes the login's name; the migrations are run by the database's owner, not by the service's login, and the tests run the service as a login that holds exactly these grants. A deployment must not put the login in a group or role that holds wider rights on these tables.

**One rule says what the login may be, and it is checked twice.** A migration creates the SQL function `public.coffer_login_problems(login)` (it runs with its caller's rights and a fixed `search_path`), which lists what is wrong with a login, counting rights granted to `PUBLIC`:
- a role attribute beyond `LOGIN` (superuser, `CREATEROLE`, `CREATEDB`, `REPLICATION`, `BYPASSRLS`);
- membership in any role, since a member can `SET ROLE` to a role even when it does not inherit its rights; and another role's membership in the login, since that role can `SET ROLE` to the login and read and write Coffer's tables with its rights;
- owning the database (and so, through `pg_database_owner`, the schema `public`), the schema, one of the three tables or the function itself;
- the right to create objects: `CREATE` on the database, `CREATE` on the schema `public`, or an existing schema named like the login. Each lets the login plant an object that another role's unqualified name finds first: a function in `public` that matches a call better than the catalog's, or a table in a schema that `"$user"` in the default `search_path` reads first;
- an object in the schema `public` that belongs to neither the owner of the tables nor a superuser;
- on the three tables, any right beyond `SELECT`, `INSERT` and the two column updates, and any of these missing.

The grants file grants, then calls the function, and stops with nothing changed if it lists anything. The service calls it for itself when it starts (section 8). The login also gets `EXECUTE` on the function.

**The owner runs nothing that resolves in `public` until the schema is shown clean.** Before the first migration and before the grants, a check that reads only the catalog (under the `search_path` `pg_catalog, pg_temp`, so that nothing it calls can be found in `public`) makes sure that every function (procedures and aggregates included), relation, type and operator in the schema `public` belongs to the role running it or to a superuser, and that no other role can create in `public`. Otherwise it refuses, naming what it found, and runs nothing; when the role running it is not the database's owner, it says to run it as the owner instead. A revoke does not remove an object made before it, and a function another role left in `public` can match a later unqualified call better than the catalog's own and run with the rights of whoever made the call. Objects a superuser owns are allowed, so that an extension installed in `public` does not block the set-up; the schema itself, which belongs to `pg_database_owner`, counts as the database owner's. The grants file makes the same check when it is run directly with `psql`, and `coffer_login_problems` reports such objects too (as owned by another role than the owner of the tables or a superuser), so the service's start check sees them. A superuser cannot run the migrations or the grants over objects the owner made: that would run the owner's functions with a superuser's rights. **The role that runs them is the owner**, reached in one of three ways: as the owner's own login; from a superuser session that does `SET ROLE` to the owner; or by a login that is a member of the owner without inheriting its rights, which does `SET ROLE` to the owner. A member that inherits the owner's rights can create objects in `public` that are its own, so the check refuses it; its message names that membership and says to grant it `WITH INHERIT FALSE` (on Postgres 15, to make the member `NOINHERIT`) and to `SET ROLE`, since revoking `CREATE` would not take that right away.

**What commits after the check cannot be picked either: the migrations name everything in full.** A creation begun while another role could still create in `public`, and committed after the check (from an open or a prepared transaction), is not in the catalog when the check reads it. So every script the migration runner runs uses the `search_path` `pg_catalog, pg_temp`, as the grants file does, and every object in `public` that a migration creates or names is written in full (`public.tokens`). No unqualified function, operator or type in them can then resolve in `public`, whatever is planted there and whenever it commits: functions and operators are never looked up in `pg_temp`, and `pg_temp` is the session's own. A migration that leaves a name unqualified fails loudly: a new table would go into `pg_catalog`, which is refused, and one of Coffer's is not found. Once a release is deployed, its migrations are frozen; a schema change is a new migration.

**The owner never uses an object in `public` that it did not just create itself or has not just verified it owns, in the same transaction.** Naming objects in full stops a plant from being picked instead of a catalog object; it does nothing against a plant made under the very name the owner uses, such as a view called `public.schema_migrations` that runs its maker's code when the owner reads it. So:
- The migration runner decides from the catalog whether its bookkeeping table exists. When it is missing, the runner creates it with a plain `create table`, so a plant under that name makes the run fail. When it exists, the runner uses it only if the catalog shows an ordinary table owned by the role running the script, with no rule, trigger, row security or child table. That check runs in the same transaction as the reads and writes that follow, in every transaction that uses the table.
- The grants call `public.coffer_login_problems(name)` only once the catalog shows, in the same transaction, that the function with exactly that signature belongs to the role running them, and they grant only on the three tables that the catalog shows belong to it.
- No migration and no SQL the runner sends uses `if not exists` or `or replace`, which would skip over, or replace, an object someone else made under the expected name; a test fails if one does.
- A later migration's use of the three tables, `alter table public.tokens …` say, is covered by the check of `public` at the start of the run, which refuses any object there that belongs to neither the role running it nor a superuser. An object of the owner cannot change hands afterwards, since only its owner can drop or rename it. What remains is a creation committed after the check under a new name, and a migration that makes a new object creates it plainly, so such a plant makes it fail.
- Every statement of the runner and the grants waits for a lock at most 30 seconds (`lock_timeout`). A plant still uncommitted when the runner creates the same name makes the runner wait: the run fails if the plant commits, goes on if it rolls back, and gives up with a message that names the likely cause (an unfinished or prepared transaction) if neither happens in time.

**The tables live in the schema `public`.** Every session of the service uses the `search_path` `public, pg_temp`, so neither a schema named like the login nor a temporary table can stand in for a table.

## 8. Running it: settings, two instances, a public deployment

**What the service needs.** Python 3.9 or later with `psycopg`, Postgres 15 or later, a database whose encoding is `UTF8` prepared with the migrations and the grants of section 7, and a settings file. In another encoding a document holding a character outside it could not be stored, and in `SQL_ASCII` text would come back as bytes; so the service, the first admin token command and the migrations refuse a database that is not `UTF8`, saying how to create one. Every session of the service sets `client_encoding` to `UTF8`. The settings are JSON, and an unknown key is refused: the connection string (without a password; the password comes from the login's own password file), the listen address and port, whether this instance serves admin (`serves_admin`, required, with no default, so that a public instance never serves admin by omission), and the limits of section 5. Two optional settings bound the process: `pool_size` (database connections, 8 by default) and `max_connections` (requests served at once, 32 by default; one more gets 503 `busy` at once). It is one program with the standard library's HTTP server and no web framework.

**The service checks its own rights when it starts.** Before it serves anything it calls `coffer_login_problems` for its own login (which also reports objects in `public` that another role owns, section 7), and if the list is not empty it logs it and exits instead of starting. So a right granted after the grants file ran, to the login or to `PUBLIC`, or default privileges that gave the login rights on the tables when the migrations made them, stop the next start rather than going unnoticed. The check needs the database: the service waits for it up to 30 seconds and does not start without it.

**The first admin token** is made by a command run on the server, against the database, not through the API (section 3). It makes the same check of the login first.

**Admin power can be kept on a private network: run the same program twice.** An instance has a setting that says whether it serves admin.
- The *public instance* does not: it refuses any token with the `admin` scope (403 `admin_not_served`). Nothing else differs. Every call that needs admin (collections, a restore that creates a collection or loads history, a backup with history) then answers 403 there to any token, and everything a `mint`, `write` or `read` token may do works.
- The *admin instance* serves everything and listens only on a private address.

So an admin token that leaks is useless from the internet. Two instances rather than one program with two sockets, because the public one must be able to start when the private network's address is not up, and because a request's instance is then a fact of the process, not something read from the request. A local trial runs one instance that serves admin. The write limit of section 5 is counted in each instance separately.

**In front of a public instance** put a reverse proxy that ends TLS, limits how long a request's headers and body may take, and caps the request body (a little above the document limit on the document calls, and the restore limit on the restore call). Back the database up. The service logs one line per request (method, route, status, the token's id and label, duration) and never a token, a document's body or a connection string.

## 9. The command line tool

**The command line tool.** A single standard-library Python script, `coffer`. It reads the address and a token from `~/.config/coffer/config` or the environment (`COFFER_URL`, `COFFER_TOKEN`), and never prints the token. Admin commands are pointed at the admin instance (section 8).

```text
coffer collections create games/sheets
coffer collections drop games/sheets      coffer collections undrop games/sheets
coffer tokens mint --label "Alice's sheet" --scope write:games/sheets/alice
coffer tokens ls               coffer tokens revoke <id>
coffer ls games/sheets    coffer get <path> [--meta]
coffer put <path> file.json (--if-match <etag> | --create | --force)
coffer rm <path> --if-match <etag>
coffer history <path>          coffer restore-version <path> <version>
coffer backup games/sheets [more paths] -o backup.json [--history]
coffer backup games --dir ./snapshot
coffer restore backup.json [--dry-run] [--skip-existing] [--no-create] [--force]
coffer restore --dir ./snapshot
```

- **`coffer put` never guesses the version.** It needs `--if-match` with the etag the content was edited from (`coffer get --meta` prints it), `--create` for a new document, or `--force` to write on top of whatever is there (it reads the current etag and sends that). Otherwise a person or an agent who read a document, edited it for some minutes and put it back would silently cover a save made in between.
- `restore-version` puts one document's older version back as a new version. `restore` loads a whole backup file.

**How the tool behaves** (choices made in step 4 where this section had been silent). The tool is the file `bin/coffer` in the repository, an executable script for Python 3.9 or later that uses the standard library only and does not import the service; it is installed by copying that one file onto the `PATH`.

*The configuration and the token.*
- **The config file** is JSON, with no key given twice and no key the tool does not know: `{"default": "<name>", "servers": {"<name>": {"url": "...", "token": "..."}}}`. A server profile holds `url` and `token`, and may hold `ca_file`, `timeout` (seconds) and `plain_http`. Several profiles let one file hold, say, a public and an admin instance; admin commands are pointed at the admin one with `--server`.
- **Which address and token are used.** The profile named by `--server NAME`; else the environment pair `COFFER_URL` and `COFFER_TOKEN` when either is set; else the file's `default`. **An address and a token always come from one source**: one of the pair without the other is refused, so a token from the file is never sent to an address from the environment.
- **The file must be private.** The tool refuses a config file that is not a regular file, that another user owns, or that other users can read or change (any group or other permission bit), as ssh does with its keys, and says to `chmod 600` it. It opens the file without following a symbolic link and without waiting on a named pipe. Windows has no such mode bits, so there the check is not made and the file's folder must be kept private. The README says to create the file private from the start (a folder of mode 700, the file written under `umask 077`), since writing it and then changing its mode leaves a moment when it is readable.
- **A message about the configuration never quotes a value from the file** (it names the key that is wrong), since a mistaken file might hold a token in any place.
- **The token is never on the command line**: there is no `--token` option, since arguments are visible to other users in the process list and stay in the shell's history, and an argument that holds a string of a token's exact form (`coffer_` and 43 characters of `A-Z a-z 0-9 _ -`, not part of a longer word) is refused without being repeated. Once the profile is loaded, any argument that contains the token in use anywhere, glued to other text (a label, a path, a scope, an etag), is refused too, before anything is sent, so the token can never be stored as a label or a path. The tool checks the token's form (`coffer_` and 43 characters) before sending it, so nothing in it can break into the request's headers.
- **The token is never printed**, in no output, message or error. **Standard output is exactly the server's value, or nothing**: when what a command would print holds the token in use (a document someone stored it in, an answer that echoes it), none of it is printed, the tool exits 6 and says on standard error that the answer holds the token it is using and that a token stored in a document should be revoked. It never prints a document altered. Standard error replaces the token in use, and anything of a token's form (`coffer_` and 43 token characters) wherever it occurs, even glued to other text, with `[token]`. The exit-6 message names where the token was found (the document's content, a label, a writer's label). An unexpected exception prints only its type and the line of the tool where it was raised, never its message or a traceback, and exits 1; an answer the tool cannot use is exit 5, never reported as a bug. There is no debug or verbose option. The tool writes no file.
- **A newly minted token** is the one secret the tool prints: once, alone on standard output, so it can be piped. Its id, label, scopes and the expiry the server set go to standard error (as JSON with `--json`, without the secret). An answer whose "new" secret is the token in use is refused, not shown. If the secret cannot be written (standard output closed), the token exists and its secret is lost: the tool exits 7 and prints the token's id with the command to revoke it.
- **A standard output that cannot be written** (closed when the tool starts, a full disk, a file that may not grow) is exit 8 with a message that says so; a pipe closed by its reader (`coffer history | head`) is success.

*Where the token goes.*
- **Only to the configured address.** The tool speaks HTTP with the standard library's `http.client`: it follows no redirect (a 3xx answer is an error that names the status, not the target), and it uses no proxy, whatever `HTTP_PROXY`, `HTTPS_PROXY` or the system says.
- **TLS certificates and host names are always verified**, with TLS 1.2 or later, and nothing turns verification off. The context is never more permissive than the standard library's default: from Python 3.13 on it adds the default's `VERIFY_X509_STRICT` and `VERIFY_X509_PARTIAL_CHAIN`, and a test compares it with `ssl.create_default_context()` field by field (options, verify flags, verify mode, host name check, minimum version), so a Python whose default becomes stricter makes that test fail. A system without trusted authorities at the default place is reported as that, not as a `ca_file` problem. The trusted authorities are the system's, read from the place compiled into Python's OpenSSL (on Windows, the system store), or, when a profile gives `ca_file`, that file alone: it is then the only authority trusted for that server (for an instance with a private authority). `ca_file` must be an absolute path (or start with `~/`), so that it is never read from whatever folder the tool runs in.
- **No environment variable changes where the token goes or what is trusted.** The tool builds its TLS context itself rather than with `ssl.create_default_context`, so: `SSLKEYLOGFILE` is not read (that function would write every session's keys to the named file, letting captured traffic, token included, be decrypted); `SSL_CERT_FILE` and `SSL_CERT_DIR` are not read (they would add trust exactly as a planted `ca_file` would); `PYTHONHTTPSVERIFY` and `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` are read only by `urllib`, which the tool does not use; `http.client` reads no environment variable (its debug output is a code setting the tool never turns on). What the tool cannot control, and does not try to: variables that run code or reconfigure libraries before the tool starts (`PYTHONPATH`, `PYTHONSTARTUP`, `OPENSSL_CONF`, `LD_PRELOAD` and the like), and the resolver's own settings (such as `HOSTALIASES` or `RES_OPTIONS`). Whoever sets those already controls the process; TLS still verifies the name in the address, so a redirected lookup reaches no one who can read the token over https. `HOME` decides where the config file is read from.
- **Plain `http://`** is allowed to a loopback address (`localhost`, 127.0.0.0/8, `::1`) only, unless a profile of the config file says `"plain_http": true`. That key exists for an admin instance on a private address reached over a network that is already encrypted (a VPN): it allows `http://` to that profile's address, whatever it is, and on every run that uses it the tool says on standard error that the token is being sent without TLS to that host, which is safe only when the path is otherwise encrypted. It cannot come from the command line or the environment pair, which stay https or loopback, and a profile that has it with an `https://` address is refused, so the key can never weaken an https profile. No address range is guessed to be private.
- **Every request has a deadline that holds whatever blocks**: the name lookup, the connection, the TLS handshake, an answer that drips in, a server that never answers. The whole request and its answer must arrive within 30 seconds (the service's own request deadline), or the profile's `timeout`, or `--timeout`; otherwise the tool exits 4 at the deadline. For a write (anything but a read) the message adds that the request may still have reached the server and taken effect, and to check (for a document, `coffer get --meta`) before retrying. The request runs in a worker thread that the tool waits for at most that long (a name lookup cannot be interrupted, so a deadline kept by the socket alone would not hold); at the deadline the connection is shut down, and each socket operation of the worker also times out on its own, so the worker ends as well. Nothing is retried automatically, a 429 or a 412 included.

*Writes never guess the version.*
- `put` needs exactly one of `--if-match`, `--create` and `--force`; `rm` needs `--if-match`. `--force` reads the newest version (a tombstone included, from the history) and sends `If-Match` on its etag, or `If-None-Match: *` when the document is missing or deleted, so a write that lands between its read and its write still fails with 412; it is not retried, since a retry would cover that write unseen.
- **`restore-version <path> <N>`** reads the newest version, then version N, and writes N's body on top, naming the newest version as `--force` does; a 412 is not retried. (a) When N is the newest version, nothing is written and the tool says so. (b) When version N is a tombstone, it refuses and points to `coffer rm --if-match`. (c) When the newest version is a tombstone, the document is created again with N's body (`If-None-Match: *`), and the tool says it had been deleted. (d) Otherwise N's body goes on top with `If-Match`. It writes even when N's content equals the newest content, so history shows the restore.
- **The file given to `put`** (`-` for standard input) is checked before anything is sent: UTF-8 without a byte order mark, valid JSON (NaN and Infinity are not), an object, and not holding the token in use (a usage error: a token stored in a document is exposed to everyone who can read it). It is sent as compact UTF-8 (section 10) with its numbers spelt exactly as in the file (never converted to a float or an integer), its keys in their order, and a key given twice kept as it is, for the service to refuse: the tool never merges or drops one.

*Output.*
- Human-readable by default, on standard output; messages on standard error. `--json` prints the server's answer as JSON with the same value (indented, numbers as they came), never its raw bytes. `get` prints the document's body alone, indented, so it can be redirected to a file, edited and put back; `get --meta` prints the path, version, etag, time, writer and writer's id. `history` and `tokens ls` follow the pages to the end; `--limit N` stops after N entries (cutting a page that holds more than was asked for), and with `--json` the pages come as one answer whose `next` says where to go on. **Paging cannot run away**: the answer is unusable (exit 5) when an entry repeats one already read, or, in a history (newest first), is not lower than the one before; when a page holds no entry but has a `next`; when `next` is not the key of the page's last entry; or when a list passes 100,000 entries, the ceiling whatever `--limit` says (a larger `--limit` does not lift it).
- The options `--server`, `--json` and `--timeout` go before the command, after it, or between `collections` or `tokens` and its action; `--server` and `--timeout` may each be given once, and no option may be abbreviated.
- **An answer is checked before it is used**: one JSON object with no key given twice, nested at most 128 deep, at most 64 MiB, and with the fields a command relies on (a version number, an etag, a token id, a list) of the right form; otherwise exit 5. A file given to `put` is read up to 64 MiB, the largest document the service can be set to take.
- **Text from the server is printed safely.** Every label, path, message and other string, in human output and in `--json` alike, goes through one escaping function, which writes as `\uXXXX` every character that is, by its Unicode category, a control (C0, DEL and C1), a format character (bidirectional overrides, zero-width), a surrogate, private use, unassigned, or a separator other than the ASCII space (line and paragraph separators, the no-break and other wide spaces), and every code point Unicode lists as default-ignorable, whatever its category (variation selectors, the Hangul fillers, the combining grapheme joiner), and the Braille blank. A backslash is written `\\`. So no text can move the cursor, clear the screen, hide itself or fake a line of output. In JSON the value stays the same. In a table every cell but the last has its spaces escaped too, and the column of free text (a label, a writer) is last, so no text can spill into a column of fixed meaning.
- **A version conflict** shows the current version, etag, time, writer and writer's id from the 412's `current`, never a body; a 429 shows the seconds `Retry-After` asks for; a 404 `deleted` shows the tombstone's version and etag.
- **Exit codes**: 0 success (also when standard output closes early, as in `coffer history | head`); 1 a bug in the tool; 2 a usage error (the arguments, or a path, scope or file checked before sending); 3 a configuration error; 4 the server could not be reached (name lookup, connection, TLS, or no whole answer within the timeout); 5 an answer that is not usable (a redirect, not JSON, malformed, an unexpected status, 500); 6 the answer holds the token in use, so nothing was printed; 7 a token was minted but its secret could not be written (revoke it); 8 standard output could not be written (closed, disk full, file too large); 10 a request the server found malformed (400, 411, 428); 11 unauthorized (401); 12 forbidden (403, `admin_not_served` included); 13 not found (404, every kind); 14 version conflict (412); 15 a collection conflict (409); 16 too large (413); 17 rate limited (429); 18 database full (507); 19 busy or unavailable (503, 408); 130 interrupted (Ctrl-C). `coffer --help` and the README list them, and a test checks both lists against the tool.
- **Checks before sending** are made only for a clearer message: a path against section 2's rules (two segments or more for a document), a scope, an etag, a version, a token id and an expiry. Nothing is corrected silently, and the service remains the judge. `--expires` takes an RFC 3339 time with its zone, passed on as written, or `<n>d`, `<n>h` or `<n>m` from now, computed in UTC and shown before sending; the tool prints the expiry the server set and says so when it is an earlier moment than the one asked for (compared as moments, not as text).

**Existing tools, and why this is not one of them.** There is no standard for a store with path-scoped tokens, so each of these covers only part of it:
- **curl, `xh`, httpie:** enough for get, put and delete against this API. The tool above is a thin layer over the same calls.
- **Bruno, Insomnia, Postman:** desktop clients for trying the calls.
- **CouchDB** is the closest existing product: a document store over HTTP with revisions and a web page. It has no path-scoped tokens and no history that nobody can rewrite, and it is another service to run.
- **PostgREST** turns tables into a REST API with no code, but its token and conflict rules would still need custom work here.

The standards followed are plain HTTP ones: `ETag` with `If-Match` and `If-None-Match` for conflicts (RFC 9110, section 13, except that a weak etag is accepted in `If-Match`, section 5), and the `Authorization: Bearer` header (RFC 6750).

## 10. Advice for pages that use Coffer

Coffer is often used from a static web page that is served next to it. What follows is advice for such a page, not part of the service.

- **Serve the page from the same hostname as the API.** The service sends no CORS headers, so a page elsewhere cannot call it from a browser.
- **Pass a token to a page in the address's fragment** (the part after `#`), which a browser never sends to a server or its logs. Keep it in the browser's local storage and take it out of the address bar, so copying the address does not copy the token. A cookie would be sent with every request, including those for static files.
- **Never turn a document's content into markup.** Pages on one hostname share one browser storage, so a script that ran in any of them could read every token kept there, and whoever may write a document can put any text in it. Put text from a document or a token's label on the page only as text or as a field's value, and serve the pages with a content security policy that lets them run only their own script and talk only to their own hostname.
- **Keep the etag and the content the page loaded** (its base). Send the etag in `If-Match` when saving, and on a 412 show the user what changed instead of overwriting. Compare documents as values, not as text: Coffer does not keep key order (section 2).
- **Send compact UTF-8 JSON.** A document must fit the size limit as sent as well as stored (section 2), so a serialiser that escapes non-ASCII characters (`\u00e9` for `é`) or pretty-prints can take a document near the limit over it on the bytes sent. What a read returns can always be sent back as it is.
- **Keep the keys the page does not know** when it saves a document, so an older copy of the page does not drop fields a newer one added.
- **Read the etag from the JSON**, not from the `ETag` header, which a proxy may rewrite (section 5).

## 11. What it does not do

- No point-in-time recovery beyond the history table and the database's own backups.
- No live syncing between clients and no push notifications.
- No checks on what is inside a document.
- No password sign-in and no accounts: a token is the only credential.
- No hard delete over the API. Removing history is done by an admin in SQL.

## 12. Build order and what is built

Each step is one pull request. This list is kept true as steps land.

1. **Skeleton and tokens** (built): settings, the server, the database tables with their grants, the migration runner, the test harness with its throwaway database, `GET /v1/health`, the first admin token command, token checking (with the minter rule), `GET /v1/whoami`, and the scope rules of section 3. Also the setting that says whether an instance serves admin, with its refusal of admin tokens (403 `admin_not_served`, section 8), brought forward from step 3 so that the token check is whole in one place. The limits of section 5 are settings already; they are enforced from step 2.
2. **Collections and documents** (built): creating, dropping and undropping collections; get, put, delete, listing and history of documents; etags and the version check with its race; the fixed order of checks, the error codes and the limits of section 5. The choices this step made where the design had been silent are written into sections 2, 5, 6, 7, 8 and 10: what a document may hold and what its size measures, the answers and error codes, paging of history, the conditional headers, how refused writes count, how the migrations name things, and the database's encoding.
3. **Minting and instances** (built): minting, listing and revoking tokens with the `mint` rules and the minter rule; the public and the admin instance (the setting and the refusal of admin tokens are built in step 1). The choices this step made where the design had been silent are written into sections 3, 5 and 7: what a mint may ask for and that no collection is looked at, the second judgement of the minter under a row lock, how expiry is capped and written, what a listing shows and how it is paged, the answers of a revocation, the step-4 check of the token calls, that revoking is neither counted nor refused when the database is full, that every minter's expiry (an admin's too) caps what it mints, that a revocation reads the clock only once it holds the row, that a label holds no format character, that a token which could never be accepted is not minted, and that every version shows its writer's id (`writer_id`, sections 4 and 5) as well as its label. Also, for the migrations: a member of the database's owner that inherits its rights is refused with advice that names the membership (section 7).
4. **Backup, restore and the tool** (being built): backup with and without history, restore without history, and the `coffer` command line tool with `restore-version` and the directory form. The tool is built (`bin/coffer`) with every command of section 9 except `backup` and `restore`; the choices it made where section 9 had been silent are written there (the config file and its profiles, where the token may go, `put --force` and `restore-version`, output, escaping and exit codes).
5. **Loading a backup with history** (not built, and not scheduled: section 6 has its rules).
