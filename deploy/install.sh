#!/usr/bin/env bash
# =============================================================================
#  EMS – Installer für Ubuntu 22.04 / 24.04 (VM, LXC oder Bare Metal)
#
#  Menü:         sudo ./deploy/install.sh          (nach der Installation: sudo ems-setup)
#  Automatisch:  sudo ./deploy/install.sh --unattended [--demo] [--port 8080]
#  Von GitHub:   curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/deploy/install.sh \
#                  | sudo bash -s -- --unattended
#
#  Optionen:
#    --unattended        ohne Rückfragen installieren bzw. aktualisieren
#    --update            Quellcode aktualisieren (git pull) und neu installieren
#    --demo / --no-demo  Demo-Modus mit Anlagensimulator ein- bzw. ausschalten
#    --port N            Port für Dashboard und API (Standard 8080)
#    --status            Status anzeigen
#    --uninstall         EMS entfernen (Konfiguration bleibt erhalten)
#    --purge             zusammen mit --uninstall: auch /etc/ems löschen
#    --branch B          Git-Branch (Standard main)
#    --repo URL          Git-Repository
# =============================================================================
set -Eeuo pipefail

REPO_URL="${EMS_REPO:-https://github.com/gmbh07/ems.git}"
BRANCH="${EMS_BRANCH:-main}"
APP_DIR=/opt/ems
SRC_DIR=/opt/ems-src
CONF_DIR=/etc/ems
CONF="$CONF_DIR/config.yaml"
DEMO_MARK="# EMS-DEMO"

PORT=8080
PORT_SET=0
DEMO=""          # "" = unverändert, 1 = ein, 0 = aus
ACTION=""
UNATTENDED=0
PURGE=0

YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; BL=$'\033[36m'; CL=$'\033[m'
msg_info()  { printf ' %s…%s %s\n' "$YW" "$CL" "$1"; }
msg_ok()    { printf ' %s✓%s %s\n' "$GN" "$CL" "$1"; }
msg_warn()  { printf ' %s!%s %s\n' "$YW" "$CL" "$1"; }
msg_error() { printf ' %s✗%s %s\n' "$RD" "$CL" "$1" >&2; }
trap 'msg_error "Fehler in Zeile $LINENO: $BASH_COMMAND"' ERR

usage() { sed -n '2,24p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | sed 's/^# \{0,1\}//'; exit 0; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --unattended) UNATTENDED=1 ;;
    --install)    ACTION=install ;;
    --update)     ACTION=update ;;
    --uninstall)  ACTION=uninstall ;;
    --purge)      PURGE=1 ;;
    --status)     ACTION=status ;;
    --demo)       DEMO=1 ;;
    --no-demo)    DEMO=0 ;;
    --port)       PORT="${2:?--port braucht einen Wert}"; PORT_SET=1; shift ;;
    --branch)     BRANCH="${2:?}"; shift ;;
    --repo)       REPO_URL="${2:?}"; shift ;;
    -h|--help)    usage ;;
    *) msg_error "Unbekannte Option: $1"; exit 1 ;;
  esac
  shift
done

[[ $EUID -eq 0 ]] || { msg_error "Bitte als root ausführen (sudo)."; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] && (( PORT > 0 && PORT < 65536 )) || { msg_error "Ungültiger Port: $PORT"; exit 1; }

has_systemd() { [[ -d /run/systemd/system ]]; }
is_installed() { [[ -x "$APP_DIR/venv/bin/python" ]]; }
demo_active() { [[ -f "$CONF" && "$(head -n1 "$CONF")" == "$DEMO_MARK"* ]]; }
my_ip() { hostname -I 2>/dev/null | awk '{print $1}'; }
current_port() { [[ -f "$CONF" ]] && sed -n '/^api:/,/^[^ #]/ s/^  port: *\([0-9]*\).*/\1/p' "$CONF" | head -n1; }

# ----------------------------------------------------------------------------- Quellcode
resolve_source() {
  local script_dir=""
  if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    script_dir="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
  fi
  # Aufruf aus einem Checkout (nicht aus der installierten Kopie in /opt/ems)
  if [[ -n "$script_dir" && -f "$script_dir/../pyproject.toml" && "$script_dir" != "$APP_DIR/deploy" ]]; then
    SRC="$(cd "$script_dir/.." && pwd)"
    if [[ "$ACTION" == update && -d "$SRC/.git" ]]; then
      msg_info "Aktualisiere Quellcode in $SRC"
      git -C "$SRC" pull --ff-only
    fi
    return
  fi
  SRC="$SRC_DIR"
  if [[ -d "$SRC/.git" ]]; then
    msg_info "Aktualisiere Quellcode ($BRANCH)"
    git -C "$SRC" fetch --depth 1 origin "$BRANCH"
    git -C "$SRC" checkout -q -B "$BRANCH" FETCH_HEAD
  else
    msg_info "Lade EMS von $REPO_URL ($BRANCH)"
    rm -rf "$SRC"
    git clone -q --depth 1 --branch "$BRANCH" "$REPO_URL" "$SRC"
  fi
  msg_ok "Quellcode bereit: $(git -C "$SRC" log -1 --format='%h %s' 2>/dev/null || echo "$SRC")"
}

# ----------------------------------------------------------------------------- Installation
install_packages() {
  msg_info "Installiere Systempakete"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip git rsync curl whiptail ca-certificates >/dev/null
  msg_ok "Systempakete installiert"
}

base_config() {
  cat <<EOF
# EMS-Konfiguration – erstellt vom Installer am $(date '+%d.%m.%Y %H:%M')
# Alle Optionen und Geräte-Beispiele: $APP_DIR/config/config.example.yaml
# Nach Änderungen: sudo systemctl restart ems   (oder: sudo ems-setup)
#
# WICHTIG: Zuerst nur lesen (Betriebsarten "off"), Messwerte und Vorzeichen prüfen,
#          erst danach die Regelung aktivieren.

site:
  control_interval_s: 2
  max_export_w: null          # 0 = Nulleinspeisung, null = keine Grenze
  max_import_w: null

pv_control:
  mode: "off"                 # off | fixed | external | export_limit

battery_control:
  mode: "off"                 # off | self_consumption | fixed | external

external:
  timeout_s: 120
  fallback: fixed

api:
  host: 0.0.0.0
  port: $PORT
  api_key: null

mqtt:
  enabled: false

devices: []
#  - id: wr1
#    name: Wechselrichter 1
#    driver: sunspec           # oder: huawei_sun2000, sungrow_sh, sma, goodwe_et, ...
#    host: 192.168.1.50
#    unit_id: 1
EOF
}

demo_config() {
  echo "$DEMO_MARK – Simulator-Konfiguration, Demo-Modus über 'sudo ems-setup' ausschalten"
  sed "/^api:/,/^[^ #]/ s/^  port:.*/  port: $PORT/" "$APP_DIR/config/sim.yaml"
}

write_config() {
  mkdir -p "$CONF_DIR"
  if [[ "$DEMO" == 1 ]] && ! demo_active; then
    if [[ -f "$CONF" ]]; then
      cp "$CONF" "$CONF.vor-demo"
      msg_ok "Bisherige Konfiguration gesichert: $CONF.vor-demo"
    fi
    demo_config > "$CONF"
    msg_ok "Demo-Konfiguration aktiviert"
  elif [[ "$DEMO" == 0 ]] && demo_active; then
    if [[ -f "$CONF.vor-demo" ]]; then
      mv "$CONF.vor-demo" "$CONF"
      msg_ok "Vorherige Konfiguration wiederhergestellt"
    else
      base_config > "$CONF"
      msg_ok "Grundkonfiguration erstellt"
    fi
  elif [[ ! -f "$CONF" ]]; then
    base_config > "$CONF"
    msg_ok "Grundkonfiguration erstellt: $CONF"
  fi
  if [[ "$PORT_SET" == 1 ]]; then
    sed -i "/^api:/,/^[^ #]/ s/^  port:.*/  port: $PORT/" "$CONF"
  fi
  chown -R root:ems "$CONF_DIR"
  chmod 750 "$CONF_DIR"
  chmod 640 "$CONF_DIR"/*.yaml* 2>/dev/null || true
}

install_units() {
  if ! has_systemd; then
    msg_warn "Kein systemd gefunden – Dienste werden nicht eingerichtet"
    msg_warn "Manuell starten: $APP_DIR/venv/bin/python -m ems -c $CONF"
    return
  fi
  cp "$APP_DIR/deploy/ems.service" /etc/systemd/system/ems.service
  cat > /etc/systemd/system/ems-sim.service <<EOF
[Unit]
Description=EMS Anlagensimulator (Demo-Modus)
Before=ems.service

[Service]
Type=simple
User=ems
ExecStart=$APP_DIR/venv/bin/python -m sim.simulator --host 127.0.0.1 --port 5020
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  if demo_active; then
    systemctl enable --now ems-sim.service >/dev/null 2>&1
  else
    systemctl disable --now ems-sim.service >/dev/null 2>&1 || true
  fi
  systemctl enable ems.service >/dev/null 2>&1
  systemctl restart ems.service
  sleep 3
  if systemctl is-active --quiet ems.service; then
    msg_ok "Dienst ems läuft"
  else
    msg_error "Dienst ems ist nicht gestartet – Log: journalctl -u ems -n 50"
    return 1
  fi
}

do_install() {
  install_packages
  resolve_source
  id ems &>/dev/null || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin ems
  msg_info "Kopiere Programmdateien nach $APP_DIR"
  mkdir -p "$APP_DIR"
  rsync -a --delete --exclude venv --exclude .git --exclude __pycache__ --exclude .pytest_cache \
        --exclude '*.egg-info' --exclude build "$SRC/" "$APP_DIR/"
  msg_info "Richte Python-Umgebung ein (kann einige Minuten dauern)"
  [[ -x "$APP_DIR/venv/bin/python" ]] || python3 -m venv "$APP_DIR/venv"
  "$APP_DIR/venv/bin/pip" install -q --upgrade pip
  "$APP_DIR/venv/bin/pip" install -q "$APP_DIR"
  "$APP_DIR/venv/bin/pip" install -q --force-reinstall --no-deps "$APP_DIR"
  rm -rf "$APP_DIR/build" "$APP_DIR"/*.egg-info
  chown -R ems:ems "$APP_DIR"
  chmod +x "$APP_DIR/deploy/install.sh"
  ln -sf "$APP_DIR/deploy/install.sh" /usr/local/bin/ems-setup
  msg_ok "EMS installiert ($("$APP_DIR/venv/bin/python" -c 'import ems; print(ems.__version__)'))"
  write_config
  "$APP_DIR/venv/bin/python" -c "from ems.config import load_config; load_config('$CONF')" \
    || { msg_error "Konfiguration $CONF ist ungültig"; return 1; }
  install_units
  show_done
}

do_uninstall() {
  msg_info "Entferne EMS"
  if has_systemd; then
    systemctl disable --now ems.service ems-sim.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/ems.service /etc/systemd/system/ems-sim.service
    systemctl daemon-reload
  fi
  rm -rf "$APP_DIR" "$SRC_DIR" /usr/local/bin/ems-setup
  id ems &>/dev/null && userdel ems 2>/dev/null || true
  if [[ "$PURGE" == 1 ]]; then
    rm -rf "$CONF_DIR"
    msg_ok "EMS und Konfiguration entfernt"
  else
    msg_ok "EMS entfernt (Konfiguration in $CONF_DIR bleibt erhalten)"
  fi
}

status_text() {
  local svc="nicht installiert" sim="aus" ip port
  if is_installed; then
    svc="installiert"
    has_systemd && svc="$(systemctl is-active ems.service 2>/dev/null || true)"
  fi
  demo_active && sim="ein"
  ip="$(my_ip)"; port="$(current_port)"
  cat <<EOF
Dienst ems:     $svc
Demo-Modus:     $sim
Konfiguration:  $CONF
Dashboard:      http://${ip:-<IP>}:${port:-$PORT}/
API-Doku:       http://${ip:-<IP>}:${port:-$PORT}/docs
Log:            journalctl -u ems -f
EOF
}

show_done() {
  echo
  printf '%s EMS ist bereit.%s\n\n' "$GN" "$CL"
  status_text | sed 's/^/   /'
  echo
  printf '   Menü für Einstellungen, Updates und Demo-Modus: %ssudo ems-setup%s\n\n' "$BL" "$CL"
}

# ----------------------------------------------------------------------------- Menü
menu() {
  command -v whiptail >/dev/null || { apt-get update -qq && apt-get install -y -qq whiptail >/dev/null; }
  local choice demo_lbl
  while true; do
    if demo_active; then demo_lbl="Demo-Modus ausschalten"; else demo_lbl="Demo-Modus (Simulator) einschalten"; fi
    if is_installed; then
      choice=$(whiptail --backtitle "EMS – Energie-Management-System" --title "EMS Setup" \
        --menu "\nWas möchtest du tun?" 20 70 9 \
        "1" "EMS aktualisieren" \
        "2" "$demo_lbl" \
        "3" "Port ändern (aktuell $(current_port))" \
        "4" "Konfiguration bearbeiten" \
        "5" "Dienst neu starten" \
        "6" "Status anzeigen" \
        "7" "Log anzeigen (letzte 40 Zeilen)" \
        "8" "EMS deinstallieren" \
        "0" "Beenden" 3>&1 1>&2 2>&3) || exit 0
    else
      choice=$(whiptail --backtitle "EMS – Energie-Management-System" --title "EMS Setup" \
        --menu "\nEMS ist noch nicht installiert." 14 70 3 \
        "i" "EMS installieren" \
        "d" "EMS installieren (Demo-Modus mit Simulator)" \
        "0" "Beenden" 3>&1 1>&2 2>&3) || exit 0
    fi
    case "$choice" in
      i) ACTION=install; do_install; pause ;;
      d) ACTION=install; DEMO=1; do_install; pause ;;
      1) ACTION=update; do_install; pause ;;
      2) if demo_active; then DEMO=0; else DEMO=1; fi
         write_config; install_units; DEMO=""; pause ;;
      3) local p
         p=$(whiptail --title "Port" --inputbox "Port für Dashboard und API:" 9 50 "$(current_port)" 3>&1 1>&2 2>&3) || continue
         if [[ "$p" =~ ^[0-9]+$ ]] && (( p > 0 && p < 65536 )); then
           PORT=$p; PORT_SET=1; write_config; install_units; PORT_SET=0; pause
         else
           whiptail --msgbox "Ungültiger Port: $p" 8 40
         fi ;;
      4) "${EDITOR:-nano}" "$CONF"
         if "$APP_DIR/venv/bin/python" -c "from ems.config import load_config; load_config('$CONF')" 2>/tmp/ems-cfg-err; then
           whiptail --yesno "Konfiguration ist gültig. Dienst jetzt neu starten?" 8 60 && { install_units; pause; }
         else
           whiptail --title "Fehler in der Konfiguration" --msgbox "$(tail -n 15 /tmp/ems-cfg-err)" 20 76
         fi ;;
      5) has_systemd && systemctl restart ems.service && msg_ok "Dienst neu gestartet"; pause ;;
      6) whiptail --title "Status" --msgbox "$(status_text)" 14 76 ;;
      7) journalctl -u ems -n 40 --no-pager 2>/dev/null || echo "kein journal"; pause ;;
      8) if whiptail --yesno "EMS wirklich deinstallieren?" 8 50; then
           whiptail --yesno "Auch die Konfiguration ($CONF_DIR) löschen?" --defaultno 8 60 && PURGE=1
           do_uninstall; pause; exit 0
         fi ;;
      0) exit 0 ;;
    esac
  done
}

pause() { [[ "$UNATTENDED" == 1 ]] || read -rp $'\n Weiter mit Enter … ' _ </dev/tty || true; }

# ----------------------------------------------------------------------------- Ablauf
if [[ -z "$ACTION" && "$UNATTENDED" == 0 && -t 0 && -t 1 ]]; then
  menu
fi
[[ -z "$ACTION" ]] && ACTION=install
case "$ACTION" in
  install|update) do_install ;;
  uninstall)      do_uninstall ;;
  status)         status_text ;;
esac
