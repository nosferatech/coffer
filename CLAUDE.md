# CLAUDE.md: coffer

Coffer is a small versioned JSON document store: an HTTP service in front of Postgres, and a command line tool. Every change to a
document is a new version and nothing is overwritten, so any accident can be undone. Access is by tokens scoped to paths.

- `docs/design.md` is the design and the contract. Read the sections your task touches before writing code, and cite them by
  number (`design.md §5`).
- `README.md` says how to run, test and deploy it.

This is a software project: it follows `~/claude-practices/guidelines/software/Software_Practices.md` (landing by pull request,
worktrees, CI, testing).

## Rules of this repository

1. **Public and generic.** Nothing here names a particular deployment: no hostnames, no server names, no network names, no
   organisation's other projects, no person. Examples use `example.org` and `localhost`. What a deployment needs is described in
   general terms in `README.md`; the settings of a real one live elsewhere.
2. **No secret anywhere.** No token, password or connection string with a password in code, tests, fixtures, logs, examples or
   commit messages. The service never logs a token or a document's body. Tests mint their own tokens against a throwaway database.
3. **Python 3.9 to 3.14.** The service's only dependencies are `psycopg` and `psycopg-pool`, pinned with hashes in
   `requirements.txt` (compiled from `requirements.in`). The `coffer` command line tool and the migration runner use the standard
   library only. No web framework: the standard library's HTTP server.
4. **The design is the contract.** A test asserts what a sentence of `docs/design.md` promises, and says which. If the design is
   silent or wrong on something that changes behaviour, an interface or the security of the service, stop and report the question
   instead of choosing. A deviation that is agreed is written into `docs/design.md` in the same pull request.
5. **High-risk areas:** the token and scope checks, the version check and its race, the grants that keep history insert-only, and
   the limits. A change there gets a test that fails without it, and each guard is shown both refusing a bad input and letting a
   good one through.
6. **Migrations name everything in full.** They run under the `search_path` `pg_catalog, pg_temp` (`migrate.py` sets it), so
   every object in the schema `public` is written `public.<name>`; an unqualified name fails loudly instead of resolving
   to whatever another role put in `public` (`docs/design.md` §7). Objects are made with a plain `create`: never `if not
   exists` or `or replace`, which would use or replace an object someone else made under that name (a test fails on
   either). A migration is frozen once a release is deployed: change the schema with a new file in `db/migrations/`.

## Commands

- `bash ci/setup.sh`: what CI runs first (installs the dependencies; finds or installs the Postgres server binaries).
- `bash ci/check.sh`: the whole check, the one CI runs and the one to run before a pull request. It ends with one verdict line,
  `check: OK` or `check: FAILED`.
- The tests start their own throwaway Postgres cluster in a temporary folder. They need the server binaries (`initdb`, `pg_ctl`,
  `postgres`, and `psql` for the migrations) from one install: set `PG_BIN`, or have Homebrew's `postgresql@18` or
  `/usr/lib/postgresql/<version>/bin`. Run them inside a virtualenv that has `requirements.txt` installed.

## Landing

Pull requests, squash-merged, with CI's `check` job green and an independent review. Work is done in a worktree under
`~/worktrees/coffer/<name>`, never in the main checkout. Work is tracked in GitHub issues.
