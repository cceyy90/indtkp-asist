#!/usr/bin/env bash
# Pull the latest merged main safely; keep all mutable state under /etc/indtkp.
set -euo pipefail
APP_DIR=/opt/indtkp
STATE_DIR=/etc/indtkp
ENV_FILE=/etc/indtkp.env
SERVICE=indtkp.service
SERVICE_USER=indtkp

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run with sudo: sudo bash $APP_DIR/deploy/update.sh" >&2
  exit 1
fi
if [[ ! -d "$APP_DIR/.git" || ! -s "$ENV_FILE" ]]; then
  echo "indtkp is not installed (missing checkout or $ENV_FILE)." >&2
  exit 1
fi
if [[ -n "$(git -C "$APP_DIR" status --porcelain)" ]]; then
  echo "Refusing update: $APP_DIR has local edits. State must stay in $STATE_DIR." >&2
  exit 1
fi

old_rev=$(git -C "$APP_DIR" rev-parse HEAD)
git -C "$APP_DIR" fetch --prune origin main
new_rev=$(git -C "$APP_DIR" rev-parse origin/main)
if [[ "$old_rev" == "$new_rev" ]]; then echo "Already up to date ($new_rev)."; exit 0; fi

git -C "$APP_DIR" reset --hard origin/main
if ! "$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt"; then
  echo "Dependency update failed; restoring previous code." >&2
  git -C "$APP_DIR" reset --hard "$old_rev"
  "$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt" || true
  exit 1
fi

if ! systemd-run --quiet --wait --pipe --collect \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_USER" \
  --property=WorkingDirectory="$APP_DIR" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=DEPLOYMENT_MODE=server \
  "$APP_DIR/.venv/bin/python" "$APP_DIR/bot.py" --check; then
  echo "VPS config check failed; restoring previous code. The running service was not restarted." >&2
  git -C "$APP_DIR" reset --hard "$old_rev"
  "$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt" || true
  exit 1
fi

systemctl restart "$SERVICE"
sleep 5
if ! systemctl is-active --quiet "$SERVICE"; then
  echo "New service did not stay active; restoring previous code and restarting it." >&2
  git -C "$APP_DIR" reset --hard "$old_rev"
  "$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt" || true
  systemctl restart "$SERVICE" || true
  systemctl --no-pager --full status "$SERVICE" || true
  exit 1
fi

echo "Updated indtkp: $old_rev -> $new_rev"
systemctl --no-pager --full status "$SERVICE"
