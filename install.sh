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

show_status() {
  load_env
  local port="${WHATSAPP_MCP_PORT:-8765}"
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
    ok "Activity Log:  http://127.0.0.1:${port}/logs"
  else
    err "Local health:  http://127.0.0.1:${port}/health (not responding)"
  fi

  local pub_url
  pub_url="$(get_live_ngrok_url)"
  if [[ -n "$pub_url" ]]; then
    if curl -sf --max-time 6 "${pub_url}/health" >/dev/null 2>&1; then
      ok "Public MCP:    ${pub_url}/mcp (OK)"
      ok "Remote Log:    ${pub_url}/logs"
    else
      warn "ngrok tunnel active (${pub_url}) but /health did not return 200"
    fi
  else
    warn "No active ngrok tunnel detected on 127.0.0.1:4040"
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

# 1. Check / install uv
info "Step 1/5: Checking dependencies (uv, ngrok)"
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

# Check / install ngrok
if command -v ngrok >/dev/null 2>&1; then
  ok "ngrok found: $(command -v ngrok)"
else
  if command -v brew >/dev/null 2>&1; then
    warn "ngrok not found — installing via Homebrew..."
    brew install ngrok
    ok "ngrok installed: $(command -v ngrok)"
  else
    err "ngrok not found and Homebrew is not installed."
    echo "    Install ngrok from https://ngrok.com/download (or install Homebrew first) and re-run ./install.sh."
    exit 1
  fi
fi

# Check ngrok authtoken
NGROK_CONF=""
for cand in "$HOME/Library/Application Support/ngrok/ngrok.yml" "$HOME/.config/ngrok/ngrok.yml" "$HOME/.ngrok2/ngrok.yml"; do
  if [[ -f "$cand" ]] && grep -qE '^[[:space:]]*authtoken:' "$cand" 2>/dev/null; then
    NGROK_CONF="$cand"
    break
  fi
done

if [[ -n "$NGROK_CONF" ]]; then
  ok "ngrok authtoken configured ($NGROK_CONF)"
else
  warn "ngrok authtoken is not configured on this Mac."
  echo "    Get your free token at: https://dashboard.ngrok.com/get-started/your-authtoken"
  if [[ "$ASSUME_YES" -eq 1 ]]; then
    err "Cannot prompt for ngrok authtoken in --yes mode. Run: ngrok config add-authtoken <TOKEN>"
    exit 1
  fi
  read -r -p "    Paste your ngrok authtoken (or press Enter to skip for now): " NGROK_TOKEN
  if [[ -n "${NGROK_TOKEN:-}" ]]; then
    ngrok config add-authtoken "$NGROK_TOKEN"
    ok "ngrok authtoken saved"
  else
    warn "Skipped ngrok authtoken (remote tunnel won't connect until configured)."
  fi
fi

# 2. Sync Python virtualenv
info "Step 2/5: Installing Python dependencies (uv sync)"
# macOS Full Disk Access is granted to the interpreter binary. Homebrew's Python lives in a
# versioned Cellar path that changes on every `brew upgrade`, which silently revokes access.
# A uv-managed interpreter only changes when you upgrade it explicitly.
export UV_PYTHON_PREFERENCE=only-managed
VENV_PY_REAL="$(readlink -f .venv/bin/python 2>/dev/null || true)"
case "$VENV_PY_REAL" in
  /opt/homebrew/*|/usr/local/Cellar/*|/usr/local/opt/*)
    warn "Existing .venv uses Homebrew Python ($VENV_PY_REAL); recreating it with a uv-managed Python."
    warn "You will need to grant Full Disk Access to the new interpreter once (path printed below)."
    rm -rf .venv
    ;;
esac
uv -q python install "$(cat .python-version 2>/dev/null || echo 3.11)"
uv sync --quiet
PYTHON_REAL="$(readlink -f .venv/bin/python)"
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
    ;;
  MISSING:*)
    db_path="${DB_CHECK_OUT#MISSING:}"
    warn "WhatsApp database not found at: $db_path"
    echo "    Make sure WhatsApp Desktop for macOS is installed, signed in, and synced."
    ;;
  DENIED:*)
    warn "Full Disk Access appears to be required to read WhatsApp's container."
    echo "    Open System Settings -> Privacy & Security -> Full Disk Access, click +,"
    echo "    press Cmd+Shift+G and add this interpreter (used by the background services):"
    echo "      $PYTHON_REAL"
    echo "    Also enable your Terminal app for running the server by hand."
    if [[ "$ASSUME_YES" -eq 0 ]]; then
      read -r -p "    Open Full Disk Access settings now? [Y/n]: " OPEN_FDA
      if [[ -z "${OPEN_FDA:-}" || "$OPEN_FDA" =~ ^[Yy]$ ]]; then
        open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles" || true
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
  NEW_PW="${WHATSAPP_MCP_OAUTH_PASSWORD:-}"

  if [[ "$ASSUME_YES" -eq 1 ]]; then
    NEW_PORT="$DEFAULT_PORT"
    NEW_URL="$DEFAULT_URL"
    if [[ -z "$NEW_PW" || "${#NEW_PW}" -lt 8 ]]; then
      NEW_PW="$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)"
      GENERATED_PW="$NEW_PW"
    fi
  else
    echo "    Each Mac / WhatsApp account gets its own passphrase and optional static ngrok domain."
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

    echo "    ${DIM}Tip: Grab a free static domain at https://dashboard.ngrok.com/domains (use a unique domain per Mac).${RESET}"
    read -r -p "    Static ngrok domain (optional, Enter for ephemeral URL) [${DEFAULT_URL}]: " INPUT_URL
    NEW_URL="${INPUT_URL:-$DEFAULT_URL}"
    if [[ -n "$NEW_URL" && ! "$NEW_URL" =~ ^https?:// ]]; then
      NEW_URL="https://${NEW_URL}"
    fi
    NEW_URL="${NEW_URL%/}"

    read -r -p "    Local HTTP port [${DEFAULT_PORT}]: " INPUT_PORT
    NEW_PORT="${INPUT_PORT:-$DEFAULT_PORT}"
  fi

  {
    echo "# Generated by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    if [[ -n "${NEW_URL:-}" ]]; then
      echo "WHATSAPP_MCP_PUBLIC_URL=${NEW_URL}"
    else
      echo "# WHATSAPP_MCP_PUBLIC_URL=https://your-domain.ngrok-free.dev"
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
  NGROK_DIR="$(dirname "$(command -v ngrok)")"
  SERVICE_PATH="${UV_DIR}:${NGROK_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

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

  # Wait up to ~15 seconds for both local server and ngrok tunnel
  LOCAL_OK=0
  for _ in {1..30}; do
    if curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      LOCAL_OK=1
      break
    fi
    sleep 0.5
  done

  LIVE_PUBLIC_URL="$(get_live_ngrok_url)"
  if [[ "$LOCAL_OK" -eq 1 ]]; then
    ok "Local server healthy on http://127.0.0.1:${PORT}/health"
  else
    warn "Server did not respond on 127.0.0.1:${PORT} within 15s. Check: tail -n 30 $LOCAL_DIR/launchd.log"
  fi

  if [[ -n "$LIVE_PUBLIC_URL" ]]; then
    if curl -sf --max-time 6 "${LIVE_PUBLIC_URL}/health" >/dev/null 2>&1; then
      ok "Public HTTPS tunnel verified: ${LIVE_PUBLIC_URL}/health"
    else
      warn "Tunnel URL detected (${LIVE_PUBLIC_URL}) but public /health check failed."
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
  echo "  Remote Log UI:    ${LIVE_PUBLIC_URL}/logs"
elif [[ -n "${WHATSAPP_MCP_PUBLIC_URL:-}" ]]; then
  echo "  MCP URL (OAuth):  ${BOLD}${WHATSAPP_MCP_PUBLIC_URL%/}/mcp${RESET}"
fi
echo "  Local Log UI:     http://127.0.0.1:${PORT}/logs ${DIM}(no login required)${RESET}"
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
