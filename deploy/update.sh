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

install -m 640 -o root -g ems /dev/null "$LOG" 2>/dev/null || : > "$LOG"
exec >>"$LOG" 2>&1

status() { printf '{"state": "%s", "time": %s, "message": "%s", "action": "%s"}\n' "$1" "$(date +%s)" "$2" "${ACTION:-update}" > "$STATUS.tmp"
           chgrp ems "$STATUS.tmp" 2>/dev/null; chmod 640 "$STATUS.tmp"; mv -f "$STATUS.tmp" "$STATUS"; }

json_get() { sed -n "s/.*\"$1\": *\"\([^\"]*\)\".*/\1/p" "$2" 2>/dev/null | head -n1; }

# ------------------------------------------------------------------ Auftrag lesen
ACTION=update; TARGET=""; RESTORE=""
if [[ -f "$ACTION_FILE" ]]; then
  ACTION="$(json_get action "$ACTION_FILE")"; ACTION="${ACTION:-update}"
  TARGET="$(json_get commit "$ACTION_FILE")"
  RESTORE="$(json_get restore_db "$ACTION_FILE")"
  # Der Auftrag bleibt bis zum Ende liegen (Stromausfall während des Updates)
  trap 'rm -f "$ACTION_FILE"' EXIT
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
mkdir -p "$BACKUP_DIR"; chgrp ems "$BACKUP_DIR" 2>/dev/null; chmod 750 "$BACKUP_DIR"
if [[ -f "$DB" ]]; then
  BACKUP="ems-$(date +%Y%m%d-%H%M%S)-${CUR:0:7}.db"
  echo "Sichere Datenbank nach $BACKUP_DIR/$BACKUP …"
  if "$PY" -I -c "import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()" "$DB" "$BACKUP_DIR/$BACKUP"; then
    chgrp ems "$BACKUP_DIR/$BACKUP" 2>/dev/null; chmod 640 "$BACKUP_DIR/$BACKUP"
    # nur die neuesten Sicherungen behalten
    ls -1t "$BACKUP_DIR"/ems-*.db 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -f
  else
    echo "Warnung: Datenbank-Sicherung fehlgeschlagen"; BACKUP=""
  fi
fi
if [[ -f "$INFO" ]]; then
  H_BACKUP="$BACKUP" "$PY" -I -c "import json, os, sys, time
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
  chgrp ems "$HISTORY" 2>/dev/null; chmod 640 "$HISTORY" 2>/dev/null
fi

# ------------------------------------------------------------------ Quellcode der Zielversion holen
if [[ ! -d "$SRC_DIR/.git" ]]; then
  echo "Lade $REPO …"
  rm -rf "$SRC_DIR" && git clone -q --depth 1 --branch "$BRANCH" "$REPO" "$SRC_DIR"
fi
git -C "$SRC_DIR" remote set-url origin "$REPO"
if [[ "$ACTION" == rollback ]]; then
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
  rm -f "$DB-wal" "$DB-shm"
  cp -f "$BACKUP_DIR/$RESTORE" "$DB" && chown ems:ems "$DB" && chmod 640 "$DB"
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
