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
# Attend que journald ait la ligne « site: ok · comptes: ok … ».
sleep 1
journalctl -u bacup-surveillance.service --since "-2min" -o cat --no-pager | grep "site:" | tail -1 \
  || { echo "⚠️ Aucun résultat de contrôle : journalctl -u bacup-surveillance.service -n 30" >&2; exit 1; }
echo "✅ Surveillance active. Arrêt : systemctl disable --now bacup-surveillance.timer"
