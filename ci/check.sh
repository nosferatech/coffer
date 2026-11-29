#!/usr/bin/env bash
# The whole check: the one CI runs, and the one to run before a pull request.
# It ends with one verdict line, "check: OK" or "check: FAILED", so a missing line means it did not finish.
set -uo pipefail
cd "$(dirname "$0")/.."

# CI's setup-python provides `python`; some machines have only `python3`.
PYTHON=python
command -v python >/dev/null 2>&1 || PYTHON=python3

status=0
if [ -d tests ]; then
  "$PYTHON" -m unittest discover -s tests -v || status=1
else
  echo "check: no tests/ folder yet"
fi

if [ "$status" -eq 0 ]; then
  echo "check: OK"
else
  echo "check: FAILED"
fi
exit "$status"
