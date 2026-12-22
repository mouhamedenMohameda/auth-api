#!/usr/bin/env bash
# Active la surveillance (une seule fois, en root). Relançable sans risque.
set -euo pipefail
REPO_DIR="${AUTH_API_REPO:-/opt/auth-api}"
# Les fichiers de la base restent au même propriétaire que le service auth-api.
OWNER="$(systemctl show -p User --value auth-api)"
install -m 644 "$REPO_DIR"/deploy/bacup-surveillance.{service,timer} /etc/systemd/system/
if [ -n "$OWNER" ]; then
  mkdir -p /etc/systemd/system/bacup-surveillance.service.d
  printf '[Service]\nUser=%s\n' "$OWNER" > /etc/systemd/system/bacup-surveillance.service.d/user.conf
fi
systemctl daemon-reload
systemctl enable --now bacup-surveillance.timer
systemctl start bacup-surveillance.service
journalctl -u bacup-surveillance.service -n 3 --no-pager
echo "✅ Surveillance active. Arrêt : systemctl disable --now bacup-surveillance.timer"
