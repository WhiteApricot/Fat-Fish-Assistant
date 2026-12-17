#!/bin/bash
set -eu
source "$(dirname "$0")/common.sh"
[[ $# -ge 1 && $# -le 2 && $1 =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$ && ${2:---offline} == --offline ]] || fail '用法：bash Linux/install.sh 版本名 [--offline]'
release=$base/releases/$1
[[ -f panel/node_modules/react/package.json ]] || fail '请先按锁文件安装面板依赖。'
if [[ ! -e "$instance" ]]; then
    bash Linux/build-release.sh "$release" "${@:2}"
fi
"$python" -B Linux/admin.py configure "$1"
units="$HOME/.config/systemd/user"
install -d -m 700 "$units"
install -m 600 Linux/fat-fish-{core,panel}.service "$units/"
system daemon-reload
echo '服务已登记，未启动或设置自启。使用 bash Linux/ffa.sh panel-start 与 bash Linux/ffa.sh start。'
