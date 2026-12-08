#!/usr/bin/env bash
# First-time Ubuntu VPS setup for indtkp. Run from the cloned repository.
set -euo pipefail

APP_DIR=/opt/indtkp
STATE_DIR=/etc/indtkp
ENV_FILE=/etc/indtkp.env
SERVICE_USER=indtkp
REPO_URL=https://github.com/cceyy90/indtkp-asist.git

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run as root: sudo bash $APP_DIR/deploy/install.sh" >&2
  exit 1
fi
if [[ ! -f "$APP_DIR/bot.py" || ! -f "$APP_DIR/requirements.txt" || ! -d "$APP_DIR/.git" ]]; then
  echo "Expected a Git checkout at $APP_DIR (bot.py/.git not found)." >&2
  echo "Clone first with read access: git clone $REPO_URL $APP_DIR" >&2
  exit 1
fi
if [[ -r /etc/os-release ]]; then . /etc/os-release; fi
if [[ ${ID:-} != ubuntu ]]; then
  echo "This installer is for Ubuntu VPS images; detected ${PRETTY_NAME:-unknown}." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends git python3 python3-venv python3-pip ca-certificates sudo openssl

if ! getent group "$SERVICE_USER" >/dev/null; then groupadd --system "$SERVICE_USER"; fi
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --gid "$SERVICE_USER" --home-dir /nonexistent --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$STATE_DIR" "$APP_DIR/releases"
chmod 0750 "$STATE_DIR"
# Persist bot-managed state outside the Git checkout so releases never overwrite it.
if [[ ! -e "$STATE_DIR/config.json" ]]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0640 "$APP_DIR/config.json" "$STATE_DIR/config.json"
fi
if [[ ! -e "$STATE_DIR/product_watches.json" && -e "$APP_DIR/product_watches.json" ]]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0640 "$APP_DIR/product_watches.json" "$STATE_DIR/product_watches.json"
fi
chown "$SERVICE_USER":"$SERVICE_USER" "$STATE_DIR"
find "$STATE_DIR" -maxdepth 1 -type f -exec chown "$SERVICE_USER":"$SERVICE_USER" {} +
find "$STATE_DIR" -maxdepth 1 -type f -exec chmod 0640 {} +
# Runtime lock lives outside the bot-writable state directory. tmpfiles recreates
# its root-owned parent/file on every boot; the bot can flock but not replace them.
install -o root -g root -m 0644 "$APP_DIR/deploy/indtkp-tmpfiles.conf" /etc/tmpfiles.d/indtkp.conf
systemd-tmpfiles --create /etc/tmpfiles.d/indtkp.conf
# Preflight diagnostics belong to root only; the bot user must not be able to
# enter this directory, so it cannot remove or replace root-owned captures.
# `install -d` keeps an existing owner/mode, so normalize unconditionally.
DIAGNOSTIC_DIR=/var/log/indtkp-update
if [[ -L "$DIAGNOSTIC_DIR" || ( -e "$DIAGNOSTIC_DIR" && ! -d "$DIAGNOSTIC_DIR" ) ]]; then
  echo "Refusing insecure diagnostics path (symlink or non-directory): $DIAGNOSTIC_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "$DIAGNOSTIC_DIR"
chown root:root "$DIAGNOSTIC_DIR"
chmod 0700 "$DIAGNOSTIC_DIR"
if [[ $(stat -c '%U:%G %a' "$DIAGNOSTIC_DIR") != "root:root 700" ]]; then
  echo "Refusing insecure diagnostics directory: $DIAGNOSTIC_DIR" >&2
  exit 1
fi
# The unit that is still running during an upgrade may predate LogsDirectory and
# keep /var/log read-only. Its first update then falls back to this equivalent
# root:root 0700 directory inside the release tree, which that unit can write
# and the bot user cannot. Create it here so the first update never fails.
FALLBACK_DIAGNOSTIC_DIR="$APP_DIR/.git/indtkp-update-diagnostics"
if [[ -L "$FALLBACK_DIAGNOSTIC_DIR" || ( -e "$FALLBACK_DIAGNOSTIC_DIR" && ! -d "$FALLBACK_DIAGNOSTIC_DIR" ) ]]; then
  echo "Refusing insecure fallback diagnostics path: $FALLBACK_DIAGNOSTIC_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "$FALLBACK_DIAGNOSTIC_DIR"
chown root:root "$FALLBACK_DIAGNOSTIC_DIR"
chmod 0700 "$FALLBACK_DIAGNOSTIC_DIR"
if [[ $(stat -c '%U:%G %a' "$FALLBACK_DIAGNOSTIC_DIR") != "root:root 700" ]]; then
  echo "Refusing insecure fallback diagnostics directory: $FALLBACK_DIAGNOSTIC_DIR" >&2
  exit 1
fi
# Encrypted persistent-data backups (Phase 2). `openssl cms -encrypt` only
# supports AES-256-GCM recipients (CMS AuthEnvelopedData) from OpenSSL 3.0;
# 1.1.1 and older refuse AEAD ciphers, so updates would fail closed there.
openssl_release=$(openssl version 2>/dev/null || true)
openssl_major=${openssl_release#OpenSSL }
openssl_major=${openssl_major%%.*}
if [[ $openssl_release != "OpenSSL "* || ! $openssl_major =~ ^[0-9]+$ || $openssl_major -lt 3 ]]; then
  echo "OpenSSL 3.0 or newer is required for encrypted backups (found: ${openssl_release:-none})." >&2
  echo "Without it the updater cannot create a verified backup and refuses to switch releases." >&2
  exit 1
fi
echo "OpenSSL: $openssl_release"
# Only the PUBLIC recipient certificate may ever exist on this host; the private
# key stays off-VPS (see docs/indtkp-vps.md). The directory is root-only so the
# bot user can neither read the ciphertext nor plant files the updater would trust.
BACKUP_DIR=/var/backups/indtkp
BACKUP_RECIPIENT=/etc/indtkp-backup-recipient.pem
if [[ -L "$BACKUP_DIR" || ( -e "$BACKUP_DIR" && ! -d "$BACKUP_DIR" ) ]]; then
  echo "Refusing insecure backup path (symlink or non-directory): $BACKUP_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "$BACKUP_DIR"
chown root:root "$BACKUP_DIR"
chmod 0700 "$BACKUP_DIR"
if [[ $(stat -c '%U:%G %a' "$BACKUP_DIR") != "root:root 700" ]]; then
  echo "Refusing insecure backup directory: $BACKUP_DIR" >&2
  exit 1
fi
if [[ -L "$BACKUP_RECIPIENT" || ( -e "$BACKUP_RECIPIENT" && ! -f "$BACKUP_RECIPIENT" ) ]]; then
  echo "Refusing insecure backup recipient path: $BACKUP_RECIPIENT" >&2
  exit 1
fi
if [[ -f "$BACKUP_RECIPIENT" ]]; then
  # Public material, but it must still be root-owned and not group/world-writable:
  # a writable recipient file would let another user redirect the backups.
  chown root:root "$BACKUP_RECIPIENT"
  chmod 0644 "$BACKUP_RECIPIENT"
  if [[ $(stat -c '%U:%G %a' "$BACKUP_RECIPIENT") != "root:root 644" ]]; then
    echo "Refusing insecure backup recipient certificate: $BACKUP_RECIPIENT" >&2
    exit 1
  fi
  if ! openssl x509 -in "$BACKUP_RECIPIENT" -noout -checkend 0 >/dev/null 2>&1; then
    echo "Backup recipient certificate is not a valid, unexpired X.509 certificate: $BACKUP_RECIPIENT" >&2
    echo "Install the PUBLIC certificate only; never copy the private key to this host." >&2
    exit 1
  fi
  echo "Backup recipient certificate:"
  openssl x509 -in "$BACKUP_RECIPIENT" -noout -subject -serial -fingerprint -sha256 2>/dev/null | sed 's/^/  /'
else
  echo "WARNING: no backup recipient certificate at $BACKUP_RECIPIENT." >&2
  echo "         /guncelle and SSH updates will refuse to switch releases until the" >&2
  echo "         PUBLIC certificate is installed (the private key stays off-VPS)." >&2
  echo "         Follow the 'Şifreli kalıcı veri yedeği' section in docs/indtkp-vps.md." >&2
fi
if [[ ! -e "$STATE_DIR/update-notify.lock" ]]; then
  install -o root -g "$SERVICE_USER" -m 0660 /dev/null "$STATE_DIR/update-notify.lock"
fi

APP_REV=$(git -C "$APP_DIR" rev-parse HEAD)
RELEASE_DIR="$APP_DIR/releases/$APP_REV"
CURRENT="$APP_DIR/current"
if [[ -L "$CURRENT" ]]; then
  current_target=$(readlink -f "$CURRENT")
  if [[ ! -d "$current_target/.venv" || ! -f "$current_target/bot.py" ]]; then
    echo "Existing current release is incomplete: $current_target" >&2
    exit 1
  fi
elif [[ ! -e "$CURRENT" ]]; then
  stage="$APP_DIR/releases/.stage-install-$$"
  mkdir -m 0755 "$stage"
  if ! git -C "$APP_DIR" archive "$APP_REV" | tar -x -C "$stage"; then
    echo "Could not extract the initial release." >&2
    exit 1
  fi
  python3 -m venv "$stage/.venv"
  "$stage/.venv/bin/python" -m pip install --disable-pip-version-check --upgrade pip
  "$stage/.venv/bin/python" -m pip install --disable-pip-version-check -r "$stage/requirements.txt"
  mv -- "$stage" "$RELEASE_DIR"
  link_tmp="$APP_DIR/.current.install.$$"
  ln -s "$RELEASE_DIR" "$link_tmp"
  mv -Tf -- "$link_tmp" "$CURRENT"
else
  echo "$CURRENT exists but is not a release symlink; refusing to overwrite it." >&2
  exit 1
fi

if [[ ! -s "$ENV_FILE" ]]; then
  bash "$APP_DIR/deploy/configure-secrets.sh"
else
  echo "Found existing $ENV_FILE; preserving its Telegram secrets."
fi
# Kept separate from the Telegram service environment: root updater only; token is
# read-only, never stored in the remote URL, and never passed to the bot process.
bash "$APP_DIR/deploy/configure-github-token.sh"

# Narrow sudo bridge: indtkp may invoke only this root helper with no arguments.
ROTATE_HELPER="$APP_DIR/current/deploy/rotate-github-token.sh"
ROTATE_LAUNCHER="$APP_DIR/deploy/indtkp-rotate-github-token"
if [[ ! -f "$ROTATE_HELPER" || ! -f "$ROTATE_LAUNCHER" ]]; then
  echo "Missing token rotation helper: $ROTATE_HELPER" >&2
  exit 1
fi
chown root:root "$ROTATE_HELPER"
chmod 0755 "$ROTATE_HELPER"
install -o root -g root -m 0755 "$ROTATE_LAUNCHER" /usr/local/sbin/indtkp-rotate-github-token
sudoers_tmp=$(mktemp /etc/sudoers.d/.indtkp-token-rotate.XXXXXX)
trap 'rm -f -- "$sudoers_tmp"' EXIT
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/indtkp-rotate-github-token ""\n' "$SERVICE_USER" > "$sudoers_tmp"
chown root:root "$sudoers_tmp"
chmod 0440 "$sudoers_tmp"
visudo -cf "$sudoers_tmp" >/dev/null
mv -f -- "$sudoers_tmp" /etc/sudoers.d/indtkp-token-rotate
trap - EXIT

install -o root -g root -m 0644 "$APP_DIR/deploy/telegram-filter.service" /etc/systemd/system/indtkp.service
install -o root -g root -m 0644 "$APP_DIR/deploy/indtkp-update.service" /etc/systemd/system/indtkp-update.service
install -o root -g root -m 0644 "$APP_DIR/deploy/indtkp-update.path" /etc/systemd/system/indtkp-update.path
systemctl daemon-reload

# Validate secrets/config before starting the Telegram listener.
echo "Checking VPS configuration..."
if ! systemd-run --quiet --wait --pipe --collect \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_USER" \
  --property=WorkingDirectory="$CURRENT" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=DEPLOYMENT_MODE=server \
  --property=Environment=PYTHONDONTWRITEBYTECODE=1 \
  "$CURRENT/.venv/bin/python" "$CURRENT/bot.py" --check; then
  echo "Configuration needs attention. Correct /etc/indtkp/config.json or rotate secrets," >&2
  echo "then rerun: bash /opt/indtkp/deploy/install.sh" >&2
  exit 1
fi

systemctl enable --now indtkp-update.path
systemctl enable --now indtkp.service
systemctl is-active --quiet indtkp.service || {
  echo "indtkp did not become Telegram-ready; inspect journalctl -u indtkp." >&2
  exit 1
}
echo
echo "indtkp is installed and Telegram-ready."
echo "Status:  systemctl status indtkp --no-pager"
echo "Logs:    journalctl -u indtkp -f"
echo "Update:  bash /opt/indtkp/deploy/update.sh (SSH) or /guncelle (authorized Telegram admin)"
echo "GH key:  /etc/indtkp.github.env (root:root 0600; rotate with configure-github-token.sh --replace)"
echo "Backup:  $BACKUP_DIR (root:root 0700; encrypted to $BACKUP_RECIPIENT)"
