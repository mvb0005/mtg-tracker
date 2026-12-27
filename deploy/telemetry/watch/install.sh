#!/usr/bin/env bash
# Installs the watcher as a systemd user service in WSL, or updates it. Safe to run again. No root needed.
#   install.sh               copy the scripts, write the unit, start it now and whenever WSL starts
#   install.sh --uninstall   stop it and remove the unit and the scripts; what it recorded stays
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
app="$HOME/.local/share/mtg-watch"
state="$HOME/.local/state/mtg-watch"
unit="$HOME/.config/systemd/user/mtg-watch.service"
lingered="$state/linger-enabled-by-install"

# Under `wsl -- bash install.sh` this can be unset, and then systemctl --user can't find its bus.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

die() { echo "$*" >&2; exit 1; }

case "${1:-}" in
  --uninstall)
    systemctl --user disable --now mtg-watch.service 2>/dev/null || true
    rm -f "$unit"
    rm -rf "$app"
    systemctl --user daemon-reload
    if [ -e "$lingered" ]; then
      loginctl disable-linger "$(id -un)"
      rm -f "$lingered"
    fi
    echo "removed; its records are still in $state"
    exit 0
    ;;
  "") ;;
  *) die "usage: install.sh [--uninstall]" ;;
esac

[ "$(uname -s)" = Linux ] || die "run this inside WSL"
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "needs python3 3.11 or later"
systemctl --user show-environment >/dev/null || die "no systemd user session (is systemd=true in /etc/wsl.conf?)"

# A copy, so that switching branches in a clone can't change or remove what is running.
mkdir -p "$app" "$state" "$(dirname "$unit")"
chmod 700 "$state"
install -m 644 "$here"/*.py "$app/"

cat > "$unit" <<UNIT
[Unit]
Description=Watch the MTG site and its node, record incidents
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/python3 -u %h/.local/share/mtg-watch/watch.py
Restart=always
RestartSec=10
MemoryMax=256M

[Install]
WantedBy=default.target
UNIT

# Without lingering the user's services start only when WSL opens a login session, and stop with the last one.
if [ "$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null)" != yes ]; then
  loginctl enable-linger "$(id -un)"
  touch "$lingered"
fi

systemctl --user daemon-reload
systemctl --user enable mtg-watch.service
systemctl --user restart mtg-watch.service
echo "running; records in $state, log: journalctl --user -u mtg-watch"
echo "wait for an incident: python3 $app/wait_incident.py --help"
