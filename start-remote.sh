#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

LOCAL_DIR="$ROOT_DIR/local"
mkdir -p "$LOCAL_DIR"
chmod 700 "$LOCAL_DIR"

ENV_FILE="$LOCAL_DIR/.env"
if [[ ! -f "$ENV_FILE" && -f "$ROOT_DIR/.env" ]]; then
  ENV_FILE="$ROOT_DIR/.env"
fi

if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

if [[ -z "${WHATSAPP_MCP_OAUTH_PASSWORD:-}" ]]; then
  echo "ERROR: Set WHATSAPP_MCP_OAUTH_PASSWORD (min 8 chars) in $LOCAL_DIR/.env" >&2
  exit 1
fi

PORT="${WHATSAPP_MCP_PORT:-8765}"
export WHATSAPP_MCP_OAUTH_STATE_DB="${WHATSAPP_MCP_OAUTH_STATE_DB:-$LOCAL_DIR/oauth_state.sqlite}"
export WHATSAPP_MCP_AUDIT_LOG_DB="${WHATSAPP_MCP_AUDIT_LOG_DB:-$LOCAL_DIR/audit_log.sqlite}"
export WHATSAPP_MCP_MEDIA_KEY_FILE="${WHATSAPP_MCP_MEDIA_KEY_FILE:-$LOCAL_DIR/media_signing.key}"

NGROK_PID=""
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
  fi
  if [[ -n "$NGROK_PID" ]]; then
    kill "$NGROK_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

# Start ngrok first so we know the exact public HTTPS URL (static or ephemeral)
if [[ -n "${WHATSAPP_MCP_PUBLIC_URL:-}" ]]; then
  DOMAIN="${WHATSAPP_MCP_PUBLIC_URL#https://}"
  DOMAIN="${DOMAIN#http://}"
  DOMAIN="${DOMAIN%%/*}"
  ngrok http --url="$DOMAIN" "$PORT" --log=stdout >"$LOCAL_DIR/ngrok.log" 2>&1 &
  NGROK_PID=$!
else
  ngrok http "$PORT" --log=stdout >"$LOCAL_DIR/ngrok.log" 2>&1 &
  NGROK_PID=$!
fi

# Wait for ngrok's local API to report the live HTTPS URL
PUBLIC_URL=""
for _ in {1..50}; do
  if ! kill -0 "$NGROK_PID" 2>/dev/null; then
    echo "ERROR: ngrok exited unexpectedly. Check $LOCAL_DIR/ngrok.log:" >&2
    tail -n 20 "$LOCAL_DIR/ngrok.log" >&2 || true
    exit 1
  fi
  PUBLIC_URL="$(python3 - <<'PY' 2>/dev/null || true
import json, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=1) as resp:
        data = json.load(resp)
    for t in data.get("tunnels", []):
        url = t.get("public_url", "")
        if url.startswith("https://"):
            print(url.rstrip("/"))
            break
except Exception:
    pass
PY
)"
  if [[ -n "$PUBLIC_URL" ]]; then
    break
  fi
  sleep 0.25
done

if [[ -z "$PUBLIC_URL" ]]; then
  echo "ERROR: Timed out waiting for ngrok public URL. Check $LOCAL_DIR/ngrok.log" >&2
  exit 1
fi

export WHATSAPP_MCP_PUBLIC_URL="$PUBLIC_URL"

echo "================================================================"
echo "WhatsApp MCP (OAuth 2.1) is live!"
echo "  MCP URL:      ${PUBLIC_URL}/mcp"
echo "  Activity Log: http://127.0.0.1:${PORT}/logs (local, no login)"
echo "  Remote Log:   ${PUBLIC_URL}/logs (passphrase protected)"
echo "  Health:       ${PUBLIC_URL}/health"
echo "  OAuth state:  ${WHATSAPP_MCP_OAUTH_STATE_DB}"
echo "  Audit log DB: ${WHATSAPP_MCP_AUDIT_LOG_DB}"
echo "  ngrok logs:   ${LOCAL_DIR}/ngrok.log"
echo "  (Press Ctrl-C to stop both whatsapp-mcp and ngrok)"
echo "================================================================"

# Prefer the venv entrypoint (stable path for macOS Full Disk Access).
# `uv run` makes TCC attribute access to `uv`, which re-prompts after upgrades.
VENV_BIN="$ROOT_DIR/.venv/bin/whatsapp-mcp"
if [[ -x "$VENV_BIN" ]]; then
  "$VENV_BIN" --transport streamable-http --host 127.0.0.1 --port "$PORT" &
else
  uv run whatsapp-mcp --transport streamable-http --host 127.0.0.1 --port "$PORT" &
fi
SERVER_PID=$!
wait "$SERVER_PID"
