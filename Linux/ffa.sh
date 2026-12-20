#!/bin/bash
set -eu
source "$(dirname "$0")/common.sh"
llbot=ffa-llbot.service
unit="$HOME/.config/systemd/user/$llbot"
managed() { [[ -f "$unit" && ! -L "$unit" ]] && cmp -s "Linux/$llbot" "$unit"; }
services=("$core")
if managed; then
    services+=("$llbot")
elif [[ -e "$unit" || -L "$unit" ]]; then
    echo '检测到未受管的同名 QQ 服务，请单独核对其状态和自启设置。' >&2
    case ${1:-} in
        start|restart|enable|backup|restore|upgrade|rollback|recover-upgrade|llbot-bind) exit 1 ;;
    esac
fi
case ${1:-} in
    llbot-bind)
        [[ $# == 2 && $2 =~ ^[1-9][0-9]*$ ]] || fail '请提供机器人 QQ 号码。'
        system is-active --quiet "$llbot" && fail '请先停止 QQ 服务。'
        "$python" -B Linux/llbot.py bind "$2" ;;
    llbot-install)
        [[ ! -e "$unit" && ! -L "$unit" ]] || fail '已存在同名服务，请先停止并备份原服务。'
        system is-active --quiet "$llbot" && fail '请先停止原服务。'
        [[ -x /usr/local/bin/node ]] || fail '请先完成 Node.js 安装。'
        if [[ $# == 2 && $2 == --reuse ]]; then
            [[ -f "$state/llbot-9.0.13/bin/llbot/llbot.js" ]] || fail '找不到保留的 LLBot 目录。'
        else
            [[ $# == 2 && $2 == /* ]] || fail '请提供官方 Linux x64 CLI ZIP 的绝对路径。'
            python3 -B Linux/llbot.py prepare "$2"
        fi
        install -d -m 700 "$(dirname "$unit")"
        install -m 600 "Linux/$llbot" "$unit"
        if ! system daemon-reload || ! "$python" -B Linux/llbot.py attach; then
            unlink "$unit"
            system daemon-reload
            fail '登记未完成，已保留安装目录。核对配置后使用 llbot-install --reuse。'
        fi
        echo 'LLBot 服务已登记，尚未启动。'
        ;;
    llbot-remove)
        managed || fail '服务与受管版本不符，请人工核对。'
        system disable --now "$llbot"
        "$python" -B Linux/llbot.py detach
        unlink "$unit"
        system daemon-reload
        echo '已解除 LLBot 服务登记，保留安装目录和数据。'
        ;;
    llbot-start|llbot-stop|llbot-restart)
        managed || fail '请先登记 LLBot 服务。'
        system "${1#llbot-}" "$llbot" ;;
    llbot-check)
        managed && system is-active --quiet "$llbot" && system is-active --quiet "$core" || fail '请先启动 LLBot 和核心。'
        "$python" -B Linux/llbot.py check ;;
    start|stop|restart) system "$1" "${services[@]}" ;;
    panel-start|panel-stop|panel-restart) system "${1#panel-}" "$panel" ;;
    enable|disable) system "$1" "${services[@]}" "$panel" ;;
    status|diagnose)
        system show "${services[@]}" "$panel" -p Id -p ActiveState -p SubState -p UnitFileState -p MemoryCurrent -p NRestarts -p Result
        "$python" -B -m fat_fish_management.manage status --instance "$instance"
        if [[ $1 == diagnose ]]; then
            "$python" -B Linux/admin.py diagnose
            "$python" -B -m fat_fish_management.doctor --instance "$instance"
            df -h "$state" "$base"
        fi ;;
    backup|restore|upgrade|rollback|recover-upgrade)
        for service in "${services[@]}" "$panel"; do
            [[ $(system show -p ActiveState --value "$service") == inactive ]] || fail '维护前请先停止面板、QQ 通信服务和核心。'
        done
        "$python" -B Linux/admin.py "$@" ;;
    *) fail '可用命令：start stop restart panel-start panel-stop enable disable status diagnose backup restore upgrade rollback recover-upgrade llbot-bind llbot-install llbot-start llbot-stop llbot-restart llbot-check llbot-remove' ;;
esac
