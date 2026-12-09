#!/usr/bin/env bash
set -uo pipefail
say() { printf '\n### %s\n' "$*"; }

# ==== unit sandbox'i: ProtectSystem=strict ====
# Yazilabilir: /opt/indtkp /etc/indtkp /run/lock/indtkp (+ LogsDirectory)
# FIRST_UPDATE_UNIT=old  -> LogsDirectory yok, /var/log salt-okunur
# FIRST_UPDATE_UNIT=new  -> LogsDirectory var, /var/log/indtkp-update yazilabilir
UNIT_KIND=${FIRST_UPDATE_UNIT:-old}
mount -t tmpfs tmpfs /var/log || exit 90
mkdir -p /var/log/indtkp-update || exit 89
if [[ $UNIT_KIND == new ]]; then
  mkdir -p "$WORK/var_log_writable/indtkp-update"
  mount --bind "$WORK/var_log_writable/indtkp-update" /var/log/indtkp-update || exit 91
  chown 0:0 /var/log/indtkp-update; chmod 0700 /var/log/indtkp-update
else
  mount --bind "$WORK/ro_varlog" /var/log && mount -o remount,bind,ro /var/log || exit 91
fi
mount --bind "$WORK/rw_opt" /opt || exit 92
# /etc'yi sandbox icinde tmpfs yap: test gercek /etc dosyalarini asla yazmaz.
mount -t tmpfs tmpfs /etc || exit 93
cp -a "$WORK/etc_snapshot/." /etc/ || exit 93
mkdir -p /etc/indtkp
mount --bind "$WORK/etcdir" /etc/indtkp || exit 93
printf 'API_ID=12345\nAPI_HASH=fake-api-hash\nSESSION_STRING=fake-session\nNOTIFY_BOT_TOKEN=fake-bot-token\nCONFIG_FILE=/etc/indtkp/config.json\n' > /etc/indtkp.env || exit 94
printf 'GH_READ_TOKEN=dummy\n' > /etc/indtkp.github.env || exit 95
chmod 0600 /etc/indtkp.github.env
# Phase 2 yedek kapsamindaki kalici dosyalar (asla gercek /etc'ye yazilmaz).
printf '{"control_chat":1,"source_cursors":{"123":456}}\n' > /etc/indtkp/config.json || exit 97
printf '{"watches":["fake-product"]}\n' > /etc/indtkp/product_watches.json || exit 97
# Sentinels represent any separately maintained runtime session/key files.
printf 'fake-session-file\n' > /etc/indtkp/test.session || exit 97
printf 'fake-private-key\n' > /etc/indtkp/test.key || exit 97
mkdir -p "$WORK/state-before" || exit 97
cp /etc/indtkp.env /etc/indtkp.github.env /etc/indtkp/config.json \
  /etc/indtkp/product_watches.json /etc/indtkp/test.session /etc/indtkp/test.key "$WORK/state-before/" || exit 97
# Yalnizca ACIK sertifika taklit edilir; ozel anahtar hicbir zaman yok.
if [[ $TEST_MODE != backup-missing-key ]]; then
  printf -- '-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n' > "$INDTKP_BACKUP_RECIPIENT"
fi
[[ -e "$INDTKP_BACKUP_RECIPIENT" ]] && chown 0:0 "$INDTKP_BACKUP_RECIPIENT" && chmod 0644 "$INDTKP_BACKUP_RECIPIENT"
mkdir -p /run/lock/indtkp
mount --bind "$WORK/rw_lock/indtkp" /run/lock/indtkp || exit 96

if [[ $UNIT_KIND == new ]]; then
  say "SANDBOX = yeni unit (LogsDirectory=/var/log/indtkp-update)"
  mkdir -p /var/log/indtkp-update 2>/dev/null && say "OK: /var/log/indtkp-update yazilabilir"
else
  say "SANDBOX = eski unit (LogsDirectory YOK)"
  if mkdir -p /var/log/indtkp-update 2>/dev/null; then
    say "BEKLENMEYEN: /var/log yazilabilir"
  else
    say "OK: /var/log salt-okunur; tercih edilen yol yazilamaz (fallback bekleniyor)"
  fi
fi

say "ExecStart yolu: /opt/indtkp/current/deploy/update.sh (YENI kod)"
mode=manual
if [[ "$TEST_MODE" == telegram-* ]]; then
  mode=--telegram
  printf '{"request_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","chat_id":123,"requested_by":123}\n' > /etc/indtkp/update-request.json
  printf '{"request_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","status":"queued","chat_id":123,"notified":false}\n' > /etc/indtkp/update-status.json
fi
bash /opt/indtkp/current/deploy/update.sh "$mode"
rc=$?
say "update.sh exit=$rc"

# Test iletisimi: gercek update.sh'in yakaladigi cikis kodu ve tutulan kayit.
STATE_FILE=/var/tmp/indtkp-first-update-harness.state
: > "$STATE_FILE"
chmod 0666 "$STATE_FILE"
for f in /var/log/indtkp-update "$APP/.git/indtkp-update-diagnostics"; do
  [[ -d $f ]] || continue
  for log in "$f"/update-preflight-failure-*.log; do
    [[ -f $log ]] || continue
    printf 'capture_path=%s\n' "$log" >> "$STATE_FILE"
    printf 'capture_size=%s\n' "$(stat -c '%s' "$log")" >> "$STATE_FILE"
    grep -a -o 'çıkış kodu [0-9]*' "$log" 2>/dev/null | head -1 \
      | sed 's/çıkış kodu /capture_exit_code="/; s/$/"/' >> "$STATE_FILE"
  done
done

say "TANI DIZINLERI"
for d in /var/log/indtkp-update "$APP/.git/indtkp-update-diagnostics"; do
  if [[ -d $d ]]; then printf '  %s -> %s %s\n' "$d" "$(stat -c '%U:%G' "$d")" "$(stat -c '%a' "$d")"; else printf '  %s -> yok\n' "$d"; fi
done
say "TUTULAN TANI KAYITLARI"
find /var/log/indtkp-update "$APP/.git/indtkp-update-diagnostics" -maxdepth 1 -type f 2>/dev/null | sed 's/^/  /'
say "GECICI KAYIT KALDI MI"
find /var/log/indtkp-update "$APP/.git/indtkp-update-diagnostics" -maxdepth 1 -name '.update-preflight.*' 2>/dev/null | sed 's/^/  /'
say "ETKIN RELEASE"
readlink -f "$APP/current"
say "ESKI RELEASE (beklenen: $OLD_REV)"
echo "$OLD_REV"
say "SERVICE STATE"
cat /run/lock/indtkp/service.state
say "UPDATE STATUS"
if [[ -f /etc/indtkp/update-status.json ]]; then
  python3 -c 'import json; d=json.load(open("/etc/indtkp/update-status.json")); print(d.get("status", "")); print(d.get("message", ""))'
fi
say "UPDATE RECORDS"
for path in /etc/indtkp/update-request.json /etc/indtkp/update-request.processing.json /etc/indtkp/update-transaction.json; do
  if [[ -e "$path" ]]; then echo "${path##*/}: present"; else echo "${path##*/}: absent"; fi
done
say "RUNNING RELEASE"
cat /run/lock/indtkp/running.release 2>/dev/null || true
say "SYSTEMCTL START CALLS"
cat /run/lock/indtkp/systemctl-start.calls 2>/dev/null || true
say "CREDENTIALS AT START"
cat /run/lock/indtkp/credentials-at-start 2>/dev/null || true
say "PERSISTENT STATE"
for path in /etc/indtkp.env /etc/indtkp.github.env /etc/indtkp/config.json \
  /etc/indtkp/product_watches.json /etc/indtkp/test.session /etc/indtkp/test.key; do
  if cmp -s "$path" "$WORK/state-before/${path##*/}"; then
    echo "${path##*/}: preserved"
  else
    echo "${path##*/}: changed"
  fi
done
say "YEDEK DIZINI (tercih edilen: $INDTKP_BACKUP_DIR)"
_backup_dirs=("$INDTKP_BACKUP_DIR" "$APP/.git/indtkp-backups")
for _dir in "${_backup_dirs[@]}"; do
  if [[ -d $_dir ]]; then
    printf '  %s -> %s %s\n' "$_dir" "$(stat -c '%U:%G' "$_dir")" "$(stat -c '%a' "$_dir")"
    for _file in "$_dir"/*.cms "$_dir"/*.manifest.json; do
      [[ -f $_file ]] || continue
      printf '  %s -> %s %s %s B\n' "$(basename "$_file")" "$(stat -c '%U:%G' "$_file")" \
        "$(stat -c '%a' "$_file")" "$(stat -c '%s' "$_file")"
    done
  else
    printf '  %s -> yok\n' "$_dir"
  fi
done
say "GECICI YEDEK DIZINI"
find "$INDTKP_BACKUP_WORK_DIR" -mindepth 1 2>/dev/null | sed 's/^/  /'
say "SYSTEMCTL STOP CALLS"
cat /run/lock/indtkp/systemctl-stop.calls 2>/dev/null || true
exit "$rc"
