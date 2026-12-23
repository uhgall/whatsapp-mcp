#!/usr/bin/env bash
# Keep the exact interpreter across normal installs. Replacing even a same-path
# ad-hoc signed executable can change the code identity macOS has authorized.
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
CHECK=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --check) CHECK=1 ;;
    -h|--help)
      echo "Usage: $0 [--check | --force]"
      echo "  Copies a uv-managed CPython into:"
      echo "    $RUNTIME_PY"
      echo "  --check only verifies the existing virtual environment."
      echo "  --force replaces Python and may require permission again."
      exit 0
      ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

uses_pinned_runtime() {
  [[ -x "$RUNTIME_PY" && ! -L "$RUNTIME_PY" &&
     -x .venv/bin/python && -x .venv/bin/python3 &&
     "$(realpath .venv/bin/python)" == "$(realpath "$RUNTIME_PY")" &&
     "$(realpath .venv/bin/python3)" == "$(realpath "$RUNTIME_PY")" ]]
}

check_runtime() {
  if ! uses_pinned_runtime; then
    echo "Expected .venv/bin/python and python3 to resolve to $RUNTIME_PY" >&2
    echo "Run ./scripts/ensure-fda-python.sh to repair the installation." >&2
    exit 1
  fi
  realpath "$RUNTIME_PY"
}

if [[ "$CHECK" -eq 1 ]]; then
  check_runtime
  exit 0
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "error: uv is required (https://docs.astral.sh/uv/)" >&2
  exit 1
fi

if [[ -L "$RUNTIME_PY" ]]; then
  echo "Refusing a symlink in place of the dedicated interpreter: $RUNTIME_PY" >&2
  exit 1
fi

if [[ "$FORCE" -eq 1 || ! -x "$RUNTIME_PY" ]]; then
  uv -q python install "$PY_VERSION"
  # Ignore this project's .venv, which may already point back into RUNTIME_ROOT.
  SRC_PY="$(uv python find --system --no-project --resolve-links "$PY_VERSION")"
  SRC_ROOT="$(cd "$(dirname "$SRC_PY")/.." && pwd)"
  mkdir -p "$RUNTIME_ROOT"
  if [[ "$SRC_ROOT" -ef "$RUNTIME_ROOT" || -L "$RUNTIME_ROOT" ]]; then
    echo "Use a separate, dedicated directory for the pinned runtime." >&2
    exit 1
  fi
  if [[ ! -f "$RUNTIME_ROOT/.whatsapp-mcp-runtime" && -n "$(ls -A "$RUNTIME_ROOT")" ]]; then
    echo "Refusing to overwrite an unrecognized directory: $RUNTIME_ROOT" >&2
    exit 1
  fi
  if [[ -x "$RUNTIME_PY" ]]; then
    echo "Replacing the dedicated Python. Recheck macOS access with ./install.sh --check-access." >&2
  fi
  # Copy the standalone tree so relative library paths keep working.
  rsync -a --delete \
    --exclude 'whatsapp-mcp-python' \
    "$SRC_ROOT/" "$RUNTIME_ROOT/"
  cp "$SRC_PY" "$RUNTIME_PY.new"
  chmod 755 "$RUNTIME_PY.new"
  mv -f "$RUNTIME_PY.new" "$RUNTIME_PY"
  # Keep a tiny stamp for debugging.
  {
    echo "source=$SRC_PY"
    echo "copied_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    "$RUNTIME_PY" -c 'import sys; print(f"version={sys.version.split()[0]}")'
  } >"$RUNTIME_ROOT/.whatsapp-mcp-runtime"
else
  installed="$("$RUNTIME_PY" -I -S -c 'import platform; print(platform.python_version())')"
  if [[ "$installed" != "$PY_VERSION" && "$installed" != "$PY_VERSION".* ]]; then
    echo "Pinned Python $installed does not match $PY_VERSION. Run $0 --force to upgrade." >&2
    exit 1
  fi
fi

if ! uses_pinned_runtime; then
  # Use stdlib venv: `uv venv --python` rewrites copies back to its managed python3.11 path,
  # which brings back the FDA prompt after upgrades.
  rm -rf .venv
  "$RUNTIME_PY" -I -m venv .venv
fi

# Upgrades may add dependencies without changing the pinned interpreter.
uv pip install -p .venv/bin/python -e . --quiet

check_runtime
