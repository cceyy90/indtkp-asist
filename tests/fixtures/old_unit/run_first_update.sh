#!/usr/bin/env bash
# Eski (LogsDirectory'siz) updater unit sandbox'inda, YENI kodun
# update.sh'i ile guncelleme. Gercek deploy/update.sh kosturulur.
# Kullanim: first_update_test.sh <src> <work> <log> <success|failure>
set -uo pipefail
SRC=$1; WORK=$2; LOG=$3; MODE=${4:-failure}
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
exit 0
EOF
cat > "$WORK/bin/systemd-run" <<EOF
#!/bin/bash
if [[ "$MODE" == success ]]; then
  echo "Telegram bağlantısı doğrulandı."
  exit 0
fi
if [[ "$MODE" == exit42 ]]; then
  # Cikti uretmeyen, sifir disi cikan on kontrol.
  exit 42
fi
# Basarisiz on kontrol: yalnizca dogrulama satirlari, traceback yok.
echo "✗ config.json → source_chats boş. En az bir kanal/grup eklenmeli."
echo "✗ SESSION_STRING geçersiz (test)"
exit 3
EOF
chmod +x "$WORK/bin/"*
} >"$LOG" 2>&1 || { echo "HAZIRLIK HATASI"; cat "$LOG"; exit 1; }

mkdir -p "$WORK/var_log_writable"
export SRC WORK APP OLD_REV REPO MODE FIRST_UPDATE_UNIT
export PATH="$WORK/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
exec unshare -m --propagation private /usr/bin/bash "$(dirname "$0")/run_first_update_inner.sh"
