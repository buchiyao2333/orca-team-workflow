#!/usr/bin/env bash
set -eu
if ! command -v python >/dev/null 2>&1; then
  printf '%s\n' 'Python 3.10+ is required' >&2
  exit 2
fi
base=$(cd -- "$(dirname -- "$0")" && pwd -P)
exec python -B "$base/scripts/init_workspace.py" "$@"
