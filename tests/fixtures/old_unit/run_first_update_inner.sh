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
mkdir -p /etc/indtkp
mount --bind "$WORK/etcdir" /etc/indtkp || exit 93
install -m 0644 "$WORK/etcdir/indtkp.env" /etc/indtkp.env || exit 94
install -o root -g root -m 0600 "$WORK/etcdir/indtkp.github.env" /etc/indtkp.github.env || exit 95
mkdir -p /run/lock/indtkp
mount --bind "$WORK/rw_lock/indtkp" /run/lock/indtkp || exit 96
# sandbox icinde "indtkp" grubu (kilit dosyasi sahiplik kontrolu icin)
mount --bind "$WORK/group" /etc/group || exit 97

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
bash /opt/indtkp/current/deploy/update.sh manual
rc=$?
say "update.sh exit=$rc"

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
exit "$rc"
