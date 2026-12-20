#!/bin/bash
# Build a sealed candidate. Existing instances are never activated here.
set -euo pipefail
source "$(dirname "$0")/common.sh"
cache=/var/cache/fat-fish-assistant
[[ $# -ge 1 && $# -le 2 && $1 =~ ^/opt/fat-fish-assistant/releases/[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$ && ${2:---offline} == --offline ]] || fail 'Usage: build-release.sh /opt/fat-fish-assistant/releases/VERSION [--offline]'
[[ ! -L "$1" && ! -L "$instance" ]] || fail 'Refusing symbolic release or instance.'
args=(--release "$1" --instance "$instance" --venv "$base/runtime/venv" --cache "$cache")
if [[ -e "$instance" ]]; then
    args+=(--build-only)
fi
if [[ -n ${FFA_REUSE_RELEASE:-} ]]; then
    args+=(--reuse-release "$FFA_REUSE_RELEASE")
fi
exec python3.12 -B -m fat_fish_management.linux_install "${args[@]}" "${@:2}"
