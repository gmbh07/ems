#!/usr/bin/env bash
# Installation auf Ubuntu 22.04/24.04 (z. B. VM unter Proxmox). Als root ausführen:
#   sudo ./deploy/install.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/ems
CONF=/etc/ems

if [[ $EUID -ne 0 ]]; then echo "Bitte als root ausführen (sudo)."; exit 1; fi

apt-get update
apt-get install -y python3 python3-venv python3-pip rsync

id ems &>/dev/null || useradd --system --home "$APP" --shell /usr/sbin/nologin ems

mkdir -p "$APP" "$CONF"
rsync -a --delete --exclude venv --exclude .git --exclude __pycache__ "$SRC/" "$APP/"
python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install --upgrade pip
"$APP/venv/bin/pip" install "$APP"

if [[ ! -f "$CONF/config.yaml" ]]; then
  cp "$APP/config/config.example.yaml" "$CONF/config.yaml"
  echo ">> Beispielkonfiguration nach $CONF/config.yaml kopiert – bitte anpassen!"
fi
chown -R ems:ems "$APP"
chown -R root:ems "$CONF"; chmod 750 "$CONF"; chmod 640 "$CONF/config.yaml"

cp "$APP/deploy/ems.service" /etc/systemd/system/ems.service
systemctl daemon-reload
systemctl enable ems
systemctl restart ems
echo ">> Fertig. Status: systemctl status ems | Log: journalctl -u ems -f | Dashboard: http://<VM-IP>:8080/"
