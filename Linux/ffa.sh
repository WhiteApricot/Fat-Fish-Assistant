#!/bin/bash
set -eu
source "$(dirname "$0")/common.sh"
case ${1:-} in
    start|stop|restart) system "$1" "$core" ;;
    panel-start|panel-stop|panel-restart) system "${1#panel-}" "$panel" ;;
    enable|disable) system "$1" "$core" "$panel" ;;
    status|diagnose)
        system show "$core" "$panel" -p Id -p ActiveState -p SubState -p UnitFileState -p MemoryCurrent -p NRestarts -p Result
        "$python" -B -m fat_fish_management.manage status --instance "$instance"
        if [[ $1 == diagnose ]]; then
            "$python" -B Linux/admin.py diagnose
            "$python" -B -m fat_fish_management.doctor --instance "$instance"
            df -h "$state" "$base"
        fi ;;
    backup|restore|upgrade|rollback|recover-upgrade)
        for unit in "$core" "$panel"; do
            [[ $(system show -p ActiveState --value "$unit") == inactive ]] || fail '维护前请先停止面板和核心。'
        done
        "$python" -B Linux/admin.py "$@" ;;
    *) fail '可用命令：start stop restart panel-start panel-stop panel-restart enable disable status diagnose backup restore upgrade rollback recover-upgrade' ;;
esac
