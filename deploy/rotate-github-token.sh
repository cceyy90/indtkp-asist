#!/usr/bin/env bash
# Root-only validator/atomic writer. Token arrives only on stdin, never argv.
set -euo pipefail
APP_DIR=/opt/indtkp
SECRET_FILE=/etc/indtkp.github.env
ASKPASS="$APP_DIR/current/deploy/git-askpass.sh"
LOCK_FILE=/run/lock/indtkp/update.lock
REQUEST_FILE=/etc/indtkp/update-request.json
PROCESSING_FILE=/etc/indtkp/update-request.processing.json
TRANSACTION_FILE=/etc/indtkp/update-transaction.json
CHECKPOINT_REQUEST_FILE=/etc/indtkp/update-checkpoint-request.json

[[ $# -eq 0 ]] || exit 4
[[ ${EUID:-$(id -u)} -eq 0 ]] || exit 4
[[ -d "$APP_DIR/.git" && -x "$ASKPASS" ]] || exit 4
[[ ! -L /run/lock/indtkp && -d /run/lock/indtkp && ! -L "$LOCK_FILE" && -f "$LOCK_FILE" ]] || exit 4
[[ $(stat -c '%u:%g:%a' "$LOCK_FILE") == "0:$(getent group indtkp | cut -d: -f3):660" ]] || exit 4
remote=$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)
[[ "$remote" == "https://github.com/cceyy90/indtkp-asist.git" || "$remote" == "https://github.com/cceyy90/indtkp-asist" ]] || exit 4

IFS= read -r token || [[ -n ${token:-} ]]
if [[ ! ${token:-} =~ ^github_pat_[A-Za-z0-9_]{29,245}$ ]]; then
  unset token
  exit 2
fi

exec 9>>"$LOCK_FILE"
if ! flock -n 9; then
  unset token
  exit 3
fi
if [[ -e "$REQUEST_FILE" || -e "$PROCESSING_FILE" || -e "$TRANSACTION_FILE" || -e "$CHECKPOINT_REQUEST_FILE" ]]; then
  unset token
  exit 3
fi

# Avoid ambient Git tracing or credential helpers; silence all transport errors.
unset GIT_TRACE GIT_TRACE_PACKET GIT_TRACE_CURL GIT_CURL_VERBOSE GIT_TRACE2 GIT_TRACE2_EVENT GIT_TRACE2_PERF
if ! GH_READ_TOKEN="$token" GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0 \
  git -C "$APP_DIR" -c credential.helper= ls-remote --exit-code origin refs/heads/main >/dev/null 2>&1; then
  unset token GH_READ_TOKEN
  exit 2
fi

umask 077
tmp_file=$(mktemp /etc/.indtkp.github.env.XXXXXX)
cleanup() {
  rm -f -- "$tmp_file"
  unset token GH_READ_TOKEN
}
trap cleanup EXIT HUP INT TERM
printf 'GH_READ_TOKEN=%s\n' "$token" > "$tmp_file"
chown root:root "$tmp_file"
chmod 0600 "$tmp_file"
mv -f -- "$tmp_file" "$SECRET_FILE"
unset token GH_READ_TOKEN
trap - EXIT HUP INT TERM
printf 'Token rotation validated and completed.\n'
