#!/bin/sh
# Offline isolation probe for the pin. A production launcher must add audited model-only egress.
set -eu
scratch=$1
patch=$2
# bwrap replaces /tmp. The bind source must live in the instance private directory.
case "$scratch" in /tmp/*|/var/tmp/*) exit 2 ;; /*/ffa-dsh-*) ;; *) exit 2 ;; esac
test -d "$scratch/work" && test -d "$scratch/home" && test -f "$patch"
test -x /usr/bin/bwrap && test -x /opt/deepseek-harness/bin/dsh
# Only the scratch volume is writable. The model key is deliberately absent in this offline profile.
exec /usr/bin/bwrap --unshare-all --die-with-parent --new-session \
    --ro-bind /usr /usr --ro-bind-try /bin /bin --ro-bind-try /lib /lib --ro-bind-try /lib64 /lib64 \
    --ro-bind /opt/deepseek-harness /opt/deepseek-harness --proc /proc --dev /dev --tmpfs /tmp \
    --bind "$scratch" "$scratch" --ro-bind "$patch" /ffa-dsh-readonly.yml \
    --unsetenv DEEPSEEK_API_KEY --chdir "$scratch/work" \
    /opt/deepseek-harness/bin/dsh --profile sdk-minimal --patch /ffa-dsh-readonly.yml
