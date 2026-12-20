#!/bin/bash
# Ubuntu host prerequisites only. Never starts the application or replaces system runtimes.
set -euo pipefail
umask 022
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 && $# == 0 ]] || fail 'Run as root without arguments.'
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]] || fail 'Expected Ubuntu 24.04 x86-64.'
[[ -f /sys/fs/cgroup/cgroup.controllers && -d /run/systemd/system ]] || fail 'Requires systemd and unified cgroup v2.'

packages=(python3.12 python3.12-venv build-essential ca-certificates curl xz-utils unzip
          dbus-user-session libgomp1 libgl1 libglib2.0-0t64 libseccomp2)
missing=()
for name in "${packages[@]}"; do
    if [[ $(dpkg-query -W -f='${db:Status-Status}' "$name" 2>/dev/null || true) != installed ]]; then
        missing+=("$name")
    fi
done
if (( ${#missing[@]} )); then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends --no-upgrade -y "${missing[@]}"
fi

base=/opt/fat-fish-assistant
state=/var/lib/fat-fish-assistant
cache=/var/cache/fat-fish-assistant
if ! id fatfish >/dev/null 2>&1; then
    useradd --create-home --user-group --home-dir "$state" --shell /bin/bash fatfish
fi
uid=$(id -u fatfish)
[[ $uid != 0 && $(id -gn fatfish) == fatfish && $(getent passwd fatfish | cut -d: -f6) == "$state" ]] ||
    fail 'Existing fatfish account does not match the service layout.'
for path in "$state" "$base" "$cache"; do
    [[ ! -L "$path" ]] || fail "Symlink not allowed: $path"
    if [[ ! -e "$path" ]]; then install -d -m 0700 -o fatfish -g fatfish "$path"; fi
    [[ -d "$path" && $(stat -c %u "$path") == "$uid" ]] || fail "Review owner: $path"
done
as_service() {
    runuser -u fatfish -- env -i HOME="$state" PATH="/usr/local/bin:$PATH" "$@"
}
as_service bash -eu <<'SETUP'
umask 077
cd /opt/fat-fish-assistant
chmod 0700 "$HOME"
mkdir -p runtime/sqlite/lib releases source
lib=$PWD/runtime/sqlite/lib
if [[ ! -e "$lib/libsqlite3.so.0" && ! -L "$lib/libsqlite3.so.0" ]]; then
    dir=$(mktemp -d "$lib/.compile-XXXXXXXX")
    trap 'rm -rf -- "$dir"' EXIT
    cd "$dir"
    curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 --max-time 180 \
        https://www.sqlite.org/2026/sqlite-amalgamation-3540100.zip -o sqlite.zip
    python3.12 -I -B - <<'PY'
import hashlib, pathlib, zipfile
with zipfile.ZipFile("sqlite.zip") as z:
    data = z.read("sqlite-amalgamation-3540100/sqlite3.c")
if hashlib.sha3_256(data).hexdigest() != "e2b869d3003b33c942b7dd7063604fbc53553e1b66609570df39b9b7b558ee81":
    raise SystemExit("SQLite amalgamation checksum mismatch")
pathlib.Path("sqlite3.c").write_bytes(data)
PY
    gcc -O2 -fPIC -shared -DSQLITE_THREADSAFE=1 -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_RTREE \
        -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_MATH_FUNCTIONS \
        -Wl,-soname,libsqlite3.so.0 sqlite3.c -o libsqlite3.so.0 -lm -ldl -pthread
    ln libsqlite3.so.0 "$lib/libsqlite3.so.0"
fi
LD_LIBRARY_PATH="$lib" python3.12 -I -B - <<'PY'
import sqlite3
if sqlite3.sqlite_version_info < (3, 51, 3):
    raise SystemExit("Existing SQLite does not satisfy the runtime requirement")
sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
print("SQLite and FTS5 verified", sqlite3.sqlite_version)
PY
SETUP

# Never shadow an unrelated system installation or overwrite package-managed files.
node=/usr/local/bin/node
npm=/usr/local/bin/npm
if [[ ! -e "$node" && ! -L "$node" ]]; then
    for path in /usr/bin/node /usr/bin/npm "$npm"; do
        [[ ! -e "$path" && ! -L "$path" ]] || fail "Existing runtime at $path. Review the Node and npm paths before continuing."
    done
    dest=/opt/node-v22.24.0-linux-x64
    [[ ! -e "$dest" && ! -L "$dest" ]] || fail "Review existing directory: $dest"
    work=$(mktemp -d /opt/.fatfish-node-XXXXXXXX)
    trap 'rm -rf -- "$work"' EXIT
    curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 --max-time 300 \
        https://nodejs.org/dist/v22.24.0/node-v22.24.0-linux-x64.tar.xz -o "$work/node.tar.xz"
    echo "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2  $work/node.tar.xz" | sha256sum -c -
    tar -xf "$work/node.tar.xz" -C "$work" --no-same-owner --no-same-permissions
    mv -T "$work/node-v22.24.0-linux-x64" "$dest"
    mkdir -p /usr/local/bin
    ln -s "$dest/bin/node" "$node"
    ln -s "$dest/bin/npm" "$npm"
fi
[[ -x "$node" && -x "$npm" ]] || fail 'Check /usr/local/bin/node and npm.'
as_service "$node" -e 'if (![22,24].includes(+process.versions.node.split(".")[0])) process.exit(1); console.log("Node", process.version)' ||
    fail 'Please provide a supported Node 22 or 24 runtime. Existing installation preserved.'
as_service "$npm" --version

unit="user@$uid.service"
dropin="/etc/systemd/system/$unit.d/delegate.conf"
if [[ ! -f "$dropin" ]]; then
    mkdir -p "$(dirname "$dropin")"
    (set -C; printf '[Service]\nDelegate=cpu memory pids\n' > "$dropin")
    systemctl daemon-reload
fi
if [[ $(loginctl show-user fatfish -p Linger --value 2>/dev/null || true) != yes ]]; then
    loginctl enable-linger fatfish
fi
systemctl is-active --quiet "$unit" || systemctl start "$unit"
controllers=" $(systemctl show "$unit" -p DelegateControllers --value) "
for controller in cpu memory pids; do
    [[ "$controllers" == *" $controller "* ]] || fail "Missing $controller delegation. Review user manager during maintenance."
done
printf 'User manager ready for fatfish. Delegated controllers:%s\n' "$controllers"
