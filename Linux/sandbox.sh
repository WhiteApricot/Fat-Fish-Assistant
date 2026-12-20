#!/bin/bash
# Run from the repository root after installing the pinned SDK into /opt/deepseek-harness.
set -euo pipefail
[[ $EUID = 0 ]] && test -x /opt/deepseek-harness/bin/dsh || exit 1
dir=/usr/local/libexec/fatfish-dsh
install -d -m 755 "$dir"
install -m 755 Linux/isolated-dsh.py "$dir/"
install -m 644 examples/config/dsh-deepseek-bwrap.py "$dir/model.py"
install -m 644 src/fat_fish/external_platform/dsh_readonly.patch.yml "$dir/readonly.yml"
install -m 644 Linux/fatfish-dsh{.socket,@.service} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now fatfish-dsh.socket
