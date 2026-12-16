#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

LOCAL_DIR="$ROOT_DIR/local"
ENV_FILE="$LOCAL_DIR/.env"
LABEL="com.whatsapp-mcp.remote"
BACKUP_LABEL="com.whatsapp-mcp.backup"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/${LABEL}.plist"
BACKUP_PLIST_PATH="$PLIST_DIR/${BACKUP_LABEL}.plist"
UID_NUM="$(id -u)"

# Ensure common Homebrew & user binary dirs are in PATH
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

BOLD=$'\033[1m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[0;33m'
RED=$'\033[0;31m'
CYAN=$'\033[0;36m'
DIM=$'\033[2m'
RESET=$'\033[0m'

info()  { echo "${CYAN}==>${RESET} $*"; }
ok()    { echo "${GREEN}  ✓${RESET} $*"; }
warn()  { echo "${YELLOW}  !${RESET} $*"; }
err()   { echo "${RED}  ✗${RESET} $*" >&2; }

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Automated macOS installer & service manager for whatsapp-mcp.

Options:
  --status         Show LaunchAgent status, health checks, and live URLs
  --restart        Restart the background LaunchAgent service
  --uninstall      Stop and remove the LaunchAgent (preserves local/ config & logs)
  --reconfigure    Re-prompt for local/.env settings even if already configured
  --no-launchd     Install dependencies & local/.env only (skip LaunchAgent)
  --yes            Accept defaults non-interactively where possible
  -h, --help       Show this help message
EOF
}

ACTION="install"
RECONFIGURE=0
INSTALL_LAUNCHD=1
ASSUME_YES=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --status)      ACTION="status"; shift ;;
    --restart)     ACTION="restart"; shift ;;
    --uninstall)   ACTION="uninstall"; shift ;;
    --reconfigure) RECONFIGURE=1; shift ;;
    --no-launchd)  INSTALL_LAUNCHD=0; shift ;;
    --yes|-y)      ASSUME_YES=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)             err "Unknown option: $1"; usage; exit 2 ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  err "This installer targets macOS (WhatsApp Desktop for Mac)."
  exit 1
fi

load_env() {
  if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
  fi
}

get_live_ngrok_url() {
  python3 - <<'PY' 2>/dev/null || true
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
}

resolve_public_url() {
  local configured="${WHATSAPP_MCP_PUBLIC_URL:-}"
  configured="${configured%/}"
  if [[ -n "$configured" ]]; then
    echo "$configured"
    return
  fi
  get_live_ngrok_url
}

show_status() {
  load_env
  local port="${WHATSAPP_MCP_PORT:-8765}"
  local tunnel_mode="${WHATSAPP_MCP_TUNNEL:-cloudflare}"
  info "LaunchAgent status (${LABEL})"
  if [[ -f "$PLIST_PATH" ]]; then
    ok "Plist installed: $PLIST_PATH"
  else
    warn "Plist not installed ($PLIST_PATH)"
  fi

  local line
  line="$(launchctl list | awk -v l="$LABEL" '$3 == l {print $0}' || true)"
  if [[ -n "$line" ]]; then
    ok "launchctl: $line"
  else
    warn "Service is not currently loaded in launchctl"
  fi

  if [[ -f "$BACKUP_PLIST_PATH" ]]; then
    ok "Weekly DB backup plist: $BACKUP_PLIST_PATH"
    local bline
    bline="$(launchctl list | awk -v l="$BACKUP_LABEL" '$3 == l {print $0}' || true)"
    if [[ -n "$bline" ]]; then
      ok "backup launchctl: $bline"
    else
      warn "Backup agent plist exists but is not loaded"
    fi
  else
    warn "Weekly DB backup agent not installed"
  fi

  if curl -sf --max-time 3 "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
    ok "Local health:  http://127.0.0.1:${port}/health (OK)"
    ok "Dashboard:     http://127.0.0.1:${port}/ (localhost only)"
    ok "Activity Log:  http://127.0.0.1:${port}/logs (localhost only)"
  else
    err "Local health:  http://127.0.0.1:${port}/health (not responding)"
  fi

  echo "  Tunnel mode: ${tunnel_mode}"
  if [[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
    ok "Cloudflare tunnel token is set in local/.env"
  elif [[ "$tunnel_mode" == "cloudflare" || "$tunnel_mode" == "cf" ]]; then
    warn "CLOUDFLARE_TUNNEL_TOKEN is not set in local/.env"
  fi

  local pub_url
  pub_url="$(resolve_public_url)"
  if [[ -n "$pub_url" ]]; then
    if curl -sf --max-time 6 "${pub_url}/health" >/dev/null 2>&1; then
      ok "Public MCP:    ${pub_url}/mcp (OK)"
      ok "Public UI:     not published (/, /browse, /logs blocked on tunnel)"
    else
      warn "Public URL configured (${pub_url}) but /health did not return 200"
      warn "If using Cloudflare, confirm cloudflared is running and the hostname points at 127.0.0.1:${port}"
    fi
  else
    warn "No WHATSAPP_MCP_PUBLIC_URL configured (and no live ngrok URL detected)"
  fi

  local backup_dir="$LOCAL_DIR/backups/chatstorage"
  if [[ -d "$backup_dir" ]]; then
    echo ""
    echo "${DIM}--- ChatStorage backups (newest first) ---${RESET}"
    ls -lhT "$backup_dir"/ChatStorage-*.sqlite 2>/dev/null | head -n 5 || echo "  (none yet)"
  fi

  if [[ -f "$LOCAL_DIR/launchd.log" ]]; then
    echo ""
    echo "${DIM}--- Last 10 lines of local/launchd.log ---${RESET}"
    tail -n 10 "$LOCAL_DIR/launchd.log" || true
  fi
  if [[ -f "$LOCAL_DIR/cloudflared.log" ]]; then
    echo ""
    echo "${DIM}--- Last 10 lines of local/cloudflared.log ---${RESET}"
    tail -n 10 "$LOCAL_DIR/cloudflared.log" || true
  fi
  if [[ -f "$LOCAL_DIR/backup.log" ]]; then
    echo ""
    echo "${DIM}--- Last 10 lines of local/backup.log ---${RESET}"
    tail -n 10 "$LOCAL_DIR/backup.log" || true
  fi
}

if [[ "$ACTION" == "status" ]]; then
  show_status
  exit 0
fi

if [[ "$ACTION" == "uninstall" ]]; then
  info "Stopping and removing LaunchAgent (${LABEL})..."
  launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
  if [[ -f "$PLIST_PATH" ]]; then
    rm -f "$PLIST_PATH"
    ok "Removed $PLIST_PATH"
  else
    warn "No plist found at $PLIST_PATH"
  fi
  info "Stopping and removing backup LaunchAgent (${BACKUP_LABEL})..."
  launchctl bootout "gui/${UID_NUM}/${BACKUP_LABEL}" 2>/dev/null || true
  if [[ -f "$BACKUP_PLIST_PATH" ]]; then
    rm -f "$BACKUP_PLIST_PATH"
    ok "Removed $BACKUP_PLIST_PATH"
  else
    warn "No backup plist found at $BACKUP_PLIST_PATH"
  fi
  ok "Uninstalled background services. Your config, logs & backups in $LOCAL_DIR were preserved."
  exit 0
fi

if [[ "$ACTION" == "restart" ]]; then
  if [[ ! -f "$PLIST_PATH" ]]; then
    err "LaunchAgent is not installed yet. Run ./install.sh first."
    exit 1
  fi
  info "Restarting ${LABEL}..."
  launchctl kickstart -k "gui/${UID_NUM}/${LABEL}" 2>/dev/null || {
    launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"
  }
  sleep 4
  show_status
  exit 0
fi

# ==============================================================================
# Full Install Procedure
# ==============================================================================
echo ""
echo "${BOLD}WhatsApp MCP — Automated macOS Setup${RESET}"
echo "${DIM}Repo: ${ROOT_DIR}${RESET}"
echo ""

# 1. Check / install uv + cloudflared
info "Step 1/5: Checking dependencies (uv, cloudflared)"
if command -v uv >/dev/null 2>&1; then
  ok "uv found: $(command -v uv) ($(uv --version))"
else
  warn "uv not found — installing..."
  if command -v brew >/dev/null 2>&1; then
    brew install uv
  else
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  ok "uv installed: $(command -v uv)"
fi

# Check / install cloudflared (default tunnel)
if command -v cloudflared >/dev/null 2>&1; then
  ok "cloudflared found: $(command -v cloudflared)"
else
  if command -v brew >/dev/null 2>&1; then
    warn "cloudflared not found — installing via Homebrew..."
    brew install cloudflare/cloudflare/cloudflared 2>/dev/null || brew install cloudflared
    ok "cloudflared installed: $(command -v cloudflared)"
  else
    err "cloudflared not found and Homebrew is not installed."
    echo "    Install cloudflared from https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
    echo "    (or install Homebrew first) and re-run ./install.sh."
    exit 1
  fi
fi

# Optional ngrok binary (only needed if WHATSAPP_MCP_TUNNEL=ngrok)
if command -v ngrok >/dev/null 2>&1; then
  ok "ngrok found (optional): $(command -v ngrok)"
fi

# 2. Sync Python virtualenv
info "Step 2/5: Installing Python dependencies (uv sync)"
# macOS Full Disk Access is granted to a specific binary path. Homebrew Cellar paths and
# versioned uv CPython paths both change on upgrade and silently drop the grant.
# We copy a standalone CPython into a fixed location and name it whatsapp-mcp-python so:
#   - the path never changes across upgrades
#   - the permission dialog says "whatsapp-mcp-python" instead of "python3.11"
export UV_PYTHON_PREFERENCE=only-managed
FDA_PY="$(bash "$ROOT_DIR/scripts/ensure-fda-python.sh")"
PYTHON_REAL="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$FDA_PY")"
ok "Pinned FDA runtime: $FDA_PY"
ok "Virtual environment ready (.venv → $PYTHON_REAL)"

# 3. Check WhatsApp Desktop SQLite & Full Disk Access
info "Step 3/5: Verifying macOS WhatsApp database & Full Disk Access"
DB_CHECK_OUT="$(.venv/bin/python - <<'PY' 2>&1 || true
import sqlite3
from pathlib import Path
from whatsapp_mcp.db import resolve_db_dir

db_dir = resolve_db_dir()
chat_db = db_dir / "ChatStorage.sqlite"
if not chat_db.exists():
    print(f"MISSING:{chat_db}")
else:
    try:
        conn = sqlite3.connect(f"file:{chat_db}?mode=ro", uri=True, timeout=3.0)
        count = conn.execute("SELECT COUNT(*) FROM ZWACHATSESSION").fetchone()[0]
        conn.close()
        print(f"OK:{chat_db}:{count}")
    except Exception as exc:
        print(f"DENIED:{chat_db}:{exc}")
PY
)"

case "$DB_CHECK_OUT" in
  OK:*)
    IFS=':' read -r _ db_path chat_count <<< "$DB_CHECK_OUT"
    ok "WhatsApp DB readable (${chat_count} chats found)"
    echo "    If macOS still prompts for access, grant Full Disk Access once to:"
    echo "      ${FDA_PY}"
    echo "    (System Settings → Privacy & Security → Full Disk Access → + → Cmd+Shift+G)"
    ;;
  MISSING:*)
    db_path="${DB_CHECK_OUT#MISSING:}"
    warn "WhatsApp database not found at: $db_path"
    echo "    Make sure WhatsApp Desktop for macOS is installed, signed in, and synced."
    ;;
  DENIED:*)
    warn "Full Disk Access is required to read WhatsApp's container."
    echo "    Open System Settings → Privacy & Security → Full Disk Access, click +,"
    echo "    press Cmd+Shift+G and paste this path (do this once; it survives upgrades):"
    echo "      ${FDA_PY}"
    echo "    Toggle it ON, then restart the service: ./install.sh --restart"
    if [[ "$ASSUME_YES" -eq 0 ]]; then
      read -r -p "    Open Full Disk Access settings now? [Y/n]: " OPEN_FDA
      if [[ -z "${OPEN_FDA:-}" || "$OPEN_FDA" =~ ^[Yy]$ ]]; then
        open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles" || true
        # Pre-fill Finder Go-to sheet with the binary's parent folder when possible.
        open -R "$FDA_PY" 2>/dev/null || true
      fi
    fi
    ;;
  *)
    warn "Could not verify WhatsApp database: $DB_CHECK_OUT"
    ;;
esac

# 4. Configure local/.env
info "Step 4/5: Configuring local/.env"
mkdir -p "$LOCAL_DIR"
chmod 700 "$LOCAL_DIR"

GENERATED_PW=""
if [[ -f "$ENV_FILE" && "$RECONFIGURE" -eq 0 ]]; then
  ok "Keeping existing $ENV_FILE (use --reconfigure to change)"
  load_env
else
  load_env || true
  DEFAULT_PORT="${WHATSAPP_MCP_PORT:-8765}"
  DEFAULT_URL="${WHATSAPP_MCP_PUBLIC_URL:-}"
  DEFAULT_TUNNEL="${WHATSAPP_MCP_TUNNEL:-cloudflare}"
  DEFAULT_CF_TOKEN="${CLOUDFLARE_TUNNEL_TOKEN:-}"
  NEW_PW="${WHATSAPP_MCP_OAUTH_PASSWORD:-}"

  if [[ "$ASSUME_YES" -eq 1 ]]; then
    NEW_PORT="$DEFAULT_PORT"
    NEW_URL="$DEFAULT_URL"
    NEW_TUNNEL="$DEFAULT_TUNNEL"
    NEW_CF_TOKEN="$DEFAULT_CF_TOKEN"
    if [[ -z "$NEW_PW" || "${#NEW_PW}" -lt 8 ]]; then
      NEW_PW="$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)"
      GENERATED_PW="$NEW_PW"
    fi
    if [[ "$NEW_TUNNEL" == "cloudflare" || "$NEW_TUNNEL" == "cf" ]]; then
      if [[ -z "$NEW_URL" || -z "$NEW_CF_TOKEN" ]]; then
        err "Non-interactive install needs WHATSAPP_MCP_PUBLIC_URL and CLOUDFLARE_TUNNEL_TOKEN in the environment."
        echo "    Create a named Cloudflare Tunnel in your own account, then re-run with those vars set."
        exit 1
      fi
    fi
  else
    echo "    Bring your own Cloudflare account. Secrets stay in gitignored local/.env — never commit them."
    echo "    Create a named tunnel: https://one.dash.cloudflare.com/ → Networks → Tunnels → Create"
    echo "    Public hostname should point at http://127.0.0.1:PORT (default 8765)."
    echo ""
    while true; do
      read -r -p "    OAuth passphrase (min 8 chars, Enter to auto-generate strong random): " INPUT_PW
      if [[ -z "${INPUT_PW:-}" ]]; then
        NEW_PW="$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)"
        GENERATED_PW="$NEW_PW"
        ok "Generated strong passphrase (shown in summary below)"
        break
      elif [[ "${#INPUT_PW}" -ge 8 ]]; then
        NEW_PW="$INPUT_PW"
        break
      else
        err "Passphrase must be at least 8 characters."
      fi
    done

    read -r -p "    Tunnel backend [cloudflare/ngrok/none] [${DEFAULT_TUNNEL}]: " INPUT_TUNNEL
    NEW_TUNNEL="${INPUT_TUNNEL:-$DEFAULT_TUNNEL}"
    case "$NEW_TUNNEL" in
      cloudflare|cf|ngrok|none|off|local) ;;
      *)
        warn "Unknown tunnel '${NEW_TUNNEL}', defaulting to cloudflare"
        NEW_TUNNEL="cloudflare"
        ;;
    esac

    if [[ "$NEW_TUNNEL" == "cloudflare" || "$NEW_TUNNEL" == "cf" ]]; then
      echo "    ${DIM}Public hostname from your Cloudflare Tunnel config (e.g. wa.example.com).${RESET}"
      read -r -p "    Public hostname / URL [${DEFAULT_URL}]: " INPUT_URL
      NEW_URL="${INPUT_URL:-$DEFAULT_URL}"
      while [[ -z "${NEW_URL:-}" ]]; do
        err "Cloudflare mode requires a public hostname."
        read -r -p "    Public hostname / URL: " NEW_URL
      done
      if [[ ! "$NEW_URL" =~ ^https?:// ]]; then
        NEW_URL="https://${NEW_URL}"
      fi
      NEW_URL="${NEW_URL%/}"

      echo "    ${DIM}Paste the connector token from the tunnel's Install connector step.${RESET}"
      if [[ -n "$DEFAULT_CF_TOKEN" ]]; then
        read -r -p "    Cloudflare tunnel token [saved token kept if Enter]: " INPUT_CF_TOKEN
        NEW_CF_TOKEN="${INPUT_CF_TOKEN:-$DEFAULT_CF_TOKEN}"
      else
        read -r -p "    Cloudflare tunnel token: " NEW_CF_TOKEN
      fi
      while [[ -z "${NEW_CF_TOKEN:-}" ]]; do
        err "Cloudflare mode requires CLOUDFLARE_TUNNEL_TOKEN."
        read -r -p "    Cloudflare tunnel token: " NEW_CF_TOKEN
      done
    elif [[ "$NEW_TUNNEL" == "ngrok" ]]; then
      echo "    ${DIM}Optional static ngrok domain; leave blank for ephemeral.${RESET}"
      read -r -p "    Public URL / ngrok domain [${DEFAULT_URL}]: " INPUT_URL
      NEW_URL="${INPUT_URL:-$DEFAULT_URL}"
      if [[ -n "$NEW_URL" && ! "$NEW_URL" =~ ^https?:// ]]; then
        NEW_URL="https://${NEW_URL}"
      fi
      NEW_URL="${NEW_URL%/}"
      NEW_CF_TOKEN=""
    else
      read -r -p "    Public URL (required for OAuth issuer) [${DEFAULT_URL}]: " INPUT_URL
      NEW_URL="${INPUT_URL:-$DEFAULT_URL}"
      while [[ -z "${NEW_URL:-}" ]]; do
        err "Public URL is required when tunnel=none."
        read -r -p "    Public URL: " NEW_URL
      done
      if [[ ! "$NEW_URL" =~ ^https?:// ]]; then
        NEW_URL="https://${NEW_URL}"
      fi
      NEW_URL="${NEW_URL%/}"
      NEW_CF_TOKEN=""
    fi

    read -r -p "    Local HTTP port [${DEFAULT_PORT}]: " INPUT_PORT
    NEW_PORT="${INPUT_PORT:-$DEFAULT_PORT}"
  fi

  {
    echo "# Generated by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "# Keep this file private — it is gitignored under local/"
    echo "WHATSAPP_MCP_TUNNEL=${NEW_TUNNEL}"
    if [[ -n "${NEW_URL:-}" ]]; then
      echo "WHATSAPP_MCP_PUBLIC_URL=${NEW_URL}"
    else
      echo "# WHATSAPP_MCP_PUBLIC_URL=https://wa.example.com"
    fi
    if [[ -n "${NEW_CF_TOKEN:-}" ]]; then
      echo "CLOUDFLARE_TUNNEL_TOKEN=${NEW_CF_TOKEN}"
    else
      echo "# CLOUDFLARE_TUNNEL_TOKEN=eyJ..."
    fi
    echo "WHATSAPP_MCP_OAUTH_PASSWORD=${NEW_PW}"
    echo "WHATSAPP_MCP_PORT=${NEW_PORT}"
  } > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  ok "Wrote $ENV_FILE (permissions 0600)"
  load_env
fi

PORT="${WHATSAPP_MCP_PORT:-8765}"

# 5. Install & start persistent LaunchAgent
info "Step 5/5: Background service (macOS launchd — always-on, no time limit)"
if [[ "$INSTALL_LAUNCHD" -eq 1 && "$ASSUME_YES" -eq 0 ]]; then
  read -r -p "    Install & start persistent LaunchAgent (auto-starts on login)? [Y/n]: " DO_LD
  if [[ "${DO_LD:-}" =~ ^[Nn]$ ]]; then
    INSTALL_LAUNCHD=0
  fi
fi

LIVE_PUBLIC_URL=""
if [[ "$INSTALL_LAUNCHD" -eq 1 ]]; then
  mkdir -p "$PLIST_DIR"
  UV_DIR="$(dirname "$(command -v uv)")"
  CF_DIR=""
  if command -v cloudflared >/dev/null 2>&1; then
    CF_DIR="$(dirname "$(command -v cloudflared)")"
  fi
  NGROK_DIR=""
  if command -v ngrok >/dev/null 2>&1; then
    NGROK_DIR="$(dirname "$(command -v ngrok)")"
  fi
  SERVICE_PATH="${UV_DIR}"
  [[ -n "$CF_DIR" ]] && SERVICE_PATH="${SERVICE_PATH}:${CF_DIR}"
  [[ -n "$NGROK_DIR" ]] && SERVICE_PATH="${SERVICE_PATH}:${NGROK_DIR}"
  SERVICE_PATH="${SERVICE_PATH}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

  cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>

  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${ROOT_DIR}/start-remote.sh</string>
  </array>

  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>

  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>${SERVICE_PATH}</string>
  </dict>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <true/>

  <key>ThrottleInterval</key>
  <integer>5</integer>

  <key>StandardOutPath</key>
  <string>${LOCAL_DIR}/launchd.log</string>

  <key>StandardErrorPath</key>
  <string>${LOCAL_DIR}/launchd.log</string>
</dict>
</plist>
EOF
  ok "Wrote $PLIST_PATH"

  launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
  rm -f "$LOCAL_DIR/launchd.log"
  launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"

  # Wait up to ~15 seconds for the local server
  LOCAL_OK=0
  for _ in {1..30}; do
    if curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      LOCAL_OK=1
      break
    fi
    sleep 0.5
  done

  LIVE_PUBLIC_URL="$(resolve_public_url)"
  if [[ "$LOCAL_OK" -eq 1 ]]; then
    ok "Local server healthy on http://127.0.0.1:${PORT}/health"
  else
    warn "Server did not respond on 127.0.0.1:${PORT} within 15s. Check: tail -n 30 $LOCAL_DIR/launchd.log"
  fi

  if [[ -n "$LIVE_PUBLIC_URL" ]]; then
    # Cloudflare can take a few seconds after cloudflared connects.
    PUBLIC_OK=0
    for _ in {1..20}; do
      if curl -sf --max-time 6 "${LIVE_PUBLIC_URL}/health" >/dev/null 2>&1; then
        PUBLIC_OK=1
        break
      fi
      sleep 0.5
    done
    if [[ "$PUBLIC_OK" -eq 1 ]]; then
      ok "Public HTTPS tunnel verified: ${LIVE_PUBLIC_URL}/health"
    else
      warn "Public URL configured (${LIVE_PUBLIC_URL}) but /health check failed."
      warn "Check local/cloudflared.log (or local/ngrok.log) and your tunnel hostname config."
    fi
  fi

  # Weekly ChatStorage backup (Sunday 03:15 local): only if DB did not shrink; keep last 3.
  # Use the venv binary (not `uv run`) so macOS Full Disk Access sticks to a stable path.
  mkdir -p "$LOCAL_DIR/backups/chatstorage"
  chmod 700 "$LOCAL_DIR/backups" "$LOCAL_DIR/backups/chatstorage" 2>/dev/null || true
  VENV_WA="$ROOT_DIR/.venv/bin/whatsapp-mcp"
  if [[ ! -x "$VENV_WA" ]]; then
    err "Missing $VENV_WA — run uv sync first"
    exit 1
  fi
  cat > "$BACKUP_PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${BACKUP_LABEL}</string>

  <key>ProgramArguments</key>
  <array>
    <string>${VENV_WA}</string>
    <string>--backup-chat-db</string>
  </array>

  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>

  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>${SERVICE_PATH}</string>
  </dict>

  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key>
    <integer>0</integer>
    <key>Hour</key>
    <integer>3</integer>
    <key>Minute</key>
    <integer>15</integer>
  </dict>

  <key>StandardOutPath</key>
  <string>${LOCAL_DIR}/backup.log</string>

  <key>StandardErrorPath</key>
  <string>${LOCAL_DIR}/backup.log</string>
</dict>
</plist>
EOF
  ok "Wrote weekly backup agent $BACKUP_PLIST_PATH (Sun 03:15, keep 3, skip if shrunk)"
  launchctl bootout "gui/${UID_NUM}/${BACKUP_LABEL}" 2>/dev/null || true
  launchctl bootstrap "gui/${UID_NUM}" "$BACKUP_PLIST_PATH"
  # Take an initial backup now so the first week isn't empty.
  if "$VENV_WA" --backup-chat-db >>"$LOCAL_DIR/backup.log" 2>&1; then
    ok "Initial ChatStorage backup completed (see local/backups/chatstorage/)"
  else
    warn "Initial ChatStorage backup failed (needs Full Disk Access). Check local/backup.log"
  fi
else
  warn "Skipped LaunchAgent install. Start manually anytime with: ./start-remote.sh"
fi

# Final summary
echo ""
echo "${BOLD}================================================================${RESET}"
echo "${GREEN}${BOLD}WhatsApp MCP is ready!${RESET}"
if [[ -n "$LIVE_PUBLIC_URL" ]]; then
  echo "  MCP URL (OAuth):  ${BOLD}${LIVE_PUBLIC_URL}/mcp${RESET}"
  echo "  Dashboard:        ${LIVE_PUBLIC_URL}/  ${DIM}(passphrase; copy cloud-agent fields)${RESET}"
elif [[ -n "${WHATSAPP_MCP_PUBLIC_URL:-}" ]]; then
  echo "  MCP URL (OAuth):  ${BOLD}${WHATSAPP_MCP_PUBLIC_URL%/}/mcp${RESET}"
  echo "  Dashboard:        ${WHATSAPP_MCP_PUBLIC_URL%/}/"
fi
echo "  Local dashboard:  http://127.0.0.1:${PORT}/ ${DIM}(no login; copy MCP name / URL / passphrase)${RESET}"
echo "  Local Log UI:     http://127.0.0.1:${PORT}/logs"
if [[ -n "$GENERATED_PW" ]]; then
  echo "  OAuth Passphrase: ${YELLOW}${BOLD}${GENERATED_PW}${RESET} ${DIM}(saved in local/.env)${RESET}"
else
  echo "  OAuth Passphrase: ${DIM}(stored in local/.env)${RESET}"
fi
echo ""
echo "  Manage service:"
echo "    ./install.sh --status      # check health & URLs"
echo "    ./install.sh --restart     # restart after git pull"
echo "    ./install.sh --uninstall   # stop & remove background service"
echo ""
echo "  Local stdio config (Cursor / Claude Desktop):"
echo "    \"command\": \"uv\", \"args\": [\"--directory\", \"${ROOT_DIR}\", \"run\", \"whatsapp-mcp\"]"
echo "${BOLD}================================================================${RESET}"
