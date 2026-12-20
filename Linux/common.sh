# Sourced by install.sh and ffa.sh. No root execution or system-wide services.
set -euo pipefail
umask 077
base=/opt/fat-fish-assistant
src=$base/source
state=/var/lib/fat-fish-assistant
instance=$state/instance
python=$base/runtime/venv/bin/python
core=fat-fish-core.service
panel=fat-fish-panel.service
fail() { echo "$*" >&2; exit 1; }
[[ $(id -un) == fatfish ]] || fail '请使用 fatfish 账户运行。'
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export LD_LIBRARY_PATH=$base/runtime/sqlite/lib
export PYTHONPATH=$src
system() { systemctl --user --no-ask-password "$@"; }
system show-environment >/dev/null || fail '请先检查用户服务、用户总线和 linger。'
cd "$src"
