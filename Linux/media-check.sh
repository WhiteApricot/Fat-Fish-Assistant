#!/bin/bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
launcher=$src/Linux/media-offline.py
decoder=$instance/bin/ffmpeg
[[ -x "$launcher" && -x "$decoder" ]] || fail 'Missing executable launcher or FFmpeg.'
unit="fat-fish-media-test-$$.service"
systemd-run --user --wait --pipe --collect --unit="$unit" \
    --working-directory="$state" -p NoNewPrivileges=yes -p UMask=0077 \
    -p 'Delegate=cpu memory pids' -p DelegateSubgroup=ffa-host \
    --setenv="PYTHONPATH=$src:$src/src" --setenv="LD_LIBRARY_PATH=$LD_LIBRARY_PATH" \
    --setenv="FFA_BILI_MEDIA_LAUNCHER=$launcher" \
    --setenv="FFA_BILI_MEDIA_LAUNCHER_SHA256=$(sha256sum "$launcher" | cut -d' ' -f1)" \
    --setenv="FFA_BILI_MEDIA_FFMPEG=$decoder" \
    --setenv="FFA_BILI_MEDIA_FFMPEG_SHA256=$(sha256sum "$decoder" | cut -d' ' -f1)" \
    "$python" -B "$src/Linux/media-check.py" "$unit"
