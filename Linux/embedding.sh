#!/bin/bash
# Optional offline provision. Use only with stopped core and local model.
set -euo pipefail
source "$(dirname "$0")/common.sh"
[[ $# = 2 ]] || fail 'Supply the b11946 Ubuntu x64 archive and BGE GGUF as absolute paths.'
for u in "$core" fat-fish-embedding.service; do
    if system is-active --quiet "$u"; then fail 'Stop core and embedding before configuration.'; fi
done
[[ $1 == /* && $2 == /* ]] || fail 'Expected absolute paths.'
dest=$base/runtime/embedding
install -d -m 700 "$dest"
echo "9e44e1a59e971f0de3fbf74fa46355ab48fed7bb51c1c16b56a96c355947f8dd  $1" | sha256sum -c -
echo "ab9b81d9cd329c712eee379cf0068eabe6a5e2a01d0def61535eba9384085e2c  $2" | sha256sum -c -
tar xzf "$1" -C "$dest" --strip-components=1
test -x "$dest/llama-server"
install -m 600 "$2" "$dest/bge-small-zh-v1.5-f16.gguf"
"$python" -B -m fat_fish_management.configure_local_models --instance "$instance" --embedding-port 6203
install -m 600 Linux/fat-fish-embedding.service "$HOME/.config/systemd/user/"
system daemon-reload
system start fat-fish-embedding.service
