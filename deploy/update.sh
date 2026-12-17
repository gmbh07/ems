#!/usr/bin/env bash
# =============================================================================
#  EMS – Update aus der Weboberfläche (läuft als root über ems-update.service)
#  Holt den neuesten Stand aus dem Repository und startet damit den Installer,
#  damit immer die neue Installer-Version die Aktualisierung durchführt.
# =============================================================================
set -uo pipefail

STATE_DIR=/var/lib/ems
LOG="$STATE_DIR/update.log"
STATUS="$STATE_DIR/update.status"
APP_DIR=/opt/ems
SRC_DIR=/opt/ems-src
INFO="$APP_DIR/install-info.json"

install -m 640 -o root -g ems /dev/null "$LOG" 2>/dev/null || : > "$LOG"
exec >>"$LOG" 2>&1

status() { printf '{"state": "%s", "time": %s, "message": "%s"}\n' "$1" "$(date +%s)" "$2" > "$STATUS.tmp"
           chgrp ems "$STATUS.tmp" 2>/dev/null; chmod 640 "$STATUS.tmp"; mv -f "$STATUS.tmp" "$STATUS"; }

json_get() { sed -n "s/.*\"$1\": *\"\([^\"]*\)\".*/\1/p" "$INFO" 2>/dev/null | head -n1; }

status running "Update läuft"
echo "=== Update gestartet: $(date '+%d.%m.%Y %H:%M:%S') ==="
REPO="$(json_get repo)";   REPO="${REPO:-https://github.com/gmbh07/ems.git}"
BRANCH="$(json_get branch)"; BRANCH="${BRANCH:-main}"

if [[ -d "$SRC_DIR/.git" ]]; then
  echo "Hole neuesten Stand ($BRANCH) …"
  git -C "$SRC_DIR" remote set-url origin "$REPO" &&
  git -C "$SRC_DIR" fetch --depth 1 origin "$BRANCH" &&
  git -C "$SRC_DIR" checkout -q -f -B "$BRANCH" FETCH_HEAD
else
  echo "Lade $REPO ($BRANCH) …"
  rm -rf "$SRC_DIR" && git clone -q --depth 1 --branch "$BRANCH" "$REPO" "$SRC_DIR"
fi
rc=$?
if [[ $rc -ne 0 ]]; then
  echo "Quellcode konnte nicht geladen werden (Internetverbindung?)"
  status failed "Quellcode konnte nicht geladen werden"
  exit 1
fi
echo "Neuer Stand: $(git -C "$SRC_DIR" log -1 --format='%h %s')"

# --install statt --update: der Quellcode ist bereits aktuell
EMS_REPO="$REPO" EMS_BRANCH="$BRANCH" bash "$SRC_DIR/deploy/install.sh" --install --unattended </dev/null
rc=$?
if [[ $rc -eq 0 ]]; then
  echo "=== Update abgeschlossen: $(date '+%d.%m.%Y %H:%M:%S') ==="
  status ok "Update abgeschlossen"
else
  echo "=== Update fehlgeschlagen (Code $rc) ==="
  status failed "Update fehlgeschlagen (Code $rc) – Details im Protokoll"
fi
exit $rc
