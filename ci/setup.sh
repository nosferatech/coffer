#!/usr/bin/env bash
# What CI runs before ci/check.sh: install the Python dependencies of the service, if it has any yet.
# The Postgres server binaries are found by the tests themselves (see CLAUDE.md, "Commands").
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f requirements.txt ]; then
  python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
else
  echo "setup: no requirements.txt yet, nothing to install"
fi
