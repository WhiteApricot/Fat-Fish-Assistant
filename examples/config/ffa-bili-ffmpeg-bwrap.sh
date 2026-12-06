#!/bin/sh
# The host pins this launcher and the managed FFmpeg executable before use.
set -eu
scratch=${FFA_BILI_MEDIA_SCRATCH:?}
ffmpeg=${FFA_BILI_MEDIA_FFMPEG:?}
case "$scratch" in /tmp/*|/var/tmp/*) exit 2 ;; /*/ffa-bili-media-*) ;; *) exit 2 ;; esac
case "$ffmpeg" in /*) ;; *) exit 2 ;; esac
test -d "$scratch" && test -x "$ffmpeg"
exec /usr/bin/bwrap --unshare-all --die-with-parent --new-session \
    --ro-bind /usr /usr --ro-bind-try /lib /lib --ro-bind-try /lib64 /lib64 \
    --proc /proc --dev /dev --tmpfs /tmp --bind "$scratch" "$scratch" \
    --ro-bind "$ffmpeg" /ffa-ffmpeg --clearenv --chdir "$scratch" \
    /ffa-ffmpeg -nostdin -protocol_whitelist file,pipe -threads 1 -filter_threads 1 "$@"
