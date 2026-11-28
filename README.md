# Coffer

Coffer is a small versioned JSON document store: an HTTP service in front of Postgres, and a command line tool.

- Every change to a document is a new version. Nothing is overwritten or deleted, so any accident can be undone.
- A writer says which version it started from. If someone else saved in between, the write is refused.
- Access is by tokens scoped to paths: one document, one collection or a subtree, for reading or for writing.

It is meant for small datasets that several people and programs edit, and that must have exactly one home.

**Status: being built.** The design is in [`docs/design.md`](docs/design.md); its section 12 says what works today. How to run,
test and deploy the service will be described here as the parts land.

## Licence

MIT, see [`LICENSE`](LICENSE).
