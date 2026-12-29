#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "==> Instalace netmon-sonda do: $APP_DIR"

# 1. Systémové balíčky (ping, traceroute, české fonty pro PDF)
if command -v apt-get >/dev/null 2>&1; then
  echo "==> Kontroluji systémové nástroje (iputils-ping, traceroute, fonts-dejavu-core, python3-venv)..."
  MISSING=()
  command -v ping >/dev/null 2>&1 || MISSING+=(iputils-ping)
  command -v traceroute >/dev/null 2>&1 || MISSING+=(traceroute)
  command -v ip >/dev/null 2>&1 || MISSING+=(iproute2)
  dpkg -s fonts-dejavu-core >/dev/null 2>&1 || MISSING+=(fonts-dejavu-core)
  dpkg -s python3-venv >/dev/null 2>&1 || MISSING+=(python3-venv)
  if [ "${#MISSING[@]}" -gt 0 ]; then
    sudo apt-get update
    sudo apt-get install -y "${MISSING[@]}"
  fi
fi

# 2. Python virtuální prostředí
if [ ! -d "$APP_DIR/.venv" ]; then
  echo "==> Vytvářím virtuální prostředí .venv..."
  python3 -m venv "$APP_DIR/.venv"
fi

echo "==> Instaluji Python knihovny..."
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

# 3. Výchozí konfigurace
if [ ! -f "$APP_DIR/config.json" ]; then
  cp "$APP_DIR/config.example.json" "$APP_DIR/config.json"
  echo "==> Vytvořen konfigurační soubor config.json"
fi

mkdir -p "$APP_DIR/data" "$APP_DIR/reports"

# 4. Rychlý test jednoho měření
echo "==> Spouštím testovací měření..."
"$APP_DIR/.venv/bin/python" "$APP_DIR/netmon.py" --config "$APP_DIR/config.json" --once

# 5. Volitelná instalace systemd služeb (běh 24/7 po startu Raspberry Pi + live dashboard)
if [ "${1:-}" = "--service" ]; then
  for UNIT in netmon.service netmon-web.service; do
    SERVICE_FILE="/etc/systemd/system/$UNIT"
    echo "==> Instaluji systemd službu do $SERVICE_FILE..."
    sed \
      -e "s|__APP_DIR__|$APP_DIR|g" \
      -e "s|__USER__|$(id -un)|g" \
      "$APP_DIR/systemd/$UNIT" | sudo tee "$SERVICE_FILE" >/dev/null
  done
  sudo systemctl daemon-reload
  sudo systemctl enable --now netmon.service netmon-web.service
  IP_ADDR="$(hostname -I 2>/dev/null | awk '{print $1}' || echo '<IP-raspberry>')"
  echo "==> Služby netmon a netmon-web běží!"
  echo "==> Live dashboard: http://${IP_ADDR}:8080"
  echo "==> Logy zobrazíš pomocí: sudo journalctl -u netmon -f"
else
  echo ""
  echo "Hotovo! Pro nepřetržitý běh po startu Raspberry Pi (včetně live dashboardu) spusť:"
  echo "  bash install.sh --service"
  echo "Pro ruční spuštění live webového dashboardu:"
  echo "  .venv/bin/python web.py --config config.json --port 8080"
  echo "Pro vygenerování PDF reportu po několika dnech měření:"
  echo "  .venv/bin/python report.py --db data/netmon.db --out reports/reklamace.pdf"
fi
