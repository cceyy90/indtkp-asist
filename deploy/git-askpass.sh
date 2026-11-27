#!/bin/sh
# Git's HTTPS prompt adapter. The token is read from the updater process environment;
# it is never placed in the remote URL, command arguments, or Git output.
set -eu
prompt=${1:-}
case "$prompt" in
  *Username*) printf '%s\n' 'x-access-token' ;;
  *Password*)
    if [ -z "${GH_READ_TOKEN:-}" ]; then
      echo 'GitHub read token is unavailable.' >&2
      exit 1
    fi
    printf '%s\n' "$GH_READ_TOKEN"
    ;;
  *) exit 1 ;;
esac
