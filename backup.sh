#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -f "$SCRIPT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/.env"
  set +a
fi

COOKIE_FILE="${COOKIE_FILE:-$SCRIPT_DIR/cookies.txt}"
LIBRARY_PATH="${LIBRARY_PATH:-$SCRIPT_DIR/library}"

exec "$SCRIPT_DIR/.venv/bin/manning-dl" \
  --cookie-file "$COOKIE_FILE" \
  --library-path "$LIBRARY_PATH" \
  --skip-existing \
  "$@"
