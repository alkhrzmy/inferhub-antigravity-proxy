#!/usr/bin/env bash
# Revert to stock Antigravity (Google account login, free 5-hour quota mode)
# and remove the local InferHub intercept proxy setup.
#
# Usage: bash scripts/revert.sh [--purge]
#   --purge   also delete ~/.inferhub-proxy (incl. saved API key),
#             ~/antigravity_patched and ~/antigravity_original.app
#
# Environment overrides:
#   PROXY_DIR      default ~/.inferhub-proxy
#   APP_PATH       default /Applications/Antigravity.app
#   BACKUP_APP     stock app backup (default ~/antigravity_original.app)
#   PATCHED_APP    patched app copy (default ~/antigravity_patched/Antigravity.app)
set -euo pipefail

HOST="ih-proxy.localhost.localdomain.in"
LABEL="com.inferhub.gemini-intercept"
PROXY_DIR="${PROXY_DIR:-$HOME/.inferhub-proxy}"
APP_PATH="${APP_PATH:-/Applications/Antigravity.app}"
BACKUP_APP="${BACKUP_APP:-$HOME/antigravity_original.app}"
PATCHED_APP="${PATCHED_APP:-$HOME/antigravity_patched/Antigravity.app}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

PURGE=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf 'Unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

info() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || fail "This script only supports macOS."

if pgrep -x Antigravity >/dev/null 2>&1; then
  echo "Antigravity is running. Quit it before continuing."
  if [ -t 0 ]; then
    read -rp "Press Enter after quitting Antigravity (Ctrl-C to abort)... " _
  else
    fail "Quit Antigravity and re-run."
  fi
fi

# ---------------------------------------------------------------------------
info "Stopping and removing the proxy LaunchAgent"
# ---------------------------------------------------------------------------
if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
fi
rm -f "$PLIST"
sleep 0.5

if lsof -nP -iTCP:443 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Note: another process is still listening on port 443:" >&2
  lsof -nP -iTCP:443 -sTCP:LISTEN >&2
  echo "It was not killed automatically. If it is a leftover proxy.py, stop it yourself." >&2
fi

# ---------------------------------------------------------------------------
info "Restoring stock Antigravity.app"
# ---------------------------------------------------------------------------
APP_RESTORED=0
if [ -d "$BACKUP_APP" ]; then
  # Verify the backup really is a stock app before touching /Applications.
  if ! python3 - "$BACKUP_APP" <<'PY'
import sys
from pathlib import Path

app = Path(sys.argv[1])
old = b"generativelanguage.googleapis.com"
new = b"ih-proxy.localhost.localdomain.in"
files = [app / "Contents/Resources/app.asar", app / "Contents/Resources/bin/language_server"]
if not all(p.is_file() for p in files):
    sys.exit(1)
for p in files:
    data = p.read_bytes()
    if data.count(old) == 0 or data.count(new) != 0:
        sys.exit(1)
PY
  then
    fail "Backup at $BACKUP_APP does not look like a stock Antigravity.app; refusing to restore it."
  fi

  TMP_APP="$APP_PATH.restore.$$"
  sudo rm -rf "$TMP_APP"
  sudo ditto "$BACKUP_APP" "$TMP_APP"
  sudo rm -rf "$APP_PATH"
  sudo mv "$TMP_APP" "$APP_PATH"
  sudo xattr -cr "$APP_PATH"
  if ! codesign --verify --verbose=2 "$APP_PATH" 2>&1 | tail -2; then
    echo "WARNING: codesign verification failed on the restored app (it may still run)." >&2
  fi
  APP_RESTORED=1
  echo "Stock Antigravity.app restored to $APP_PATH."
else
  echo "WARNING: stock backup not found at $BACKUP_APP." >&2
  echo "Reinstall the official Antigravity app from Google to get the stock app back." >&2
fi

# ---------------------------------------------------------------------------
info "Removing proxy entries from /etc/hosts (sudo required)"
# ---------------------------------------------------------------------------
if grep -qE '^[[:space:]]*(127\.0\.0\.1|::1)[[:space:]]+(ih-proxy\.localhost\.localdomain\.in|generativelanguage\.googleapis\.com)([[:space:]]|$)' /etc/hosts; then
  TMP_HOSTS="$(mktemp)"
  grep -vE '^[[:space:]]*(127\.0\.0\.1|::1)[[:space:]]+(ih-proxy\.localhost\.localdomain\.in|generativelanguage\.googleapis\.com)([[:space:]]|$)' /etc/hosts > "$TMP_HOSTS" || true
  sudo tee /etc/hosts < "$TMP_HOSTS" >/dev/null
  rm -f "$TMP_HOSTS"
  dscacheutil -flushcache >/dev/null 2>&1 || true
  sudo killall -HUP mDNSResponder >/dev/null 2>&1 || true
  echo "Removed localhost mappings for $HOST and generativelanguage.googleapis.com."
else
  echo "No proxy entries found in /etc/hosts."
fi

# ---------------------------------------------------------------------------
info "Untrusting the local root CA (sudo required)"
# ---------------------------------------------------------------------------
removed_ca=0
for keychain in /Library/Keychains/System.keychain "$HOME/Library/Keychains/login.keychain-db"; do
  [ -f "$keychain" ] || continue
  hashes="$(security find-certificate -a -c "InferHub Intercept Root CA" -Z "$keychain" 2>/dev/null | awk '/SHA-256 hash:/{print $3}' || true)"
  [ -n "$hashes" ] || continue
  while IFS= read -r hash; do
    [ -n "$hash" ] || continue
    # "-t" removes trust settings too, but fails on macOS when the cert has no
    # trust settings; fall back to deleting the certificate alone.
    if [ "$keychain" = "/Library/Keychains/System.keychain" ]; then
      if sudo security delete-certificate -t -Z "$hash" "$keychain" >/dev/null 2>&1 \
        || sudo security delete-certificate -Z "$hash" "$keychain" >/dev/null 2>&1; then
        removed_ca=1
      else
        echo "WARNING: could not remove certificate $hash from $keychain" >&2
      fi
    elif security delete-certificate -t -Z "$hash" "$keychain" >/dev/null 2>&1 \
      || security delete-certificate -Z "$hash" "$keychain" >/dev/null 2>&1; then
      removed_ca=1
    fi
  done <<< "$hashes"
done
if [ "$removed_ca" = "1" ]; then
  echo "Removed 'InferHub Intercept Root CA' from the keychain(s)."
else
  echo "Root CA was not present in the keychains."
fi

# ---------------------------------------------------------------------------
if [ "$PURGE" = "1" ]; then
  info "Purging proxy files, backups and saved API key"
  rm -rf "$PROXY_DIR" "$PATCHED_APP"
  if [ "$APP_RESTORED" = "1" ]; then
    rm -rf "$BACKUP_APP"
  fi
  rmdir "$(dirname "$PATCHED_APP")" 2>/dev/null || true
  echo "Removed: $PROXY_DIR, $PATCHED_APP"
  if [ "$APP_RESTORED" = "1" ]; then
    echo "Removed: $BACKUP_APP"
  fi
fi

cat <<EOF

Done. Stock Antigravity is back.

  - Open Antigravity and sign in with your Google account (not an API key) to use
    the free 5-hour quota mode. If it still shows BYOK, switch the model setting
    back to the Google account option.
EOF
if [ "$PURGE" = "1" ]; then
  echo "  - Proxy files and the saved API key were deleted (--purge)."
else
  echo "  - Proxy files kept at: $PROXY_DIR and $PATCHED_APP (use --purge next time to remove them)."
fi
if [ "$APP_RESTORED" = "0" ]; then
  cat <<EOF
  - ACTION REQUIRED: stock Antigravity.app could not be restored automatically
    because no backup was found. Reinstall the official app from Google.
EOF
fi
