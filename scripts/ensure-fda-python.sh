#!/usr/bin/env bash
# Pin a stably named Python under ~/.local/share/whatsapp-mcp/runtime so macOS
# Full Disk Access is granted once and survives uv / Homebrew upgrades.
#
# The dialog will say "whatsapp-mcp-python" instead of "python3.11".
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

RUNTIME_ROOT="${WHATSAPP_MCP_RUNTIME_DIR:-$HOME/.local/share/whatsapp-mcp/runtime}"
RUNTIME_BIN="$RUNTIME_ROOT/bin"
RUNTIME_PY="$RUNTIME_BIN/whatsapp-mcp-python"
PY_VERSION="$(cat .python-version 2>/dev/null || echo 3.11)"

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export UV_PYTHON_PREFERENCE=only-managed

FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help)
      echo "Usage: $0 [--force]"
      echo "  Copies a uv-managed CPython into:"
      echo "    $RUNTIME_PY"
      echo "  and points .venv at it (stable Full Disk Access target)."
      exit 0
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "error: uv is required (https://docs.astral.sh/uv/)" >&2
  exit 1
fi

uv -q python install "$PY_VERSION"
SRC_PY="$(uv python find "$PY_VERSION")"
SRC_PY="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$SRC_PY")"
SRC_ROOT="$(cd "$(dirname "$SRC_PY")/.." && pwd)"

need_copy=0
if [[ "$FORCE" -eq 1 || ! -x "$RUNTIME_PY" ]]; then
  need_copy=1
else
  # Refresh runtime tree if the uv-managed source is newer / different size.
  if ! cmp -s "$SRC_PY" "$RUNTIME_PY" 2>/dev/null; then
    need_copy=1
  fi
fi

if [[ "$need_copy" -eq 1 ]]; then
  mkdir -p "$RUNTIME_ROOT"
  # Copy the whole standalone tree so relative lib/ paths keep working.
  # Same destination path every time → FDA grant stays valid across upgrades.
  rsync -a --delete \
    --exclude 'whatsapp-mcp-python' \
    "$SRC_ROOT/" "$RUNTIME_ROOT/"
  # Stably named binary (same inode content as python3.11, fixed path + clear TCC name).
  cp -f "$RUNTIME_BIN/python3.11" "$RUNTIME_PY"
  chmod 755 "$RUNTIME_PY"
  # Keep a tiny stamp for debugging.
  {
    echo "source=$SRC_PY"
    echo "copied_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    "$RUNTIME_PY" -c 'import sys; print(f"version={sys.version.split()[0]}")'
  } >"$RUNTIME_ROOT/.whatsapp-mcp-runtime"
fi

# Recreate .venv if it does not already use the pinned runtime binary.
CURRENT=""
if [[ -x .venv/bin/python ]]; then
  CURRENT="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' .venv/bin/python 2>/dev/null || true)"
fi
WANT="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$RUNTIME_PY")"

if [[ "$CURRENT" != "$WANT" ]]; then
  # Use stdlib venv: `uv venv --python` rewrites copies back to its managed python3.11 path,
  # which brings back the FDA prompt after upgrades.
  rm -rf .venv
  "$RUNTIME_PY" -m venv .venv
  uv pip install -p .venv/bin/python -e . --quiet
fi

# Sanity: shebang / symlink must resolve to the pinned binary name.
FINAL="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' .venv/bin/python)"
if [[ "$(basename "$FINAL")" != "whatsapp-mcp-python" && "$FINAL" != "$WANT" ]]; then
  echo "error: .venv still points at $FINAL (expected $WANT)" >&2
  exit 1
fi

echo "$RUNTIME_PY"
