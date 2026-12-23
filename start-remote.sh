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
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

if [[ -z "${WHATSAPP_MCP_OAUTH_PASSWORD:-}" ]]; then
  echo "ERROR: Set WHATSAPP_MCP_OAUTH_PASSWORD (min 8 chars) in $LOCAL_DIR/.env" >&2
  exit 1
fi

# Validate the virtual environment before starting a tunnel. Never silently
# fall back to a different Python when the dedicated interpreter was installed.
if [[ -d "${WHATSAPP_MCP_RUNTIME_DIR:-$HOME/.local/share/whatsapp-mcp/runtime}" ]]; then
  "$ROOT_DIR/scripts/ensure-fda-python.sh" --check >/dev/null
fi
if [[ ! -x "$ROOT_DIR/.venv/bin/python" ]]; then
  echo "Missing virtual environment. Run ./scripts/ensure-fda-python.sh first." >&2
  exit 1
fi

PORT="${WHATSAPP_MCP_PORT:-8765}"
TUNNEL_MODE="${WHATSAPP_MCP_TUNNEL:-cloudflare}"
# Existing installs that never set WHATSAPP_MCP_TUNNEL still use ngrok + PUBLIC_URL.
# Prefer Cloudflare when a connector token is present; otherwise keep ngrok working.
if [[ -z "${WHATSAPP_MCP_TUNNEL:-}" ]]; then
  if [[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
    TUNNEL_MODE="cloudflare"
  elif command -v ngrok >/dev/null 2>&1; then
    TUNNEL_MODE="ngrok"
  fi
fi
export WHATSAPP_MCP_OAUTH_STATE_DB="${WHATSAPP_MCP_OAUTH_STATE_DB:-$LOCAL_DIR/oauth_state.sqlite}"
export WHATSAPP_MCP_AUDIT_LOG_DB="${WHATSAPP_MCP_AUDIT_LOG_DB:-$LOCAL_DIR/audit_log.sqlite}"
export WHATSAPP_MCP_MEDIA_KEY_FILE="${WHATSAPP_MCP_MEDIA_KEY_FILE:-$LOCAL_DIR/media_signing.key}"

TUNNEL_PID=""
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
  fi
  if [[ -n "$TUNNEL_PID" ]]; then
    kill "$TUNNEL_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

start_cloudflare_tunnel() {
  if [[ -z "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
    echo "ERROR: Cloudflare is the default tunnel. Set CLOUDFLARE_TUNNEL_TOKEN in $LOCAL_DIR/.env" >&2
    echo "       Create a named tunnel in your own Cloudflare Zero Trust dashboard, then paste the" >&2
    echo "       connector token (and set WHATSAPP_MCP_PUBLIC_URL to your hostname)." >&2
    exit 1
  fi
  if [[ -z "${WHATSAPP_MCP_PUBLIC_URL:-}" ]]; then
    echo "ERROR: Set WHATSAPP_MCP_PUBLIC_URL to your Cloudflare hostname (e.g. https://wa.example.com)" >&2
    exit 1
  fi
  if ! command -v cloudflared >/dev/null 2>&1; then
    echo "ERROR: cloudflared not found. Install it (brew install cloudflared) and re-run." >&2
    exit 1
  fi
  cloudflared tunnel --no-autoupdate run --token "$CLOUDFLARE_TUNNEL_TOKEN" \
    >"$LOCAL_DIR/cloudflared.log" 2>&1 &
  TUNNEL_PID=$!
}

start_ngrok_tunnel() {
  if ! command -v ngrok >/dev/null 2>&1; then
    echo "ERROR: WHATSAPP_MCP_TUNNEL=ngrok but ngrok is not installed." >&2
    exit 1
  fi
  if [[ -n "${WHATSAPP_MCP_PUBLIC_URL:-}" ]]; then
    DOMAIN="${WHATSAPP_MCP_PUBLIC_URL#https://}"
    DOMAIN="${DOMAIN#http://}"
    DOMAIN="${DOMAIN%%/*}"
    ngrok http --url="$DOMAIN" "$PORT" --log=stdout >"$LOCAL_DIR/ngrok.log" 2>&1 &
  else
    ngrok http "$PORT" --log=stdout >"$LOCAL_DIR/ngrok.log" 2>&1 &
  fi
  TUNNEL_PID=$!

  # Wait for ngrok's local API to report the live HTTPS URL (needed when using ephemeral domains)
  PUBLIC_URL=""
  for _ in {1..50}; do
    if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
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
}

case "$TUNNEL_MODE" in
  cloudflare|cf)
    start_cloudflare_tunnel
    # Named tunnels use the hostname you configured; require it up front.
    PUBLIC_URL="${WHATSAPP_MCP_PUBLIC_URL%/}"
    # Give cloudflared a moment to connect before starting the origin.
    sleep 1
    if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
      echo "ERROR: cloudflared exited unexpectedly. Check $LOCAL_DIR/cloudflared.log:" >&2
      tail -n 30 "$LOCAL_DIR/cloudflared.log" >&2 || true
      exit 1
    fi
    TUNNEL_LOG="$LOCAL_DIR/cloudflared.log"
    TUNNEL_NAME="cloudflared"
    ;;
  ngrok)
    start_ngrok_tunnel
    PUBLIC_URL="${WHATSAPP_MCP_PUBLIC_URL%/}"
    TUNNEL_LOG="$LOCAL_DIR/ngrok.log"
    TUNNEL_NAME="ngrok"
    ;;
  none|off|local)
    if [[ -z "${WHATSAPP_MCP_PUBLIC_URL:-}" ]]; then
      echo "ERROR: Set WHATSAPP_MCP_PUBLIC_URL even when WHATSAPP_MCP_TUNNEL=none" >&2
      echo "       (needed for OAuth issuer / signed media URLs), or use cloudflare/ngrok." >&2
      exit 1
    fi
    PUBLIC_URL="${WHATSAPP_MCP_PUBLIC_URL%/}"
    TUNNEL_LOG=""
    TUNNEL_NAME="(external / none)"
    ;;
  *)
    echo "ERROR: Unknown WHATSAPP_MCP_TUNNEL='$TUNNEL_MODE' (use cloudflare, ngrok, or none)" >&2
    exit 1
    ;;
esac

export WHATSAPP_MCP_PUBLIC_URL="$PUBLIC_URL"

echo "================================================================"
echo "WhatsApp MCP (OAuth 2.1) is live!"
echo "  MCP URL:      ${PUBLIC_URL}/mcp"
echo "  Dashboard:    http://127.0.0.1:${PORT}/  (localhost only — copy MCP name/URL/passphrase)"
echo "  Activity Log: http://127.0.0.1:${PORT}/logs  (localhost only)"
echo "  Health:       ${PUBLIC_URL}/health"
echo "  Public UI:    dashboard and viewers are local only"
echo "  Tunnel:       ${TUNNEL_NAME}"
echo "  OAuth state:  ${WHATSAPP_MCP_OAUTH_STATE_DB}"
echo "  Audit log DB: ${WHATSAPP_MCP_AUDIT_LOG_DB}"
if [[ -n "$TUNNEL_LOG" ]]; then
  echo "  Tunnel logs:  ${TUNNEL_LOG}"
fi
echo "  (Press Ctrl-C to stop whatsapp-mcp${TUNNEL_PID:+ and the tunnel})"
echo "================================================================"

"$ROOT_DIR/.venv/bin/python" -I -m whatsapp_mcp --transport streamable-http --host 127.0.0.1 --port "$PORT" &
SERVER_PID=$!
wait "$SERVER_PID"
