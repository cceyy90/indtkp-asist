#!/usr/bin/env bash
# Stage a release, validate it, atomically activate it, and restore the previous
# release if the systemd service does not report Telegram-ready.
set -euo pipefail
APP_DIR=/opt/indtkp
STATE_DIR=/etc/indtkp
ENV_FILE=/etc/indtkp.env
TOKEN_FILE=/etc/indtkp.github.env
SERVICE=indtkp.service
SERVICE_USER=indtkp
RELEASES="$APP_DIR/releases"
CURRENT="$APP_DIR/current"
REQUEST="$STATE_DIR/update-request.json"
PROCESSING="$STATE_DIR/update-request.processing.json"
STATE_WRITER="$APP_DIR/updateflow.py"
ASKPASS="$APP_DIR/deploy/git-askpass.sh"
MODE=${1:-manual}
if [[ "$MODE" != manual && "$MODE" != --telegram ]]; then
  echo "Usage: bash $APP_DIR/deploy/update.sh [--telegram]" >&2
  exit 2
fi
telegram=false
[[ "$MODE" == --telegram ]] && telegram=true

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run with sudo: sudo bash $APP_DIR/deploy/update.sh" >&2
  exit 1
fi
if [[ ! -d "$APP_DIR/.git" || ! -s "$ENV_FILE" || ! -s "$TOKEN_FILE" || -L "$TOKEN_FILE" || ! -x "$ASKPASS" ]]; then
  echo "Update prerequisites missing (Git checkout, Telegram env, GitHub read token, or askpass helper)." >&2
  exit 1
fi
if [[ $(stat -c '%u:%g:%a' "$TOKEN_FILE") != "0:0:600" ]]; then
  echo "Refusing unsafe GitHub token file; expected root:root 0600." >&2
  exit 1
fi
if [[ ! -L "$CURRENT" || ! -d "$RELEASES" ]]; then
  echo "Release layout is not installed; run deploy/install.sh first." >&2
  exit 1
fi
remote=$(git -C "$APP_DIR" remote get-url origin)
if [[ "$remote" != "https://github.com/cnbrkc/indtkp-asist.git" && "$remote" != "https://github.com/cnbrkc/indtkp-asist" ]]; then
  echo "Refusing update: origin must be the clean HTTPS repository URL (no embedded credentials)." >&2
  exit 1
fi
if [[ -n "$(git -C "$APP_DIR" status --porcelain)" ]]; then
  echo "Refusing update: $APP_DIR has local edits. Persistent state belongs under $STATE_DIR." >&2
  exit 1
fi

mkdir -p "$STATE_DIR" "$RELEASES"
exec 9>"$STATE_DIR/update.lock"
if ! flock -w 1800 9; then
  echo "Another deployment is still running; update lock timed out." >&2
  exit 1
fi

request_id=""
request_chat=""
old_rev=$(git -C "$APP_DIR" rev-parse HEAD)
new_rev=""
old_target=$(readlink -f "$CURRENT")
new_target=""
stage=""
switched=0
candidate_created=0

if [[ "$telegram" == true ]]; then
  if [[ ! -s "$REQUEST" ]]; then
    echo "No Telegram update request is queued." >&2
    exit 1
  fi
  readarray -t request_fields < <(python3 - "$REQUEST" <<'PY'
import json, re, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    rid = str(data.get("request_id", ""))
    chat = str(int(data.get("chat_id", 0)))
    if not re.fullmatch(r"[0-9a-f]{32}", rid) or chat == "0":
        raise ValueError
    print(rid)
    print(chat)
except Exception:
    raise SystemExit(1)
PY
  )
  if (( ${#request_fields[@]} != 2 )); then
    echo "Queued Telegram update request is invalid." >&2
    exit 1
  fi
  request_id=${request_fields[0]}
  request_chat=${request_fields[1]}
  mv -- "$REQUEST" "$PROCESSING"
  python3 "$STATE_WRITER" running --request-id "$request_id" --old-rev "$old_rev" \
    --message "Güncelleme başladı; etkin sürüm korunuyor." || true
fi

set_result() {
  local outcome=$1 message=$2
  if [[ "$telegram" == true && -n "$request_id" ]]; then
    python3 "$STATE_WRITER" "$outcome" --request-id "$request_id" \
      --old-rev "$old_rev" --new-rev "$new_rev" --message "$message" || true
  fi
}

cleanup_stage() {
  if [[ -n "$stage" && -d "$stage" && "$stage" == "$RELEASES"/.stage-* ]]; then
    rm -rf -- "$stage"
  fi
}

rollback_and_fail() {
  local message=$1
  local rollback_ok=true
  if (( switched )); then
    echo "Candidate failed Telegram readiness; restoring previous release $old_rev." >&2
    local restore_link="$APP_DIR/.current.rollback.$$"
    ln -s "$old_target" "$restore_link"
    mv -Tf -- "$restore_link" "$CURRENT"
    systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
    if ! systemctl restart "$SERVICE"; then
      rollback_ok=false
      message="$message Previous release was selected, but its service did not report ready; inspect journalctl."
    fi
    switched=0
  fi
  cleanup_stage
  if (( candidate_created )) && [[ -n "$new_target" && "$new_target" == "$RELEASES"/* && "$new_target" != "$old_target" ]]; then
    rm -rf -- "$new_target"
    candidate_created=0
  fi
  set_result failed "$message"
  rm -f -- "$PROCESSING"
  echo "$message" >&2
  if [[ "$rollback_ok" != true ]]; then
    systemctl --no-pager --full status "$SERVICE" || true
  fi
  exit 1
}

# The PAT is only exposed to this Git process through an askpass helper. It is
# neither put in origin nor passed as a command-line argument; suppress Git's
# raw transport error so no server-supplied text can leak into Telegram/logs.
# shellcheck disable=SC1090
source "$TOKEN_FILE"
if [[ -z "${GH_READ_TOKEN:-}" ]]; then
  set_result failed "GitHub erişim token'ı boş; root token dosyasını yenileyin."
  rm -f -- "$PROCESSING"
  echo "GitHub read token is empty." >&2
  exit 1
fi
if ! GH_READ_TOKEN="$GH_READ_TOKEN" GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0 \
  git -C "$APP_DIR" -c credential.helper= fetch --prune origin main >/dev/null 2>/dev/null; then
  unset GH_READ_TOKEN
  set_result failed "GitHub erişimi başarısız (token süresi, repo salt-okunur yetkisi veya ağ kontrol edilmeli). Etkin sürüm değişmedi."
  rm -f -- "$PROCESSING"
  echo "GitHub fetch failed; active release was not changed." >&2
  exit 1
fi
unset GH_READ_TOKEN
new_rev=$(git -C "$APP_DIR" rev-parse origin/main)
old_target=$(readlink -f "$CURRENT")
old_release_rev=$(basename "$old_target")
if [[ "$old_release_rev" == "$new_rev" ]]; then
  new_rev=$old_release_rev
  set_result succeeded "Zaten main'in güncel sürümünde; değişiklik uygulanmadı."
  rm -f -- "$PROCESSING"
  echo "Already up to date ($new_rev)."
  exit 0
fi
if [[ ! "$new_rev" =~ ^[0-9a-f]{40}$ || "$old_target" != "$RELEASES"/* ]]; then
  rollback_and_fail "Güncelleme commit'i veya etkin release yolu geçersiz; mevcut sürüm korunuyor."
fi

stage="$RELEASES/.stage-$new_rev-$$"
new_target="$RELEASES/$new_rev"
if [[ -e "$new_target" ]]; then
  rollback_and_fail "Aynı commit için bozuk/eski release dizini bulundu; etkin sürüm korunuyor."
fi
mkdir -m 0755 "$stage"
if ! git -C "$APP_DIR" archive "$new_rev" | tar -x -C "$stage"; then
  rollback_and_fail "Yeni kod release dizinine çıkarılamadı; etkin sürüm korunuyor."
fi
if ! python3 -m venv "$stage/.venv"; then
  rollback_and_fail "Yeni release için Python ortamı oluşturulamadı; etkin sürüm korunuyor."
fi
if ! "$stage/.venv/bin/python" -m pip install --disable-pip-version-check -r "$stage/requirements.txt" >/dev/null; then
  rollback_and_fail "Yeni sürüm bağımlılıkları yüklenemedi; etkin sürüm korunuyor."
fi
if ! systemd-run --quiet --wait --pipe --collect \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_USER" \
  --property=WorkingDirectory="$stage" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=DEPLOYMENT_MODE=server \
  --property=Environment=PYTHONDONTWRITEBYTECODE=1 \
  "$stage/.venv/bin/python" "$stage/bot.py" --check >/dev/null; then
  rollback_and_fail "Yeni sürüm config/secrets ön kontrolünü geçemedi; etkin sürüm korunuyor."
fi

mv -- "$stage" "$new_target"
stage=""
candidate_created=1
next_link="$APP_DIR/.current.next.$$"
ln -s "$new_target" "$next_link"
mv -Tf -- "$next_link" "$CURRENT"
switched=1
if ! systemctl restart "$SERVICE" || ! systemctl is-active --quiet "$SERVICE"; then
  rollback_and_fail "Yeni sürüm Telegram-ready durumuna ulaşamadı; eski sürüme dönülüyor."
fi
# Advance the control checkout only after the new service reported READY=1.
if ! git -C "$APP_DIR" reset --hard "$new_rev" >/dev/null 2>&1; then
  rollback_and_fail "Yeni servis hazırlandı ancak kontrol checkout'u güncellenemedi; eski sürüme dönülüyor."
fi
switched=0
set_result succeeded "Güncelleme tamamlandı; Telegram bağlantısı ve servis readiness doğrulandı."
rm -f -- "$PROCESSING"
echo "Updated indtkp: $old_release_rev -> $new_rev (systemd READY=1)."
systemctl --no-pager --full status "$SERVICE"
