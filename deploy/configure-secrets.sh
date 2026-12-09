#!/usr/bin/env bash
# Securely collect Telegram credentials on the VPS and save them for systemd.
set -euo pipefail

APP_DIR=/opt/indtkp
ENV_FILE=/etc/indtkp.env
STATE_DIR=/etc/indtkp
SERVICE_USER=indtkp

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run with sudo: sudo bash $0 [--replace]" >&2
  exit 1
fi
# The installer never creates a virtualenv in the Git checkout; each release has
# its own (.venv). Prefer the release this copy belongs to, then the active one.
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
RELEASE_ROOT=""
if [[ -x "$SCRIPT_DIR/../.venv/bin/python" && -f "$SCRIPT_DIR/../generate_session.py" ]]; then
  RELEASE_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd -P)
elif [[ -x "$APP_DIR/current/.venv/bin/python" && -f "$APP_DIR/current/generate_session.py" ]]; then
  RELEASE_ROOT=$(readlink -f "$APP_DIR/current")
fi
if [[ -z "$RELEASE_ROOT" ]]; then
  echo "No installed release environment found under $APP_DIR/releases." >&2
  echo "Run the installer first: sudo bash $APP_DIR/deploy/install.sh" >&2
  exit 1
fi
replace=false
if [[ ${1:-} == --replace ]]; then replace=true; fi
if [[ -e "$ENV_FILE" && "$replace" != true ]]; then
  if grep -q '^SESSION_STRING=.' "$ENV_FILE"; then
    echo "$ENV_FILE already has a Telegram session; leaving existing secrets unchanged."
    echo "To replace them deliberately: sudo bash $APP_DIR/current/deploy/configure-secrets.sh --replace"
    exit 0
  fi
  echo "$ENV_FILE exists but has no SESSION_STRING; use --replace to reconfigure credentials." >&2
  exit 1
fi

read -r -p "Telegram API_ID (my.telegram.org): " api_id
if [[ ! "$api_id" =~ ^[0-9]+$ ]]; then echo "API_ID must be numeric." >&2; exit 1; fi
read -r -s -p "Telegram API_HASH: " api_hash; echo
if [[ ${#api_hash} -ne 32 ]]; then echo "API_HASH must be 32 characters." >&2; exit 1; fi

notify_required=false
if [[ -f "$STATE_DIR/config.json" ]] && grep -Eq '"private_control"[[:space:]]*:[[:space:]]*true' "$STATE_DIR/config.json"; then
  notify_required=true
fi
notify_token=""
if [[ "$notify_required" == true ]]; then
  while [[ -z "$notify_token" ]]; do
    read -r -s -p "NOTIFY_BOT_TOKEN (required by private_control=true): " notify_token; echo
  done
else
  read -r -s -p "NOTIFY_BOT_TOKEN (optional; Enter to skip): " notify_token; echo
fi

umask 077
mkdir -p "$STATE_DIR"
tmp_env=$(mktemp /etc/.indtkp.env.XXXXXX)
trap 'rm -f "$tmp_env"' EXIT
{
  printf 'API_ID=%s\n' "$api_id"
  printf 'API_HASH=%s\n' "$api_hash"
  printf 'CONFIG_FILE=%s\n' "$STATE_DIR/config.json"
  printf 'DEPLOYMENT_MODE=server\n'
  printf 'AUTO_RESTART=false\n'
  if [[ -n "$notify_token" ]]; then printf 'NOTIFY_BOT_TOKEN=%s\n' "$notify_token"; fi
} > "$tmp_env"
chown root:"$SERVICE_USER" "$tmp_env"
chmod 0640 "$tmp_env"

# Telegram OTP / two-step password are entered interactively. The session string
# is written directly to the protected env file and is never printed to terminal.
API_ID="$api_id" API_HASH="$api_hash" "$RELEASE_ROOT/.venv/bin/python" \
  "$RELEASE_ROOT/generate_session.py" --write-env "$tmp_env"
chown root:"$SERVICE_USER" "$tmp_env"
chmod 0640 "$tmp_env"
install -o root -g "$SERVICE_USER" -m 0640 "$tmp_env" "$ENV_FILE"
rm -f "$tmp_env"
trap - EXIT
unset api_id api_hash notify_token

echo "Credentials saved in $ENV_FILE (root-readable and available to the indtkp service)."
