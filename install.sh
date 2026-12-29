#!/usr/bin/env bash
# Installs outage-monitor on Debian or Ubuntu (a small LXC container is ideal).
# Run as root from the repository folder:  bash install.sh
# Running it again updates the program and keeps your settings.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
    echo "Please run as root." >&2
    exit 1
fi
if ! command -v apt-get >/dev/null 2>&1; then
    echo "This installer needs Debian or Ubuntu (apt-get not found)." >&2
    exit 1
fi

echo "==> Installing packages"
apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
    python3 python3-venv iputils-ping traceroute bind9-dnsutils curl iproute2 \
    ca-certificates tzdata

echo "==> Installing the program to /opt/outage-monitor"
install -d -m 755 /opt/outage-monitor
if [ ! -x /opt/outage-monitor/venv/bin/python ]; then
    python3 -m venv /opt/outage-monitor/venv
fi
/opt/outage-monitor/venv/bin/pip install -q --upgrade fritzconnection
install -m 755 "$SRC_DIR/outage_monitor.py" /opt/outage-monitor/outage_monitor.py

cat > /usr/local/bin/outage-monitor <<'EOF'
#!/bin/sh
exec /opt/outage-monitor/venv/bin/python /opt/outage-monitor/outage_monitor.py "$@"
EOF
chmod 755 /usr/local/bin/outage-monitor
# also where shells without /usr/local/bin in their PATH find it (e.g. the Proxmox console)
ln -sf /usr/local/bin/outage-monitor /usr/bin/outage-monitor

install -d -m 700 /var/lib/outage-monitor

if [ ! -f /etc/outage-monitor.env ]; then
    install -m 600 "$SRC_DIR/outage-monitor.env.example" /etc/outage-monitor.env
    echo "==> Created /etc/outage-monitor.env (fill in your values)"
else
    echo "==> Kept your existing /etc/outage-monitor.env"
fi

install -m 644 "$SRC_DIR/outage-monitor.service" /etc/systemd/system/outage-monitor.service
systemctl daemon-reload
if systemctl is-active --quiet outage-monitor; then
    systemctl restart outage-monitor
    echo "==> Restarted the running service with the new version"
fi

echo
echo "Done ($(/usr/local/bin/outage-monitor version)). Next:"
echo "  1. nano /etc/outage-monitor.env      (healthchecks URL, router login, time zone)"
echo "  2. outage-monitor check              (every line should say OK)"
echo "  3. systemctl enable --now outage-monitor"
echo "  4. journalctl -u outage-monitor -f   (watch it run; Ctrl+C to leave)"
