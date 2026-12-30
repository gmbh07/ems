#!/usr/bin/env bash
# =============================================================================
#  EMS – Update bzw. Rückkehr zu einer früheren Version aus der Weboberfläche
#  (läuft als root über ems-update.service)
#
#  Auftrag: /var/lib/ems/update-action.json, z. B.
#    {"action": "update"}                                     neuester Stand
#    {"action": "rollback", "commit": "<sha>", "restore_db": "<datei>"}
#  Vor jeder Änderung merkt sich das Skript den installierten Stand
#  (update-history.json) und sichert die Datenbank (backups/).
#  Danach startet der Installer der Zielversion die eigentliche Installation.
# =============================================================================
set -uo pipefail

STATE_DIR="${EMS_STATE_DIR:-/var/lib/ems}"
LOG="$STATE_DIR/update.log"
STATUS="$STATE_DIR/update.status"
ACTION_FILE="$STATE_DIR/update-action.json"
HISTORY="$STATE_DIR/update-history.json"
BACKUP_DIR="$STATE_DIR/backups"
KEEP_BACKUPS=5
APP_DIR="${EMS_APP_DIR:-/opt/ems}"
SRC_DIR="${EMS_SRC_DIR:-/opt/ems-src}"
INFO="$APP_DIR/install-info.json"
CONF="${EMS_CONF:-/etc/ems/config.yaml}"
PY="${EMS_PYTHON:-$APP_DIR/venv/bin/python}"

# In $STATE_DIR darf der Dienst (Benutzer ems) schreiben und löschen. Dieses Skript läuft als root und schreibt dort deshalb
# nur als Benutzer ems: Eine untergeschobene Verknüpfung (Symlink) führt sonst zu fremden Systemdateien.
as_ems() { if [[ $EUID -eq 0 ]] && id ems &>/dev/null; then runuser -u ems -- "$@"; else "$@"; fi; }

as_ems rm -f "$LOG" "$STATUS.tmp"
exec > >(as_ems sh -c 'umask 027; exec cat >> "$1"' sh "$LOG") 2>&1
LOG_PID=$!
# Der Auftrag bleibt bis zum Ende liegen (Stromausfall während des Updates). Zuletzt das Protokoll fertig schreiben lassen.
finish() {
  as_ems rm -f "$ACTION_FILE"; exec >&- 2>&-
  for _ in $(seq 50); do kill -0 "$LOG_PID" 2>/dev/null || break; sleep 0.1; done
}
trap finish EXIT

status() { printf '{"state": "%s", "time": %s, "message": "%s", "action": "%s"}\n' "$1" "$(date +%s)" "$2" "${ACTION:-update}" \
             | as_ems sh -c 'umask 027; cat > "$1.tmp" && mv -f "$1.tmp" "$1"' sh "$STATUS"; }

json_get() { sed -n "s/.*\"$1\": *\"\([^\"]*\)\".*/\1/p" "$2" 2>/dev/null | head -n1; }

# ------------------------------------------------------------------ Auftrag lesen
ACTION=update; TARGET=""; RESTORE=""
if [[ -f "$ACTION_FILE" ]]; then
  ACTION="$(json_get action "$ACTION_FILE")"; ACTION="${ACTION:-update}"
  TARGET="$(json_get commit "$ACTION_FILE")"
  RESTORE="$(json_get restore_db "$ACTION_FILE")"
fi
if [[ "$ACTION" == rollback ]]; then
  if ! [[ "$TARGET" =~ ^[0-9a-f]{7,40}$ ]]; then
    status failed "Ungültige Zielversion"; echo "Ungültige Zielversion: $TARGET"; exit 1
  fi
  if [[ -n "$RESTORE" ]] && { ! [[ "$RESTORE" =~ ^ems-[0-9A-Za-z_.-]+\.db$ ]] || [[ ! -f "$BACKUP_DIR/$RESTORE" ]]; }; then
    status failed "Datenbank-Sicherung nicht gefunden"; echo "Sicherung nicht gefunden: $RESTORE"; exit 1
  fi
  status running "Rückkehr zu früherer Version läuft"
  echo "=== Rückkehr zu Version ${TARGET:0:7} gestartet: $(date '+%d.%m.%Y %H:%M:%S') ==="
else
  ACTION=update
  status running "Update läuft"
  echo "=== Update gestartet: $(date '+%d.%m.%Y %H:%M:%S') ==="
fi
REPO="$(json_get repo "$INFO")";     REPO="${REPO:-https://github.com/gmbh07/ems.git}"
BRANCH="$(json_get branch "$INFO")"; BRANCH="${BRANCH:-main}"

# ------------------------------------------------------------------ bisherigen Stand merken, Datenbank sichern
DB="$("$PY" -I -c "import sys; sys.path.insert(0, '$APP_DIR')
from ems.config import load_config
print(load_config('$CONF').database)" 2>/dev/null)"
DB="${DB:-$STATE_DIR/ems.db}"
CUR="$(json_get commit "$INFO")"
BACKUP=""
# frühere Fassungen legten diese Dateien als root an
chown -h ems:ems "$BACKUP_DIR" "$HISTORY" "$STATUS" 2>/dev/null
as_ems mkdir -p -m 750 "$BACKUP_DIR"
if [[ -f "$DB" ]]; then
  BACKUP="ems-$(date +%Y%m%d-%H%M%S)-${CUR:0:7}.db"
  echo "Sichere Datenbank nach $BACKUP_DIR/$BACKUP …"
  if as_ems "$PY" -I -c "import os, sqlite3, sys
os.umask(0o027)
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()" "$DB" "$BACKUP_DIR/$BACKUP"; then
    # nur die neuesten Sicherungen behalten
    as_ems sh -c 'ls -1t "$1"/ems-*.db 2>/dev/null | tail -n +"$2" | xargs -r rm -f' sh "$BACKUP_DIR" $((KEEP_BACKUPS + 1))
  else
    echo "Warnung: Datenbank-Sicherung fehlgeschlagen"; BACKUP=""
  fi
fi
if [[ -f "$INFO" ]]; then
  as_ems env H_BACKUP="$BACKUP" "$PY" -I -c "import json, os, sys, time
os.umask(0o027)
info, hist = {}, []
try: info = json.load(open(sys.argv[1]))
except Exception: pass
try: hist = json.load(open(sys.argv[2]))
except Exception: pass
try:
    import re
    txt = open(sys.argv[3]).read()
    m = re.search(r'__version__\s*=\s*\"([^\"]+)\"', txt)
    if m: info['version'] = m.group(1)
except Exception: pass
if info.get('commit'):
    info['left_at'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    info['backup'] = os.environ.get('H_BACKUP', '')
    hist = [h for h in hist if h.get('commit') != info['commit']]
    hist.insert(0, info)
    json.dump(hist[:20], open(sys.argv[2] + '.tmp', 'w'), ensure_ascii=False, indent=1)
    os.replace(sys.argv[2] + '.tmp', sys.argv[2])" "$INFO" "$HISTORY" "$APP_DIR/ems/__init__.py"
fi

# ------------------------------------------------------------------ Quellcode der Zielversion holen
if [[ ! -d "$SRC_DIR/.git" ]]; then
  echo "Lade $REPO …"
  rm -rf "$SRC_DIR" && git clone -q --depth 1 --branch "$BRANCH" "$REPO" "$SRC_DIR"
fi
git -C "$SRC_DIR" remote set-url origin "$REPO"
if [[ "$ACTION" == rollback ]]; then
  # Gehört die Version zum Zweig? GitHub liefert über die Adresse eines Projekts auch Stände aus fremden Kopien (Forks).
  # Geprüft wird hier als root und nicht nur in der Weboberfläche. Geladen werden dafür nur die Versionsangaben.
  CHECK="$(mktemp -d)"
  if ! git clone -q --bare --filter=tree:0 --single-branch --branch "$BRANCH" "$REPO" "$CHECK/repo"; then
    rm -rf "$CHECK"; status failed "Quellcode konnte nicht geladen werden"; echo "Versionsliste nicht abrufbar"; exit 1
  fi
  export GIT_NO_LAZY_FETCH=1                      # unbekannte Versionen nicht nachladen
  git -C "$CHECK/repo" merge-base --is-ancestor "$TARGET" "$BRANCH" 2>/dev/null; known=$?
  unset GIT_NO_LAZY_FETCH
  rm -rf "$CHECK"
  if [[ $known -ne 0 ]]; then
    status failed "Diese Version gehört nicht zum EMS"; echo "Version $TARGET ist nicht Teil von $BRANCH – abgebrochen"; exit 1
  fi
  echo "Hole Version ${TARGET:0:7} …"
  git -C "$SRC_DIR" fetch -q --depth 1 origin "$TARGET" &&
  git -C "$SRC_DIR" checkout -q -f -B "$BRANCH" FETCH_HEAD
else
  echo "Hole neuesten Stand ($BRANCH) …"
  git -C "$SRC_DIR" fetch -q --depth 1 origin "$BRANCH" &&
  git -C "$SRC_DIR" checkout -q -f -B "$BRANCH" FETCH_HEAD
fi
rc=$?
if [[ $rc -ne 0 ]]; then
  echo "Quellcode konnte nicht geladen werden (Internetverbindung? Version vorhanden?)"
  status failed "Quellcode konnte nicht geladen werden"
  exit 1
fi
echo "Neuer Stand: $(git -C "$SRC_DIR" log -1 --format='%h %s')"

# ------------------------------------------------------------------ optional Datenbank zurückspielen
if [[ "$ACTION" == rollback && -n "$RESTORE" ]]; then
  echo "Stelle Datenbank-Sicherung $RESTORE wieder her …"
  systemctl stop ems 2>/dev/null || true
  as_ems rm -f "$DB-wal" "$DB-shm"
  as_ems sh -c 'umask 027; cp -f "$1" "$2" && chmod 640 "$2"' sh "$BACKUP_DIR/$RESTORE" "$DB"
fi

# --install statt --update: der Quellcode liegt bereits vor
EMS_REPO="$REPO" EMS_BRANCH="$BRANCH" bash "$SRC_DIR/deploy/install.sh" --install --unattended </dev/null
rc=$?
if [[ $rc -eq 0 ]]; then
  if [[ "$ACTION" == rollback ]]; then
    echo "=== Rückkehr abgeschlossen: $(date '+%d.%m.%Y %H:%M:%S') ==="
    status ok "Frühere Version ${TARGET:0:7} installiert"
  else
    echo "=== Update abgeschlossen: $(date '+%d.%m.%Y %H:%M:%S') ==="
    status ok "Update abgeschlossen"
  fi
else
  echo "=== Fehlgeschlagen (Code $rc) ==="
  status failed "Fehlgeschlagen (Code $rc) – Details im Protokoll"
fi
exit $rc
