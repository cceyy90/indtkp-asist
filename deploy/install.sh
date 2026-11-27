#!/usr/bin/env bash
# First-time Ubuntu VPS setup for indtkp. Run from the cloned repository.
set -euo pipefail

APP_DIR=/opt/indtkp
STATE_DIR=/etc/indtkp
ENV_FILE=/etc/indtkp.env
SERVICE_USER=indtkp
REPO_URL=https://github.com/cnbrkc/indtkp-asist.git

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run with sudo: sudo bash $APP_DIR/deploy/install.sh" >&2
  exit 1
fi
if [[ ! -f "$APP_DIR/bot.py" || ! -f "$APP_DIR/requirements.txt" ]]; then
  echo "Expected a cloned repository at $APP_DIR (bot.py not found)." >&2
  echo "Clone first: sudo git clone $REPO_URL $APP_DIR" >&2
  exit 1
fi
if [[ -r /etc/os-release ]]; then . /etc/os-release; fi
if [[ ${ID:-} != ubuntu ]]; then
  echo "This installer is for Ubuntu VPS images; detected ${PRETTY_NAME:-unknown}." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends git python3 python3-venv python3-pip ca-certificates

if ! getent group "$SERVICE_USER" >/dev/null; then groupadd --system "$SERVICE_USER"; fi
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --gid "$SERVICE_USER" --home-dir /nonexistent --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$STATE_DIR"
chmod 0750 "$STATE_DIR"
# Persist bot-managed state outside the Git checkout so updates can never erase it.
if [[ ! -e "$STATE_DIR/config.json" ]]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0640 "$APP_DIR/config.json" "$STATE_DIR/config.json"
fi
if [[ ! -e "$STATE_DIR/product_watches.json" && -e "$APP_DIR/product_watches.json" ]]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0640 "$APP_DIR/product_watches.json" "$STATE_DIR/product_watches.json"
fi
chown "$SERVICE_USER":"$SERVICE_USER" "$STATE_DIR"
find "$STATE_DIR" -maxdepth 1 -type f -exec chown "$SERVICE_USER":"$SERVICE_USER" {} +
find "$STATE_DIR" -maxdepth 1 -type f -exec chmod 0640 {} +

if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/python" -m pip install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

if [[ ! -s "$ENV_FILE" ]]; then
  bash "$APP_DIR/deploy/configure-secrets.sh"
else
  echo "Found existing $ENV_FILE; preserving its secrets."
fi

install -o root -g root -m 0644 "$APP_DIR/deploy/telegram-filter.service" /etc/systemd/system/indtkp.service
systemctl daemon-reload

# Validate secrets + external config before enabling any long-running process.
echo "Checking VPS configuration..."
if ! systemd-run --quiet --wait --pipe --collect \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_USER" \
  --property=WorkingDirectory="$APP_DIR" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=DEPLOYMENT_MODE=server \
  "$APP_DIR/.venv/bin/python" "$APP_DIR/bot.py" --check; then
  echo "Configuration needs attention. Correct /etc/indtkp/config.json or replace secrets," >&2
  echo "then rerun: sudo bash /opt/indtkp/deploy/install.sh" >&2
  exit 1
fi

systemctl enable --now indtkp.service
echo
echo "indtkp is installed and started."
echo "Status: sudo systemctl status indtkp"
echo "Logs:   sudo journalctl -u indtkp -f"
echo "Config: $STATE_DIR/config.json"
echo "Secrets: $ENV_FILE (do not copy into GitHub or share it)"
