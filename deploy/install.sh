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
#    --demo / --no-demo  Demo-Modus mit eingebautem Anlagensimulator ein- bzw. ausschalten
#    --port N            Port für Dashboard und API (Standard 8080)
#    --status            Status anzeigen
#    --uninstall         EMS entfernen (Konfiguration bleibt erhalten)
#    --purge             zusammen mit --uninstall: auch /etc/ems und /var/lib/ems löschen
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
DATA_DIR=/var/lib/ems
OLD_DEMO_MARK="# EMS-DEMO"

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
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then msg_error "Ungültiger Port: $PORT"; exit 1; fi

has_systemd() { [[ -d /run/systemd/system ]]; }
is_installed() { [[ -x "$APP_DIR/venv/bin/python" ]]; }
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
  apt-get install -y -qq python3 python3-venv python3-pip git rsync curl whiptail ca-certificates openssl >/dev/null
  # Texterkennung für eingescannte Unterlagen (NAK) – ohne sie läuft das EMS trotzdem
  apt-get install -y -qq --no-install-recommends tesseract-ocr tesseract-ocr-deu poppler-utils >/dev/null 2>&1 \
    || echo "Hinweis: Texterkennung (tesseract-ocr, poppler-utils) konnte nicht installiert werden"
  msg_ok "Systempakete installiert"
}

base_config() {
  cat <<EOF
# EMS-Startkonfiguration – erstellt vom Installer am $(date '+%d.%m.%Y %H:%M')
#
# Geräte, Regelung, Benutzer und alle weiteren Einstellungen werden in der
# Weboberfläche gepflegt (gespeichert in der Datenbank).
# Nach Änderungen an dieser Datei: sudo systemctl restart ems

api:
  host: 0.0.0.0
  port: $PORT

database: $DATA_DIR/ems.db
EOF
}

ems_cli() {
  install -d -o ems -g ems -m 750 "$DATA_DIR"
  runuser -u ems -- "$APP_DIR/venv/bin/python" -m ems -c "$CONF" "$@"
}

demo_active() { is_installed && [[ -f "$CONF" ]] && [[ "$(ems_cli demo status 2>/dev/null)" == "ein" ]]; }

write_config() {
  mkdir -p "$CONF_DIR"
  if [[ -f "$CONF" && "$(head -n1 "$CONF")" == "$OLD_DEMO_MARK"* ]]; then
    # Umstellung von Version 0.1: der Simulator läuft jetzt im EMS selbst
    base_config > "$CONF"
    [[ -z "$DEMO" ]] && DEMO=1
    msg_ok "Demo-Konfiguration auf die neue Version umgestellt"
  elif [[ ! -f "$CONF" ]]; then
    base_config > "$CONF"
    msg_ok "Startkonfiguration erstellt: $CONF"
  fi
  if [[ "$PORT_SET" == 1 ]]; then
    sed -i "/^api:/,/^[^ #]/ s/^  port:.*/  port: $PORT/" "$CONF"
  fi
  chown -R root:ems "$CONF_DIR"
  chmod 750 "$CONF_DIR"
  chmod 640 "$CONF_DIR"/*.yaml* 2>/dev/null || true
  if [[ "$DEMO" == 1 ]]; then
    ems_cli demo on >/dev/null && msg_ok "Demo-Modus eingeschaltet"
  elif [[ "$DEMO" == 0 ]]; then
    ems_cli demo off >/dev/null && msg_ok "Demo-Modus ausgeschaltet (Demo-Geräte werden entfernt)"
  fi
  return 0
}

install_units() {
  if ! has_systemd; then
    msg_warn "Kein systemd gefunden – Dienste werden nicht eingerichtet"
    msg_warn "Manuell starten: $APP_DIR/venv/bin/python -m ems -c $CONF"
    return
  fi
  cp "$APP_DIR/deploy/ems.service" /etc/systemd/system/ems.service
  # Update aus der Weboberfläche: das EMS legt /var/lib/ems/update-request an, systemd startet das Update als root
  cp "$APP_DIR/deploy/ems-update.service" "$APP_DIR/deploy/ems-update.path" /etc/systemd/system/
  # Simulator-Dienst aus Version 0.1 entfernen (der Simulator läuft jetzt im EMS)
  if [[ -f /etc/systemd/system/ems-sim.service ]]; then
    systemctl disable --now ems-sim.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/ems-sim.service
  fi
  systemctl daemon-reload
  systemctl enable ems.service >/dev/null 2>&1
  systemctl enable --now ems-update.path >/dev/null 2>&1 || msg_warn "Update-Überwachung konnte nicht gestartet werden"
  systemctl restart ems.service
  sleep 3
  if systemctl is-active --quiet ems.service; then
    msg_ok "Dienst ems läuft"
  else
    msg_error "Dienst ems ist nicht gestartet – Log: journalctl -u ems -n 50"
    return 1
  fi
}

write_install_info() {
  # Für die Update-Funktion in der Weboberfläche: woher stammt diese Installation?
  local repo="$REPO_URL" commit="" subject="" date=""
  if [[ -d "$SRC/.git" ]]; then
    repo="$(git -C "$SRC" remote get-url origin 2>/dev/null || echo "$REPO_URL")"
    commit="$(git -C "$SRC" rev-parse HEAD 2>/dev/null || true)"
    subject="$(git -C "$SRC" log -1 --format=%s 2>/dev/null || true)"
    date="$(git -C "$SRC" log -1 --format=%cI 2>/dev/null || true)"
  fi
  I_REPO="$repo" I_BRANCH="$BRANCH" I_COMMIT="$commit" I_SUBJECT="$subject" I_DATE="$date" \
    "$APP_DIR/venv/bin/python" -I -c 'import json, os, time
keys = ("repo", "branch", "commit", "subject", "date")
info = {k: os.environ.get("I_" + k.upper(), "") for k in keys}
info["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
print(json.dumps(info, ensure_ascii=False))' > "$APP_DIR/install-info.json"
}

# Proxmox-Konsole (xterm.js) braucht eine serielle Konsole: Kernel-Ausgabe und Anmeldung auf ttyS0.
# Nur in VMs; ohne serielle Schnittstelle oder in Containern passiert nichts.
setup_serial_console() {
  has_systemd || return 0
  systemd-detect-virt --vm -q 2>/dev/null || return 0
  [[ -e /dev/ttyS0 ]] || return 0
  local reboot_needed=0
  if ! grep -qs 'console=ttyS0' /proc/cmdline && [[ -d /etc/default/grub.d ]] && command -v update-grub >/dev/null; then
    cat > /etc/default/grub.d/90-ems-serial-console.cfg <<'GRUB'
# EMS: Konsole auch auf der seriellen Schnittstelle (Proxmox xterm.js). ttyS0 zuletzt = Hauptkonsole.
GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT console=tty1 console=ttyS0,115200n8"
GRUB_TERMINAL="console serial"
GRUB_SERIAL_COMMAND="serial --speed=115200 --unit=0 --word=8 --parity=no --stop=1"
GRUB
    update-grub >/dev/null 2>&1 && reboot_needed=1
  fi
  systemctl enable serial-getty@ttyS0.service >/dev/null 2>&1 || true
  systemctl start serial-getty@ttyS0.service >/dev/null 2>&1 || true
  # Anmeldehinweis mit Adresse der Oberfläche (agetty ersetzt \4 durch die IPv4-Adresse)
  mkdir -p /etc/issue.d
  local port; port="$(current_port)"
  printf 'EMS – Energie-Management-System: http://\\4:%s/   (Wartung: sudo ems-setup)\n\n' "${port:-8080}" \
    > /etc/issue.d/ems.issue 2>/dev/null || true
  if [[ "$reboot_needed" == 1 ]]; then
    msg_ok "Serielle Konsole eingerichtet (Proxmox xterm.js) – vollständig wirksam nach dem nächsten Neustart"
  else
    msg_ok "Serielle Konsole aktiv (Proxmox xterm.js)"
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
  write_install_info
  # Das Programm gehört root: Installer und Update laufen als root daraus. Könnte der Dienst (Benutzer ems) diese Dateien
  # ändern, wäre ein Fehler in der Weboberfläche gleich ein Zugang zum ganzen Rechner.
  chown -R root:root "$APP_DIR"
  chmod -R u+rwX,go+rX,go-w "$APP_DIR"
  chmod +x "$APP_DIR/deploy/install.sh"
  ln -sf "$APP_DIR/deploy/install.sh" /usr/local/bin/ems-setup
  msg_ok "EMS installiert ($("$APP_DIR/venv/bin/python" -c 'import ems; print(ems.__version__)'))"
  write_config
  "$APP_DIR/venv/bin/python" -c "from ems.config import load_config; load_config('$CONF')" \
    || { msg_error "Konfiguration $CONF ist ungültig"; return 1; }
  install_units
  setup_serial_console || true
  show_done
}

do_uninstall() {
  msg_info "Entferne EMS"
  if has_systemd; then
    systemctl disable --now ems.service ems-sim.service ems-update.path >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/ems.service /etc/systemd/system/ems-sim.service \
          /etc/systemd/system/ems-update.service /etc/systemd/system/ems-update.path
    systemctl daemon-reload
  fi
  rm -rf "$APP_DIR" "$SRC_DIR" /usr/local/bin/ems-setup
  if id ems &>/dev/null; then userdel ems 2>/dev/null || true; fi
  if [[ "$PURGE" == 1 ]]; then
    rm -rf "$CONF_DIR" "$DATA_DIR"
    msg_ok "EMS, Konfiguration und Datenbank entfernt"
  else
    msg_ok "EMS entfernt (Konfiguration in $CONF_DIR und Datenbank in $DATA_DIR bleiben erhalten)"
  fi
}

status_text() {
  local svc="nicht installiert" sim="aus" tls="aus" ip port
  if is_installed; then
    svc="installiert"
    has_systemd && svc="$(systemctl is-active ems.service 2>/dev/null || true)"
  fi
  demo_active && sim="ein"
  is_installed && [[ -f "$CONF" ]] && tls="$(ems_cli https status 2>/dev/null || true)"
  ip="$(my_ip)"; port="$(current_port)"
  cat <<EOF
Dienst ems:     $svc
Demo-Modus:     $sim
Konfiguration:  $CONF
Datenbank:      $DATA_DIR/ems.db
Oberfläche:     http://${ip:-<IP>}:${port:-$PORT}/
HTTPS:          ${tls:-aus}
API-Doku:       http://${ip:-<IP>}:${port:-$PORT}/api/docs
Log:            journalctl -u ems -f
EOF
}

show_done() {
  echo
  printf '%s EMS ist bereit.%s\n\n' "$GN" "$CL"
  status_text | sed 's/^/   /'
  echo
  printf '   Beim ersten Aufruf der Oberfläche wird das Administrator-Konto angelegt.\n'
  printf '   Alle Einstellungen erfolgen danach in der Weboberfläche.\n'
  printf '   Updates, Port, Passwort zurücksetzen: %ssudo ems-setup%s\n\n' "$BL" "$CL"
}

# ----------------------------------------------------------------------------- Menü
menu() {
  command -v whiptail >/dev/null || { apt-get update -qq && apt-get install -y -qq whiptail >/dev/null; }
  local choice demo_lbl
  while true; do
    if demo_active; then demo_lbl="Demo-Modus ausschalten"; else demo_lbl="Demo-Modus (Simulator) einschalten"; fi
    if is_installed; then
      choice=$(whiptail --backtitle "EMS – Energie-Management-System" --title "EMS Setup" \
        --menu "\nWas möchtest du tun?" 22 70 11 \
        "1" "EMS aktualisieren" \
        "2" "$demo_lbl" \
        "3" "Port ändern (aktuell $(current_port))" \
        "4" "Administrator-Passwort zurücksetzen" \
        "5" "Dienst neu starten" \
        "6" "Status anzeigen" \
        "7" "Log anzeigen (letzte 40 Zeilen)" \
        "8" "Proxmox-Konsole (xterm.js) einrichten" \
        "h" "HTTPS ein-/ausschalten" \
        "9" "EMS deinstallieren" \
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
         write_config; has_systemd && systemctl restart ems.service && msg_ok "Dienst neu gestartet"; DEMO=""; pause ;;
      3) local p
         p=$(whiptail --title "Port" --inputbox "Port für Dashboard und API:" 9 50 "$(current_port)" 3>&1 1>&2 2>&3) || continue
         if [[ "$p" =~ ^[0-9]+$ ]] && (( p > 0 && p < 65536 )); then
           PORT=$p; PORT_SET=1; write_config; install_units; PORT_SET=0; pause
         else
           whiptail --msgbox "Ungültiger Port: $p" 8 40
         fi ;;
      4) local u pw
         u=$(whiptail --title "Administrator" --inputbox "Benutzername (wird angelegt, falls nicht vorhanden):" 9 60 "admin" 3>&1 1>&2 2>&3) || continue
         pw=$(whiptail --title "Administrator" --passwordbox "Neues Passwort (mind. 8 Zeichen):" 9 60 3>&1 1>&2 2>&3) || continue
         if ems_cli create-admin "$u" --password "$pw"; then pause; else whiptail --msgbox "Passwort konnte nicht gesetzt werden (mind. 8 Zeichen?)" 8 60; fi ;;
      5) has_systemd && systemctl restart ems.service && msg_ok "Dienst neu gestartet"; pause ;;
      6) whiptail --title "Status" --msgbox "$(status_text)" 15 76 ;;
      7) journalctl -u ems -n 40 --no-pager 2>/dev/null || echo "kein journal"; pause ;;
      8) setup_serial_console; pause ;;
      h) if [[ "$(ems_cli https status 2>/dev/null)" == aus ]]; then ems_cli https on; else ems_cli https off; fi
         has_systemd && systemctl restart ems.service && msg_ok "Dienst neu gestartet"; pause ;;
      9) if whiptail --yesno "EMS wirklich deinstallieren?" 8 50; then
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
