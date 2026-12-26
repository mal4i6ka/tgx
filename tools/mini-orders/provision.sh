#!/bin/bash
set -euo pipefail
umask 077
root=/var/lib/mini-orders
app=/usr/local/lib/mini-orders
conf=/etc/mini-orders
unit=/etc/systemd/system
sealed=/var/lib/mini-sealed/mini-orders
case "$1" in
  init)
    test ! -e "$conf" && test ! -e "$root" && test ! -e "$sealed" || exit 1
    install -d -m 0755 "$app" "$conf"
    install -d -m 0700 "$sealed"
    install -d -m 000 "$root"
    openssl rand -hex 32 | systemd-creds encrypt -H --name=mini-orders - "$conf/storage.cred"
    systemd-creds decrypt --name=mini-orders "$conf/storage.cred" - | gocryptfs -q -nosyslog -passfile /dev/stdin -init "$sealed" >/dev/null
    chown miniwatch:miniwatch "$sealed"
    install -m755 "$0" "$app/provision"
    cat > "$unit/mini-orders-volume.service" <<'UNIT'
[Unit]
Description=Sealed TGX order ledger
After=local-fs.target
Before=mini-watch.service mini-orders-stars.service
[Service]
Type=forking
LimitCORE=0
UMask=0077
ExecStart=/usr/local/lib/mini-orders/provision mount
ExecStop=/usr/bin/umount /var/lib/mini-orders
StandardOutput=null
[Install]
WantedBy=multi-user.target
UNIT
    cat > "$unit/mini-orders-stars.service" <<'UNIT'
[Unit]
Description=TGX Stars single merchant queue
Requires=mini-orders-volume.service
After=network-online.target mini-orders-volume.service
Wants=network-online.target
ConditionPathExists=/etc/mini-orders/enabled
StartLimitIntervalSec=300
StartLimitBurst=10
[Service]
User=miniwatch
Group=miniwatch
UMask=0077
LoadCredentialEncrypted=merchant:/etc/mini-orders/merchant.cred
ExecStart=/usr/bin/python3 -IB /usr/local/lib/mini-orders/orders.pyz stars
Restart=on-failure
RestartSec=40
LimitCORE=0
NoNewPrivileges=yes
PrivateDevices=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
ReadWritePaths=/var/lib/mini-orders
InaccessiblePaths=/var/lib/mini-watch
RestrictNamespaces=yes
RestrictSUIDSGID=yes
MemoryMax=200M
StandardOutput=null
StandardError=journal
[Install]
WantedBy=multi-user.target
UNIT
    chmod 644 "$unit"/mini-orders-{volume,stars}.service
    systemctl daemon-reload
    systemctl enable --now mini-orders-volume.service
    ;;
  mount)
    ! mountpoint -q "$root" || exit 1
    systemd-creds decrypt --name=mini-orders "$conf/storage.cred" - | gocryptfs -q -nosyslog -passfile /dev/stdin -allow_other -nodev -nosuid -force_owner "$(id -u miniwatch):$(id -g miniwatch)" "$sealed" "$root"
    mountpoint -q "$root"
    test "$(stat -c '%U %a' "$root")" = 'miniwatch 700'
    ;;
  probe)
    mountpoint -q "$root"
    systemd-run --quiet --pipe --wait --collect --uid=miniwatch -p LimitCORE=0 -p LoadCredentialEncrypted=merchant:"$conf/merchant.cred" /usr/bin/python3 -IB "$app/orders.pyz" probe
    ;;
  activate)
    mountpoint -q "$root"
    test ! -e "$conf/enabled"
    python3 -IB -c 'import zipfile; assert b"orders.Manager" in zipfile.ZipFile("/usr/local/lib/mini-watch/monitor.pyz").read("__main__.py")'
    install -d -m 0755 "$unit/mini-watch.service.d"
    cat > "$unit/mini-watch.service.d/orders.conf" <<'UNIT'
[Unit]
Wants=mini-orders-volume.service
After=mini-orders-volume.service
[Service]
RuntimeDirectory=mini-orders-status
RuntimeDirectoryMode=0755
ReadWritePaths=/var/lib/mini-orders
TimeoutStopSec=195
UNIT
    chmod 644 "$unit/mini-watch.service.d/orders.conf"
    systemctl daemon-reload
    systemctl enable mini-orders-stars
    touch "$conf/enabled"
    systemctl start mini-orders-stars
    systemctl restart mini-watch
    ;;
  *) exit 64 ;;
esac
