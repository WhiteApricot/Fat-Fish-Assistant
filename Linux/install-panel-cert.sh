#!/bin/bash
# Run from an administrator-reviewed checkout. Never execute as root from a service-writable tree.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
test "$(id -u)" = 0
getent group fatfish >/dev/null
test -x /opt/ffa-certbot/bin/certbot
test "$(stat -c %u /opt/ffa-certbot)" = 0
install -d -m 700 -o root -g root /var/lib/ffa-panel-cert
install -d -m 750 -o root -g fatfish /etc/fat-fish/tls
install -D -m 700 -o root -g root panel_cert.py /usr/local/libexec/fat-fish-panel-cert
cat >/etc/systemd/system/fat-fish-cert.socket <<'EOF'
[Unit]
Description=Fat Fish certificate request socket
[Socket]
ListenStream=/run/fat-fish-cert.sock
SocketMode=0660
SocketGroup=fatfish
Accept=yes
MaxConnections=2
[Install]
WantedBy=sockets.target
EOF
for mode in socket renew; do
  unit=/etc/systemd/system/fat-fish-cert@.service
  args=''
  if [[ "$mode" == renew ]]; then
    unit=/etc/systemd/system/fat-fish-cert-renew.service
    args=timer
  fi
  cat >"$unit" <<EOF
[Unit]
Description=Fat Fish certificate management
After=network-online.target
[Service]
ExecStart=/usr/bin/python3 -I -B /usr/local/libexec/fat-fish-panel-cert $args
User=root
Group=root
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=full
ReadWritePaths=/etc/fat-fish/tls /etc/letsencrypt
ProtectKernelTunables=yes
ProtectControlGroups=yes
ProtectKernelModules=yes
RestrictSUIDSGID=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
CapabilityBoundingSet=CAP_NET_BIND_SERVICE CAP_CHOWN CAP_DAC_OVERRIDE
UMask=0077
RuntimeMaxSec=300
EOF
  if [[ "$mode" == socket ]]; then
    printf 'StandardInput=socket\nStandardOutput=socket\n' >>"$unit"
  fi
done
cat >/etc/systemd/system/fat-fish-cert-renew.timer <<'EOF'
[Unit]
Description=Check Fat Fish certificate renewal every six hours
[Timer]
OnCalendar=*-*-* 00,06,12,18:00:00
Persistent=true
RandomizedDelaySec=900
[Install]
WantedBy=timers.target
EOF
if [[ ! -d /etc/letsencrypt ]]; then install -d -m 700 /etc/letsencrypt; fi
chmod 644 /etc/systemd/system/fat-fish-cert{.socket,@.service,-renew.service,-renew.timer}
systemctl daemon-reload
systemctl enable --now fat-fish-cert.socket fat-fish-cert-renew.timer
systemctl restart fat-fish-cert.socket fat-fish-cert-renew.timer
