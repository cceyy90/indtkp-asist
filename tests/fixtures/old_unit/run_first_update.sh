#!/usr/bin/env bash
# Eski (LogsDirectory'siz) updater unit sandbox'inda, YENI kodun
# update.sh'i ile guncelleme. Gercek deploy/update.sh kosturulur.
# Kullanim: first_update_test.sh <src> <work> <log> <success|failure>
set -uo pipefail
SRC=$1; WORK=$2; LOG=$3; TEST_MODE=${4:-failure}
FIRST_UPDATE_UNIT=${5:-old}
say() { printf '\n### %s\n' "$*"; }
{
set -e
rm -rf "$WORK"; mkdir -p "$WORK"/{rw_opt,ro_varlog,etcdir,rw_lock,bin,repo}
chmod 755 "$WORK"

# ---- staged edilecek yeni surum (fake git archive kaynagi) ----
REPO=$WORK/repo
# calisma agacini (commit'lenmemis PR degisiklikleri dahil) kopyala
tar -C "$SRC" --exclude=.venv --exclude=.git --exclude=__pycache__ --exclude=tests -cf - . | tar -x -C "$REPO"
git -C "$REPO" init -q
git -C "$REPO" config user.email t@t; git -C "$REPO" config user.name t
git -C "$REPO" add -A; git -C "$REPO" commit -qm new

# ---- /opt/indtkp: eski commit'li klon ----
APP=$WORK/rw_opt/indtkp
mkdir -p "$APP" "$APP/releases"
git -C "$APP" init -q
git -C "$APP" config user.email t@t; git -C "$APP" config user.name t
git -C "$APP" remote add origin https://github.com/cceyy90/indtkp-asist.git
echo x > "$APP/tracked"; git -C "$APP" add -A; git -C "$APP" commit -qm base
OLD_REV=$(git -C "$APP" rev-parse HEAD)

# ---- ETKIN release: YENI kod (ilk guncelleme basarili olduktan sonraki durum) ----
CUR=$APP/releases/$OLD_REV
mkdir -p "$CUR"
tar -C "$REPO" --exclude=.git -cf - . | tar -x -C "$CUR"
python3 -m venv "$CUR/.venv"
"$CUR/.venv/bin/python" -m pip install --disable-pip-version-check --no-cache-dir -q -r "$CUR/requirements.txt"
# baglanti sandbox icindeki yolu gostermeli (/opt/indtkp)
ln -sfn "/opt/indtkp/releases/$OLD_REV" "$APP/current"

# ---- /etc/indtkp.env, token, lock ----
echo 'DUMMY=1' > "$WORK/etcdir/indtkp.env"
echo 'GH_READ_TOKEN=dummy' > "$WORK/etcdir/indtkp.github.env"; chmod 600 "$WORK/etcdir/indtkp.github.env"
mkdir -p "$WORK/rw_lock/indtkp"; install -m 0660 /dev/null "$WORK/rw_lock/indtkp/update.lock"
echo active > "$WORK/rw_lock/indtkp/service.state"
chown 0:4321 "$WORK/rw_lock/indtkp/update.lock"
# Sandbox icinde /etc tmpfs olacak; gercek /etc'ten kopya al ve test grubunu ekle.
mkdir -p "$WORK/etc_snapshot"
cp -a /etc/. "$WORK/etc_snapshot/" 2>/dev/null || true
printf 'indtkp:x:4321:\n' >> "$WORK/etc_snapshot/group"

# ---- sahte komutlar ----
cat > "$WORK/bin/git" <<'EOF'
#!/bin/bash
args=("$@")
if [[ "${args[0]}" == "-C" ]]; then DIR=${args[1]}; rest=("${args[@]:2}"); else DIR="."; rest=("${args[@]}"); fi
case "${rest[0]:-}" in
  fetch)
    newrev=$(/usr/bin/git -C "$REPO" rev-parse HEAD)
    /usr/bin/git -C "$DIR" update-ref refs/remotes/origin/main "$newrev"; exit 0;;
  archive)
    rev=${rest[1]}
    if ! /usr/bin/git -C "$REPO" cat-file -e "$rev^{tree}" 2>/dev/null; then
      rev=$(/usr/bin/git -C "$REPO" rev-parse HEAD)   # sahte origin/main -> yeni commit
    fi
    exec /usr/bin/git -C "$REPO" archive "$rev";;
  status) exit 0;;
esac
exec /usr/bin/git "$@"
EOF
cat > "$WORK/bin/systemctl" <<'EOF'
#!/bin/bash
cmd=${1:-}
case "$cmd" in
  is-active)
    if [[ $(cat /run/lock/indtkp/service.state 2>/dev/null || true) == active ]]; then
      exit 0
    fi
    exit 1 ;;
  stop)
    printf 'stop\n' >> /run/lock/indtkp/systemctl-stop.calls
    echo inactive > /run/lock/indtkp/service.state
    if [[ "$TEST_MODE" == checkpoint-timeout || "$TEST_MODE" == stop-fail ]]; then exit 1; fi
    exit 0 ;;
  start|restart)
    current=$(basename "$(readlink -f /opt/indtkp/current)")
    if [[ "$TEST_MODE" == ready-fail && "$current" != "$OLD_REV" ]]; then
      echo inactive > /run/lock/indtkp/service.state
      exit 1
    fi
    echo active > /run/lock/indtkp/service.state
    exit 0 ;;
  show)
    case "$*" in
      *ExecMainCode*) [[ $(cat /run/lock/indtkp/service.state 2>/dev/null || true) == active ]] && echo 0 || { [[ "$TEST_MODE" == checkpoint-timeout ]] && echo 2 || echo 1; } ;;
      *ExecMainStatus*) [[ "$TEST_MODE" == checkpoint-timeout ]] && echo 9 || echo 0 ;;
    esac
    exit 0 ;;
  reset-failed|status|--no-pager) exit 0 ;;
esac
exit 1
EOF
cat > "$WORK/bin/sleep" <<'EOF'
#!/bin/bash
request=/etc/indtkp/update-checkpoint-request.json
result=/etc/indtkp/update-checkpoint-result.json
if [[ -s "$request" && ! -s "$result" && "$TEST_MODE" != checkpoint-timeout ]]; then
  status=succeeded
  [[ "$TEST_MODE" == checkpoint-fail ]] && status=failed
  python3 - "$request" "$result" "$status" <<'PY'
import json, sys
request = json.load(open(sys.argv[1], encoding="utf-8"))
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump({"request_id": request["request_id"], "status": sys.argv[3]}, handle)
PY
fi
if [[ "$TEST_MODE" == checkpoint-timeout ]]; then exec /bin/sleep "$@"; fi
exit 0
EOF
cat > "$WORK/bin/systemd-run" <<'EOF'
#!/bin/bash
case "$TEST_MODE" in
  success|ready-fail|checkpoint-fail|checkpoint-timeout|stop-fail|backup-*)
    echo "Telegram bağlantısı doğrulandı."
    exit 0 ;;
esac
if [[ "$TEST_MODE" == exit42 ]]; then
  # Cikti uretmeyen, sifir disi cikan on kontrol.
  exit 42
fi
# Basarisiz on kontrol: yalnizca dogrulama satirlari, traceback yok.
echo "✗ config.json → source_chats boş. En az bir kanal/grup eklenmeli."
echo "✗ SESSION_STRING geçersiz (test)"
exit 3
EOF
# Phase 2 icin sahte openssl: gercek anahtar/sertifika gerekmez. "Sifreleme"
# duz arsivi kopyalar; boylece testler arsivin gercek icerigini denetleyebilir.
cat > "$WORK/bin/openssl" <<'EOF'
#!/bin/bash
sub=${1:-}
case "$sub" in
  version)
    if [[ ${FAKE_OPENSSL_MODE:-} == old-openssl ]]; then
      echo "OpenSSL 1.1.1w  11 Sep 2023"
      exit 0
    fi
    echo "OpenSSL 3.0.20 7 Apr 2026 (Library: OpenSSL 3.0.20 7 Apr 2026)"
    exit 0 ;;
  x509)
    shift
    for arg in "$@"; do
      case "$arg" in
        -checkend)
          [[ ${FAKE_OPENSSL_MODE:-} == bad-cert ]] && exit 1
          exit 0 ;;
        -serial)
          [[ ${FAKE_OPENSSL_MODE:-} == bad-cert ]] && exit 1
          echo "serial=A1B2C3D4"
          exit 0 ;;
        -issuer)
          [[ ${FAKE_OPENSSL_MODE:-} == bad-cert ]] && exit 1
          echo "issuer=C = TR, O = Indtkp, CN = indtkp-backup"
          exit 0 ;;
        -outform) printf 'FAKE-DER'; exit 0 ;;
      esac
    done
    exit 0 ;;
  cms)
    args=("$@"); mode=""; inp=""; out=""
    for ((i = 0; i < ${#args[@]}; i++)); do
      case "${args[i]}" in
        -encrypt) mode=encrypt ;;
        -cmsout) mode=print ;;
        -in) inp=${args[i+1]} ;;
        -out) out=${args[i+1]} ;;
      esac
    done
    if [[ $mode == encrypt ]]; then
      [[ ${FAKE_OPENSSL_MODE:-} == encrypt-fail ]] && exit 1
      cp -- "$inp" "$out"
      exit 0
    fi
    [[ ${FAKE_OPENSSL_MODE:-} == parse-error ]] && exit 1
    if [[ ${FAKE_OPENSSL_MODE:-} == parse-fail ]]; then
      echo "  algorithm: aes-256-gcm"
      exit 0
    fi
    echo "        d.issuerAndSerialNumber:"
    echo "          issuer: C=TR, O=Indtkp, CN=indtkp-backup"
    echo "          serialNumber: 0xA1B2C3D4"
    echo "  algorithm: aes-256-gcm"
    exit 0 ;;
esac
exit 1
EOF
chmod +x "$WORK/bin/"*
} >"$LOG" 2>&1 || { echo "HAZIRLIK HATASI"; cat "$LOG"; exit 1; }

mkdir -p "$WORK/var_log_writable"
export SRC WORK APP OLD_REV REPO TEST_MODE FIRST_UPDATE_UNIT
if [[ "$TEST_MODE" == checkpoint-timeout ]]; then export INDTKP_CHECKPOINT_WAIT_SECONDS=1; fi
# Yedek yollari sandbox icinde kalir: gercek /var/backups'a asla yazilmaz.
export INDTKP_BACKUP_DIR=/var/log/indtkp-backups
export INDTKP_BACKUP_WORK_DIR=/opt/indtkp-backup-work
export INDTKP_BACKUP_RECIPIENT=/etc/indtkp-backup-recipient.pem
case "$TEST_MODE" in
  backup-bad-key) export FAKE_OPENSSL_MODE=bad-cert ;;
  backup-encrypt-fail) export FAKE_OPENSSL_MODE=encrypt-fail ;;
  backup-verify-fail) export FAKE_OPENSSL_MODE=parse-fail ;;
  backup-missing-key) export INDTKP_BACKUP_RECIPIENT=/etc/indtkp-backup-recipient-absent.pem ;;
  backup-old-openssl) export FAKE_OPENSSL_MODE=old-openssl ;;
  *) export FAKE_OPENSSL_MODE=ok ;;
esac
export PATH="$WORK/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/sbin:/bin"
exec unshare -m --propagation private /usr/bin/bash "$(dirname "$0")/run_first_update_inner.sh"
