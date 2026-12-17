#!/usr/bin/env bash
# =============================================================================
#  EMS – Ubuntu-VM mit Energie-Management-System auf Proxmox VE erstellen
#
#  Auf dem Proxmox-Host (Shell als root) ausführen:
#    bash -c "$(curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/proxmox/ems-vm.sh)"
#
#  Ablauf: Menü (Standard/Erweitert) -> Ubuntu-Cloud-Image laden und prüfen ->
#  VM anlegen -> Cloud-Init installiert beim ersten Start automatisch das EMS ->
#  Installer wartet, bis das Dashboard erreichbar ist.
#
#  Optionen / Umgebungsvariablen:
#    --defaults           ohne Menü mit Standardwerten erstellen
#    EMS_DRY_RUN=1        nichts verändern, nur anzeigen, was ausgeführt würde
#    EMS_REPO, EMS_BRANCH Quelle des EMS (Standard: github.com/gmbh07/ems, main)
# =============================================================================
set -Eeuo pipefail
shopt -s inherit_errexit   # Fehler/Abbruch in $(...) beenden auch die aufrufende Funktion

APP="EMS"
REPO_URL="${EMS_REPO:-https://github.com/gmbh07/ems.git}"
BRANCH="${EMS_BRANCH:-main}"
DRY="${EMS_DRY_RUN:-0}"
NONINTERACTIVE=0
[[ "${1:-}" == "--defaults" ]] && NONINTERACTIVE=1

YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; BL=$'\033[36m'; BGN=$'\033[4;92m'; DGN=$'\033[32m'; CL=$'\033[m'
BT="EMS – Proxmox VE Installer"
TEMP_DIR="$(mktemp -d)"
VM_CREATED=0
SNIPPET_FILE=""

header_info() {
  clear 2>/dev/null || true
  cat <<'EOF'
    ______  __  ___ _____
   / ____/ /  |/  // ___/
  / __/   / /|_/ / \__ \     Energie-Management-System
 / /___  / /  / / ___/ /     Ubuntu-VM für Proxmox VE
/_____/ /_/  /_/ /____/

EOF
}
msg_info()  { printf ' %s…%s %s\n' "$YW" "$CL" "$1"; }
msg_ok()    { printf ' %s✓%s %s\n' "$GN" "$CL" "$1"; }
msg_warn()  { printf ' %s!%s %s\n' "$YW" "$CL" "$1"; }
msg_error() { printf ' %s✗%s %s\n' "$RD" "$CL" "$1" >&2; }
setting()   { printf ' %s%-22s%s %s%s%s\n' "$DGN" "$1" "$CL" "$BGN" "$2" "$CL"; }

run() {
  if [[ "$DRY" == 1 ]]; then printf ' %s[dry-run]%s %s\n' "$BL" "$CL" "$*" >&2; return 0; fi
  local rc=0
  "$@" || rc=$?
  if (( rc != 0 )); then msg_error "Befehl fehlgeschlagen: $*"; return "$rc"; fi
}

cleanup() { rm -rf "$TEMP_DIR"; }
trap cleanup EXIT

error_handler() {
  local code=$? line=$1 cmd=$2
  trap - ERR
  if [[ -f "$CANCEL_MARK" ]]; then   # Abbruch durch den Benutzer, kein Fehler
    [[ "$BASHPID" == "$$" ]] || exit 1
    printf '\n %sAbgebrochen – es wurde nichts verändert.%s\n\n' "$YW" "$CL" >&2
    exit 0
  fi
  [[ "$BASHPID" == "$$" ]] || exit "$code"   # Fehler nur einmal (im Hauptprozess) melden
  msg_error "Fehler (Code $code) in Zeile $line: $cmd"
  if [[ "$VM_CREATED" == 1 && "$DRY" != 1 ]]; then
    msg_info "Entferne die unvollständige VM $VMID"
    qm stop "$VMID" &>/dev/null || true
    qm destroy "$VMID" --purge &>/dev/null || true
    [[ -n "$SNIPPET_FILE" ]] && rm -f "$SNIPPET_FILE"
    msg_ok "VM $VMID entfernt"
  fi
  exit "$code"
}
trap 'error_handler $LINENO "$BASH_COMMAND"' ERR

# Abbruch: Markierung setzen und mit Fehler beenden. Das läuft durch alle Subshells ($(...))
# nach oben; error_handler erkennt die Markierung und beendet sauber ohne Fehlermeldung.
CANCEL_MARK="$TEMP_DIR/abgebrochen"
exit_script() {
  touch "$CANCEL_MARK"
  if [[ "$BASHPID" == "$$" ]]; then
    printf '\n %sAbgebrochen – es wurde nichts verändert.%s\n\n' "$YW" "$CL" >&2
    exit 0
  fi
  exit 1
}

# ----------------------------------------------------------------------------- Dialog-Helfer
# Liefern im Modus --defaults den Standardwert, sonst die Eingabe; Abbruch beendet das Skript.
ask_yesno() {  # $1 Titel, $2 Text, $3 Standard (yes|no)
  [[ "$NONINTERACTIVE" == 1 ]] && { [[ "$3" == yes ]]; return; }
  local def=(); [[ "$3" == no ]] && def=(--defaultno)
  whiptail --backtitle "$BT" --title "$1" "${def[@]}" --yesno "$2" 12 72
}
ask_input() {  # $1 Titel, $2 Text, $3 Standard
  [[ "$NONINTERACTIVE" == 1 ]] && { echo "$3"; return; }
  whiptail --backtitle "$BT" --title "$1" --inputbox "$2" 10 72 "$3" 3>&1 1>&2 2>&3 || exit_script
}
ask_password() {
  [[ "$NONINTERACTIVE" == 1 ]] && { echo ""; return; }
  whiptail --backtitle "$BT" --title "$1" --passwordbox "$2" 10 72 3>&1 1>&2 2>&3 || exit_script
}
ask_choice() {  # $1 Titel, $2 Text, $3 Standard-Tag, dann Paare: Tag Beschreibung
  local title=$1 text=$2 dflt=$3; shift 3
  [[ "$NONINTERACTIVE" == 1 ]] && { echo "$dflt"; return; }
  local items=()
  while [[ $# -gt 0 ]]; do
    items+=("$1" "$2" "$([[ "$1" == "$dflt" ]] && echo ON || echo OFF)"); shift 2
  done
  whiptail --backtitle "$BT" --title "$title" --radiolist "$text\n(Leertaste wählt, Enter bestätigt)" \
    18 76 8 "${items[@]}" 3>&1 1>&2 2>&3 || exit_script
}
ask_number() {  # $1 Titel, $2 Text, $3 Standard, $4 min, $5 max
  local v
  while true; do
    v=$(ask_input "$1" "$2" "$3")
    if [[ "$v" =~ ^[0-9]+$ ]] && (( v >= $4 && v <= $5 )); then echo "$v"; return; fi
    [[ "$NONINTERACTIVE" == 1 ]] && { msg_error "$1: ungültiger Wert $v"; exit 1; }
    whiptail --backtitle "$BT" --msgbox "Bitte eine Zahl zwischen $4 und $5 eingeben." 8 60
  done
}

# ----------------------------------------------------------------------------- Prüfungen
check_root() { [[ $EUID -eq 0 ]] || { msg_error "Bitte als root auf dem Proxmox-Host ausführen."; exit 1; }; }
pve_check() {
  command -v pveversion >/dev/null || { msg_error "Kein Proxmox VE gefunden – das Skript läuft auf dem Proxmox-Host."; exit 1; }
  local ver major minor
  ver=$(pveversion | grep -oP 'pve-manager/\K[0-9]+\.[0-9]+' || echo 0.0)
  major=${ver%%.*}; minor=${ver#*.}
  if (( major < 8 )) && ! (( major == 7 && minor >= 2 )); then
    msg_error "Proxmox VE $ver wird nicht unterstützt (mindestens 7.2, empfohlen 8.x oder 9.x)."; exit 1
  fi
}
arch_check() {
  [[ "$(dpkg --print-architecture)" == amd64 ]] || { msg_error "Nur amd64 wird unterstützt."; exit 1; }
}
id_in_use() { qm status "$1" &>/dev/null || pct status "$1" &>/dev/null; }

random_mac() { printf '02:%02X:%02X:%02X:%02X:%02X' $((RANDOM%256)) $((RANDOM%256)) $((RANDOM%256)) $((RANDOM%256)) $((RANDOM%256)); }
random_password() { tr -dc 'A-HJ-NP-Za-km-z2-9' </dev/urandom | head -c 14 || true; }

# ----------------------------------------------------------------------------- Einstellungen
default_settings() {
  VMID="${EMS_VMID:-$(pvesh get /cluster/nextid)}"
  HN="ems"
  UBUNTU="24.04"
  MACHINE="q35"
  CPU_TYPE="host"
  CORES=2
  RAM=2048
  DISK=16
  CACHE="none"
  BRG="vmbr0"
  MAC="$(random_mac)"
  VLAN=""
  MTU=""
  NET_MODE="dhcp"; IP_CIDR=""; GW=""; DNS=""
  CIUSER="ems"
  CIPASS=""; PASS_GENERATED=1
  SSH_KEY=""
  EMS_PORT=8080
  DEMO="no"
  START="yes"
}

advanced_settings() {
  local v
  while true; do
    VMID=$(ask_number "VM-ID" "VM-ID der neuen VM:" "$VMID" 100 999999999)
    if id_in_use "$VMID"; then
      whiptail --backtitle "$BT" --msgbox "Die ID $VMID ist bereits vergeben." 8 50
    else break; fi
  done
  UBUNTU=$(ask_choice "Ubuntu" "Ubuntu-Version" "$UBUNTU" "24.04" "Ubuntu 24.04 LTS (Noble, empfohlen)" "22.04" "Ubuntu 22.04 LTS (Jammy)")
  MACHINE=$(ask_choice "Maschinentyp" "Maschinentyp" "$MACHINE" "q35" "Q35 (modern, empfohlen)" "i440fx" "i440fx (älter)")
  DISK=$(ask_number "Festplatte" "Festplattengröße in GiB:" "$DISK" 8 4096)
  CACHE=$(ask_choice "Disk-Cache" "Festplatten-Cache" "$CACHE" "none" "Kein Cache (Standard)" "writethrough" "Write through")
  while true; do
    HN=$(ask_input "Hostname" "Hostname der VM:" "$HN")
    [[ "$HN" =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]] && break
    whiptail --backtitle "$BT" --msgbox "Ungültiger Hostname (Buchstaben, Ziffern, Bindestrich)." 8 60
  done
  CPU_TYPE=$(ask_choice "CPU-Typ" "CPU-Modell" "$CPU_TYPE" "host" "Host (beste Leistung)" "x86-64-v2-AES" "x86-64-v2-AES (für Live-Migration im Cluster)")
  CORES=$(ask_number "CPU-Kerne" "Anzahl CPU-Kerne:" "$CORES" 1 64)
  RAM=$(ask_number "Arbeitsspeicher" "Arbeitsspeicher in MiB:" "$RAM" 1024 262144)

  local bridges=() b
  while read -r b; do [[ -n "$b" ]] && bridges+=("$b" "Netzwerkbrücke"); done \
    < <(ip -o link show type bridge 2>/dev/null | awk -F': ' '{print $2}' | grep -E '^vmbr' | sort)
  if (( ${#bridges[@]} > 2 )); then
    BRG=$(ask_choice "Netzwerk" "Netzwerkbrücke (im LAN der Wechselrichter)" "$BRG" "${bridges[@]}")
  else
    BRG=$(ask_input "Netzwerk" "Netzwerkbrücke (im LAN der Wechselrichter):" "$BRG")
  fi
  MAC=$(ask_input "MAC-Adresse" "MAC-Adresse:" "$MAC")
  v=$(ask_input "VLAN" "VLAN-Tag (leer = kein VLAN):" "$VLAN"); VLAN="$v"
  v=$(ask_input "MTU" "MTU (leer = Standard):" "$MTU"); MTU="$v"

  NET_MODE=$(ask_choice "IP-Adresse" "IP-Konfiguration" "$NET_MODE" "dhcp" "DHCP" "static" "Feste IP-Adresse (empfohlen für Dauerbetrieb)")
  if [[ "$NET_MODE" == static ]]; then
    while true; do
      IP_CIDR=$(ask_input "Feste IP" "IP-Adresse mit Präfix, z. B. 192.168.1.20/24:" "${IP_CIDR:-192.168.1.20/24}")
      [[ "$IP_CIDR" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$ ]] && break
      whiptail --backtitle "$BT" --msgbox "Format: 192.168.1.20/24" 8 40
    done
    GW=$(ask_input "Gateway" "Gateway (Router), z. B. 192.168.1.1:" "${GW:-${IP_CIDR%.*}.1}")
    DNS=$(ask_input "DNS" "DNS-Server (leer = Gateway):" "${DNS:-$GW}")
  fi

  CIUSER=$(ask_input "Benutzer" "Benutzername für die Anmeldung (SSH/Konsole):" "$CIUSER")
  v=$(ask_password "Passwort" "Passwort für $CIUSER (leer = zufälliges Passwort erzeugen):")
  if [[ -n "$v" ]]; then CIPASS="$v"; PASS_GENERATED=0; fi
  local keydef=""
  [[ -f /root/.ssh/id_ed25519.pub ]] && keydef=/root/.ssh/id_ed25519.pub
  [[ -z "$keydef" && -f /root/.ssh/id_rsa.pub ]] && keydef=/root/.ssh/id_rsa.pub
  SSH_KEY=$(ask_input "SSH-Key" "Öffentlicher SSH-Key: Pfad zu einer Datei oder Key einfügen (leer = keiner):" "$keydef")

  EMS_PORT=$(ask_number "EMS-Port" "Port für Dashboard und API:" "$EMS_PORT" 1 65535)
  BRANCH=$(ask_input "Version" "Git-Branch des EMS:" "$BRANCH")
  if ask_yesno "Start" "VM nach dem Erstellen starten und EMS installieren?" yes; then START=yes; else START=no; fi
}

select_storage() {  # $1 = Inhaltstyp (images | snippets)
  local content=$1 items=() name type free n=0
  while read -r name type _ _ _ free _; do
    [[ -z "$name" ]] && continue
    items+=("$name" "$(printf '%-10s frei: %s GiB' "$type" "$((free / 1024 / 1024))")")
    n=$((n + 1))
  done < <(pvesm status -content "$content" 2>/dev/null | awk 'NR>1 && $3=="active"')
  if (( n == 0 )); then echo ""; return; fi
  if (( n == 1 || NONINTERACTIVE == 1 )); then echo "${items[0]}"; return; fi
  ask_choice "Speicher" "Speicher für $([[ $content == images ]] && echo 'die VM-Festplatte' || echo 'Cloud-Init-Snippets')" \
    "${items[0]}" "${items[@]}"
}

prepare_snippets() {
  SNIP_STORAGE=$(select_storage snippets)
  if [[ -z "$SNIP_STORAGE" ]]; then
    local cur
    cur=$(awk '/^dir: local$/{f=1;next} f&&/^[a-z]/{exit} f&&$1=="content"{print $2;exit}' /etc/pve/storage.cfg 2>/dev/null || true)
    if [[ -z "$cur" ]]; then
      msg_error "Kein Speicher mit Inhaltstyp 'Snippets' gefunden und die Inhalte von 'local' sind nicht lesbar."
      msg_warn "Bitte in Proxmox unter Rechenzentrum → Storage → local → Inhalt zusätzlich 'Snippets' aktivieren"
      msg_warn "und das Skript erneut starten."
      exit 1
    fi
    if ask_yesno "Snippets" "Für die automatische Installation braucht Proxmox einen Speicher mit dem Inhaltstyp 'Snippets'.\n\nSoll 'Snippets' beim Speicher 'local' aktiviert werden?\n(Bestehende Inhalte bleiben unverändert.)" yes; then
      run pvesm set local --content "${cur},snippets"
      SNIP_STORAGE=local
      msg_ok "Snippets auf Speicher 'local' aktiviert"
    else
      msg_error "Ohne Snippet-Speicher ist keine automatische Installation möglich."; exit 1
    fi
  fi
}

# ----------------------------------------------------------------------------- Erstellung
get_image() {
  local codename url sums
  codename=$([[ "$UBUNTU" == 22.04 ]] && echo jammy || echo noble)
  url="https://cloud-images.ubuntu.com/${codename}/current/${codename}-server-cloudimg-amd64.img"
  IMG="/var/lib/vz/template/cache/ems-${codename}-server-cloudimg-amd64.img"
  if [[ "$DRY" == 1 ]]; then run curl -fL -o "$IMG" "$url"; return; fi
  mkdir -p "$(dirname "$IMG")"
  if [[ -f "$IMG" && -n "$(find "$IMG" -mtime -14 2>/dev/null)" ]]; then
    msg_ok "Verwende zwischengespeichertes Ubuntu-Image ($(basename "$IMG"))"
    return
  fi
  msg_info "Lade Ubuntu $UBUNTU Cloud-Image"
  curl -fL --progress-bar -o "$TEMP_DIR/img" "$url"
  msg_info "Prüfe Prüfsumme"
  sums=$(curl -fsSL "https://cloud-images.ubuntu.com/${codename}/current/SHA256SUMS")
  local expected actual
  expected=$(awk -v f="${codename}-server-cloudimg-amd64.img" '$2=="*"f || $2==f {print $1}' <<<"$sums")
  actual=$(sha256sum "$TEMP_DIR/img" | awk '{print $1}')
  [[ -n "$expected" && "$expected" == "$actual" ]] || { msg_error "Prüfsumme stimmt nicht – Download beschädigt."; exit 1; }
  mv "$TEMP_DIR/img" "$IMG"
  msg_ok "Ubuntu-Image geladen und geprüft"
}

write_vendor_data() {
  local demo_flag="" file
  [[ "$DEMO" == yes ]] && demo_flag="--demo"
  file="ems-${VMID}-vendor.yaml"
  if [[ "$DRY" == 1 ]]; then
    SNIPPET_FILE="$TEMP_DIR/$file"
  else
    SNIPPET_FILE="$(pvesm path "${SNIP_STORAGE}:snippets/${file}")"
    mkdir -p "$(dirname "$SNIPPET_FILE")"
  fi
  cat > "$SNIPPET_FILE" <<EOF
#cloud-config
# Automatische EMS-Installation beim ersten Start (erstellt von ems-vm.sh)
package_update: true
packages:
  - qemu-guest-agent
  - git
  - curl
runcmd:
  - systemctl start qemu-guest-agent || true
  - - bash
    - -c
    - >-
      echo running > /var/lib/ems-status;
      if git clone -q --depth 1 --branch '${BRANCH}' '${REPO_URL}' /opt/ems-src &&
      bash /opt/ems-src/deploy/install.sh --unattended --port ${EMS_PORT} ${demo_flag};
      then echo ok > /var/lib/ems-status; else echo failed > /var/lib/ems-status; fi
      >> /var/log/ems-install.log 2>&1
EOF
  CICUSTOM="vendor=${SNIP_STORAGE}:snippets/${file}"
  if [[ "$DRY" == 1 ]]; then
    msg_info "Cloud-Init-Snippet (dry-run):"; sed 's/^/      /' "$SNIPPET_FILE"
  fi
}

create_vm() {
  local net0 ipcfg disk_opts sshfile=""
  net0="virtio=${MAC},bridge=${BRG}${VLAN:+,tag=$VLAN}${MTU:+,mtu=$MTU}"
  if [[ "$NET_MODE" == static ]]; then ipcfg="ip=${IP_CIDR},gw=${GW}"; else ipcfg="ip=dhcp"; fi
  disk_opts="discard=on,ssd=1,iothread=1"
  [[ "$CACHE" != none ]] && disk_opts+=",cache=${CACHE}"

  msg_info "Erstelle VM $VMID ($HN)"
  run qm create "$VMID" --name "$HN" --machine "$MACHINE" --cpu "$CPU_TYPE" --cores "$CORES" \
    --memory "$RAM" --ostype l26 --scsihw virtio-scsi-single --agent enabled=1 \
    --net0 "$net0" --serial0 socket --vga serial0 --onboot 1 --tags ems \
    --description "<b>EMS – Energie-Management-System</b><br>Oberfläche: Port ${EMS_PORT}<br>Wartung in der VM: <code>sudo ems-setup</code><br>Quelle: ${REPO_URL}"
  VM_CREATED=1
  run qm set "$VMID" --scsi0 "${STORAGE}:0,import-from=${IMG},${disk_opts}" >/dev/null
  run qm resize "$VMID" scsi0 "${DISK}G" >/dev/null
  run qm set "$VMID" --ide2 "${STORAGE}:cloudinit" --boot order=scsi0 >/dev/null
  msg_ok "VM $VMID erstellt (${CORES} Kerne, ${RAM} MiB RAM, ${DISK} GiB)"

  msg_info "Konfiguriere Cloud-Init"
  if [[ -n "$SSH_KEY" ]]; then
    sshfile="$TEMP_DIR/sshkey.pub"
    if [[ -f "$SSH_KEY" ]]; then cp "$SSH_KEY" "$sshfile"; else printf '%s\n' "$SSH_KEY" > "$sshfile"; fi
  fi
  run qm set "$VMID" --ciuser "$CIUSER" --cipassword "$CIPASS" --ipconfig0 "$ipcfg" \
    ${DNS:+--nameserver "$DNS"} ${sshfile:+--sshkeys "$sshfile"} >/dev/null
  write_vendor_data
  run qm set "$VMID" --cicustom "$CICUSTOM" >/dev/null
  msg_ok "Cloud-Init konfiguriert (Benutzer $CIUSER, ${NET_MODE})"
}

guest_out() {  # gibt out-data eines Befehls im Gast zurück
  local json
  json=$(qm guest exec "$VMID" -- "$@" 2>/dev/null) || return 1
  sed -n 's/.*"out-data" *: *"\([^"]*\)".*/\1/p' <<<"$json" | sed 's/\\n/ /g'
}

wait_for_install() {
  if [[ "$DRY" == 1 ]]; then run qm start "$VMID"; VM_IP="<IP>"; return; fi
  msg_info "Starte VM $VMID"
  qm start "$VMID"
  msg_ok "VM gestartet"
  msg_info "Warte auf Installation des EMS (erster Start, typ. 3–10 Minuten)"
  local start=$SECONDS status="" elapsed
  while (( SECONDS - start < 1800 )); do
    status=$(guest_out cat /var/lib/ems-status | tr -d ' ' || true)
    elapsed=$(( SECONDS - start ))
    printf '\r   %s⏳%s %02d:%02d  %s ' "$YW" "$CL" $((elapsed / 60)) $((elapsed % 60)) \
      "$( [[ -z "$status" ]] && echo 'System startet / Pakete werden installiert …' || echo "Status: $status" )"
    [[ "$status" == ok || "$status" == failed ]] && break
    sleep 10
  done
  echo
  VM_IP=$(guest_out hostname -I | awk '{print $1}' || true)
  case "$status" in
    ok) msg_ok "EMS installiert und gestartet" ;;
    failed)
      msg_error "Installation in der VM fehlgeschlagen."
      msg_warn "Log ansehen: in der VM 'sudo cat /var/log/ems-install.log'"
      msg_warn "Erneut versuchen: in der VM 'sudo bash /opt/ems-src/deploy/install.sh --unattended'"
      VM_CREATED=0; exit 1 ;;
    *)
      msg_warn "Zeitüberschreitung – die VM läuft weiter, die Installation evtl. auch."
      msg_warn "Prüfen: in der VM 'sudo cat /var/log/ems-install.log'" ;;
  esac
}

summary() {
  echo
  setting "VM-ID:" "$VMID"
  setting "Hostname:" "$HN"
  setting "Ubuntu:" "$UBUNTU LTS"
  setting "Maschinentyp:" "$MACHINE"
  setting "CPU:" "$CORES × $CPU_TYPE"
  setting "RAM:" "$RAM MiB"
  setting "Festplatte:" "$DISK GiB auf $STORAGE (Cache: $CACHE)"
  setting "Netzwerk:" "$BRG${VLAN:+ VLAN $VLAN}${MTU:+ MTU $MTU}, MAC $MAC"
  setting "IP:" "$([[ $NET_MODE == static ]] && echo "$IP_CIDR, Gateway $GW" || echo DHCP)"
  setting "Benutzer:" "$CIUSER$([[ -n $SSH_KEY ]] && echo ' + SSH-Key')"
  setting "EMS-Port:" "$EMS_PORT"
  setting "Demo-Modus:" "$DEMO"
  setting "EMS-Quelle:" "$REPO_URL ($BRANCH)"
  setting "Snippets:" "$SNIP_STORAGE"
  echo
}

# ----------------------------------------------------------------------------- Ablauf
header_info
check_root
pve_check
arch_check

ask_yesno "$APP" "Dieses Skript erstellt eine neue Ubuntu-VM und installiert darin automatisch das Energie-Management-System (EMS).\n\nFortfahren?" yes || exit_script

default_settings
if ask_yesno "Einstellungen" "Standardeinstellungen verwenden?\n\n  Ubuntu 24.04 · 2 Kerne · 2 GiB RAM · 16 GiB Disk\n  vmbr0 · DHCP · Benutzer 'ems' · Port 8080\n\n'Nein' öffnet die erweiterten Einstellungen." yes; then
  header_info; msg_ok "Standardeinstellungen"
else
  header_info; msg_ok "Erweiterte Einstellungen"
  advanced_settings
fi
if ask_yesno "Demo-Modus" "Demo-Modus aktivieren?\n\nDann stellt ein eingebauter Simulator eine Beispielanlage bereit (PV, Speicher, Wallbox, Heizstab, Unterzähler), damit du das EMS ohne echte Geräte ausprobieren kannst. Lässt sich später in der Weboberfläche unter System abschalten." no; then
  DEMO=yes
fi
[[ -z "$CIPASS" ]] && { CIPASS="$(random_password)"; PASS_GENERATED=1; }

STORAGE=$(select_storage images)
[[ -n "$STORAGE" ]] || { msg_error "Kein aktiver Speicher für VM-Festplatten gefunden."; exit 1; }
prepare_snippets
summary
ask_yesno "Bestätigen" "VM $VMID ($HN) jetzt mit diesen Einstellungen erstellen?" yes || exit_script

get_image
create_vm
VM_IP=""
if [[ "$START" == yes ]]; then wait_for_install; fi

echo
printf ' %s🎉 Fertig!%s\n\n' "$GN" "$CL"
setting "VM:" "$VMID ($HN)"
if [[ -n "${VM_IP:-}" ]]; then
  setting "Oberfläche:" "http://${VM_IP}:${EMS_PORT}/   (beim ersten Aufruf Admin-Konto anlegen)"
  setting "API-Doku:" "http://${VM_IP}:${EMS_PORT}/api/docs"
  setting "SSH:" "ssh ${CIUSER}@${VM_IP}"
elif [[ "$START" == yes ]]; then
  setting "Oberfläche:" "http://<IP der VM>:${EMS_PORT}/"
else
  setting "Start:" "qm start $VMID   (EMS wird beim ersten Start installiert)"
fi
setting "Benutzer:" "$CIUSER"
setting "Konsole:" "VM $VMID → Console (xterm.js), ggf. einmal Enter drücken, Anmeldung als $CIUSER"
if [[ "$PASS_GENERATED" == 1 ]]; then
  setting "Passwort:" "$CIPASS   (bitte notieren! Änderbar unter VM → Cloud-Init)"
fi
setting "Einstellungen:" "in der Weboberfläche (Geräte, Regelung, Benutzer)"
setting "Wartung:" "in der VM: sudo ems-setup (Update, Port, Passwort zurücksetzen)"
echo
