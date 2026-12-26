#!/usr/bin/env bash
# One-shot installer for the InferHub Antigravity intercept proxy (macOS).
#
# What it does:
#   1. Saves the InferHub API key to ~/.inferhub-proxy/key.txt (never printed).
#   2. Generates a local root CA + TLS certificate for ih-proxy.localhost.localdomain.in.
#   3. Trusts the root CA in the System keychain (sudo).
#   4. Adds "127.0.0.1 ih-proxy.localhost.localdomain.in" to /etc/hosts (sudo).
#   5. Installs + starts the LaunchAgent (proxy on 127.0.0.1:443, auto-restart).
#   6. Backs up stock Antigravity.app, patches a copy (app.asar + language_server),
#      ad-hoc re-signs it and puts the patched copy in /Applications (sudo).
#
# Quit Antigravity before running this script.
#
# Environment overrides:
#   INFERHUB_API_KEY   API key (otherwise reused from key.txt or prompted)
#   INFERHUB_URL       default https://api.inferhub.dev/v1/chat/completions
#   INFERHUB_MODEL     default ag/gemini-helium
#   PROXY_DIR          default ~/.inferhub-proxy
#   SOURCE_APP         stock Antigravity.app (default /Applications/Antigravity.app)
#   APP_PATH           app to replace (default /Applications/Antigravity.app)
#   BACKUP_APP         stock backup (default ~/antigravity_original.app)
#   PATCHED_APP        patched copy (default ~/antigravity_patched/Antigravity.app)
#   NO_APP=1           skip app patching/swapping (proxy + certs only)
#   SKIP_APP_SWAP=1    patch the copy but do not replace APP_PATH
set -euo pipefail

HOST="ih-proxy.localhost.localdomain.in"
LABEL="com.inferhub.gemini-intercept"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROXY_DIR="${PROXY_DIR:-$HOME/.inferhub-proxy}"
SOURCE_APP="${SOURCE_APP:-/Applications/Antigravity.app}"
APP_PATH="${APP_PATH:-/Applications/Antigravity.app}"
BACKUP_APP="${BACKUP_APP:-$HOME/antigravity_original.app}"
PATCHED_APP="${PATCHED_APP:-$HOME/antigravity_patched/Antigravity.app}"
INFERHUB_URL="${INFERHUB_URL:-https://api.inferhub.dev/v1/chat/completions}"
INFERHUB_MODEL="${INFERHUB_MODEL:-ag/gemini-helium}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

info() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
info "Checking prerequisites"
# ---------------------------------------------------------------------------
[ "$(uname -s)" = "Darwin" ] || fail "This installer only supports macOS."
command -v python3 >/dev/null 2>&1 || fail "python3 not found (install Xcode Command Line Tools: xcode-select --install)."
command -v openssl >/dev/null 2>&1 || fail "openssl not found."
command -v curl >/dev/null 2>&1 || fail "curl not found."
if pgrep -x Antigravity >/dev/null 2>&1; then
  echo "Antigravity is running. Quit it before continuing so the app can be replaced safely."
  if [ -t 0 ]; then
    read -rp "Press Enter after quitting Antigravity (Ctrl-C to abort)... " _
  else
    fail "Quit Antigravity and re-run."
  fi
fi

# ---------------------------------------------------------------------------
info "Configuring proxy directory: $PROXY_DIR"
# ---------------------------------------------------------------------------
umask 077
mkdir -p "$PROXY_DIR"
chmod 700 "$PROXY_DIR"

KEY="${INFERHUB_API_KEY:-}"
if [ -z "$KEY" ] && [ -s "$PROXY_DIR/key.txt" ]; then
  KEY="$(tr -d '[:space:]' < "$PROXY_DIR/key.txt")"
fi
if [ -z "$KEY" ]; then
  if [ -t 0 ]; then
    read -rsp "InferHub API key (input hidden): " KEY
    echo
  else
    fail "No API key. Set INFERHUB_API_KEY or write it to $PROXY_DIR/key.txt."
  fi
fi
[ -n "$KEY" ] || fail "Empty API key."
printf '%s' "$KEY" > "$PROXY_DIR/key.txt"
chmod 600 "$PROXY_DIR/key.txt"
unset KEY

cp "$REPO_DIR/proxy/proxy.py" "$PROXY_DIR/proxy.py"
chmod 755 "$PROXY_DIR/proxy.py"
umask 022

# ---------------------------------------------------------------------------
info "TLS certificates (root CA + server leaf, <=825 days)"
# ---------------------------------------------------------------------------
PROXY_DIR="$PROXY_DIR" bash "$REPO_DIR/scripts/make_certs.sh"

# ---------------------------------------------------------------------------
info "Trusting the root CA in the System keychain (sudo required)"
# ---------------------------------------------------------------------------
if security verify-cert -c "$PROXY_DIR/server.pem" -p ssl -s "$HOST" >/dev/null 2>&1; then
  echo "Certificate is already trusted."
else
  sudo security add-trusted-cert -d -r trustRoot \
    -k /Library/Keychains/System.keychain "$PROXY_DIR/ca.pem"
  security verify-cert -c "$PROXY_DIR/server.pem" -p ssl -s "$HOST" >/dev/null 2>&1 \
    || fail "Root CA was added but the certificate still does not verify."
  echo "Root CA trusted."
fi

# ---------------------------------------------------------------------------
info "Adding hosts entry (sudo required)"
# ---------------------------------------------------------------------------
if grep -qE "^[[:space:]]*127\.0\.0\.1[[:space:]]+ih-proxy\.localhost\.localdomain\.in([[:space:]]|$)" /etc/hosts; then
  echo "127.0.0.1 $HOST is already in /etc/hosts."
elif grep -qE "^[[:space:]]*[^#]*[[:space:]]ih-proxy\.localhost\.localdomain\.in([[:space:]]|$)" /etc/hosts; then
  fail "$HOST already has a different /etc/hosts entry; remove it and re-run."
else
  printf '\n127.0.0.1 %s\n' "$HOST" | sudo tee -a /etc/hosts >/dev/null
  echo "Added 127.0.0.1 $HOST."
fi

# ---------------------------------------------------------------------------
info "Installing LaunchAgent: $PLIST"
# ---------------------------------------------------------------------------
mkdir -p "$(dirname "$PLIST")"
python3 - "$REPO_DIR/scripts/com.inferhub.gemini-intercept.plist.template" "$PLIST" \
  "$PROXY_DIR" "$INFERHUB_URL" "$INFERHUB_MODEL" <<'PY'
import pathlib
import sys
import xml.sax.saxutils

tpl_path, out_path, proxy_dir, url, model = sys.argv[1:6]
tpl = pathlib.Path(tpl_path).read_text(encoding="utf-8")
for placeholder, value in (
    ("__PROXY_DIR__", proxy_dir),
    ("__INFERHUB_URL__", url),
    ("__INFERHUB_MODEL__", model),
):
    tpl = tpl.replace(placeholder, xml.sax.saxutils.escape(value))
pathlib.Path(out_path).write_text(tpl, encoding="utf-8")
PY
plutil -lint "$PLIST" >/dev/null

# Stop any previous instance of this agent, then make sure port 443 is free.
launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
for _ in $(seq 1 20); do
  lsof -nP -iTCP:443 -sTCP:LISTEN >/dev/null 2>&1 || break
  sleep 0.25
done
if lsof -nP -iTCP:443 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port 443 is already in use by another process:" >&2
  lsof -nP -iTCP:443 -sTCP:LISTEN >&2
  fail "Stop that process and re-run. Nothing was changed in /Applications."
fi

launchctl bootstrap "$DOMAIN" "$PLIST"
for _ in $(seq 1 20); do
  launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -q "state = running" && break
  sleep 0.25
done
if ! launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -q "state = running"; then
  echo "--- $PROXY_DIR/proxy.err.log ---" >&2
  tail -20 "$PROXY_DIR/proxy.err.log" >&2 || true
  fail "Proxy failed to start."
fi

info "Verifying local HTTPS proxy"
code="$(curl -sS --noproxy '*' --cacert "$PROXY_DIR/ca.pem" \
  --resolve "$HOST:443:127.0.0.1" -o /dev/null -w '%{http_code}' \
  "https://$HOST/" 2>/dev/null || true)"
[ "$code" = "200" ] || fail "Local HTTPS check failed (expected 200, got '$code'). Check $PROXY_DIR/proxy.err.log."
echo "Proxy is up on :443 (TLS verified)."

# ---------------------------------------------------------------------------
if [ "${NO_APP:-0}" = "1" ]; then
  info "NO_APP=1: skipping Antigravity app patch"
else
  info "Patching an Antigravity copy (stock backup + patched build)"
  [ -d "$SOURCE_APP" ] || fail "No Antigravity app at $SOURCE_APP. Install it first, or pass SOURCE_APP=/path/to/stock/Antigravity.app."
  python3 "$REPO_DIR/scripts/patch_app.py" \
    --source "$SOURCE_APP" --backup "$BACKUP_APP" --patched "$PATCHED_APP"

  if [ "${SKIP_APP_SWAP:-0}" = "1" ]; then
    info "SKIP_APP_SWAP=1: patched app left at $PATCHED_APP (not copied to $APP_PATH)"
  else
    info "Installing patched app to $APP_PATH (sudo required)"
    osascript -e 'tell application "Antigravity" to quit' >/dev/null 2>&1 || true
    sleep 1
    sudo rm -rf "$APP_PATH"
    sudo ditto "$PATCHED_APP" "$APP_PATH"
    sudo xattr -cr "$APP_PATH"
    codesign --verify --verbose=2 "$APP_PATH" 2>&1 | tail -1
  fi
fi

cat <<EOF

Done.

  Proxy:        launchd agent "$LABEL" on https://$HOST:443 -> $INFERHUB_URL (model: $INFERHUB_MODEL)
  API key:      $PROXY_DIR/key.txt (chmod 600)
  Logs:         tail -f "$PROXY_DIR/proxy.err.log"
  Stock backup: $BACKUP_APP
  Patched app:  $APP_PATH

Next steps:
  1. Open Antigravity.
  2. Settings -> Models -> enable "Using your Gemini API key" (BYOK) and paste the same InferHub key.
  3. Start a chat and check the log: tail -f "$PROXY_DIR/proxy.err.log"

To return to stock Antigravity (Google account, free 5-hour quota mode):
  "$REPO_DIR/scripts/revert.sh"
EOF
