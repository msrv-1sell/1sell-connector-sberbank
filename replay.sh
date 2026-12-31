#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "$0")" && pwd)
python=$(command -v "${PYTHON:-python3}")
export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$project/tests"
unshare -Urn bash -c 'ip link set lo up && exec "$@"' -- "$python" -m pytest -q -p no:cacheprovider --import-mode=importlib "$project/tests"
