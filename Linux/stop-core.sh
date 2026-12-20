#!/bin/bash
# ExecStop may race with startup, before run_chat has created its marker.
set -eu
cd /var/lib/fat-fish-assistant/instance/private
[[ ${MAINPID:-} =~ ^[1-9][0-9]*$ ]] || exit 0
for ((n=0; n<80; n++)); do
    if ! kill -0 "$MAINPID" 2>/dev/null; then
        [[ ! -e DIRTY && ! -e RUNNING ]]
        exit
    fi
    if [[ -f RUNNING && $(<RUNNING) == "$MAINPID" && ! -e STOP ]]; then
        touch STOP
    fi
    sleep 1
done
echo '核心未在限时内完成清洁停机，请检查日志。' >&2
exit 1
