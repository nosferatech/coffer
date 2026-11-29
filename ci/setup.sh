#!/usr/bin/env bash
# What CI runs before ci/check.sh: install the Python dependencies of the service, and on Linux the Postgres server
# binaries if no install has them. The tests find the binaries themselves (see CLAUDE.md, "Commands").
set -euo pipefail
cd "$(dirname "$0")/.."

python -m pip install --require-hashes --only-binary=:all: -r requirements.txt

if [ -z "${PG_BIN:-}" ] && [ "$(uname -s)" = Linux ] && ! ls /usr/lib/postgresql/*/bin/postgres >/dev/null 2>&1; then
  echo "setup: no Postgres server binaries under /usr/lib/postgresql; installing the postgresql package"
  sudo apt-get update -q
  sudo apt-get install -y -q --no-install-recommends postgresql
fi
