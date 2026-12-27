#!/usr/bin/env bash
# Installs the watcher as a systemd user service in WSL, or updates it. Safe to run again. No root needed.
#   install.sh               copy the scripts, write the units, start the watcher now and whenever WSL starts, and
#                            the daily review at 09:00
#   install.sh --uninstall   stop both and remove the units and the scripts; what they recorded stays
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
app="$HOME/.local/share/mtg-watch"
state="$HOME/.local/state/mtg-watch"
units="$HOME/.config/systemd/user"
unit="$units/mtg-watch.service"
lingered="$state/linger-enabled-by-install"

# Under `wsl -- bash install.sh` this can be unset, and then systemctl --user can't find its bus.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

die() { echo "$*" >&2; exit 1; }

case "${1:-}" in
  --uninstall)
    systemctl --user disable --now mtg-watch.service mtg-review.timer 2>/dev/null || true
    rm -f "$unit" "$units"/mtg-review.{service,timer}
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
mkdir -p "$app" "$state" "$units"
chmod 700 "$state"
install -m 644 "$here"/*.py "$here/prompt.txt" "$app/"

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

# claude.env holds CLAUDE_CODE_OAUTH_TOKEN=..., from `claude setup-token`. Without it Claude's normal login is used.
cat > "$units/mtg-review.service" <<UNIT
[Unit]
Description=Review the last 24 hours of the MTG site

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -u %h/.local/share/mtg-watch/review.py --claude --wait 15
EnvironmentFile=-%h/.local/state/mtg-watch/claude.env
TimeoutStartSec=45min
MemoryMax=2G
UNIT

# Persistent: a morning when WSL was off is made up for when it starts; --wait gives the cluster time to come up.
cat > "$units/mtg-review.timer" <<UNIT
[Unit]
Description=Review the MTG site every morning

[Timer]
OnCalendar=*-*-* 09:00:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT

# Without lingering the user's services start only when WSL opens a login session, and stop with the last one.
if [ "$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null)" != yes ]; then
  loginctl enable-linger "$(id -un)"
  touch "$lingered"
fi

systemctl --user daemon-reload
systemctl --user enable mtg-watch.service
systemctl --user restart mtg-watch.service
systemctl --user enable mtg-review.timer
systemctl --user restart mtg-review.timer
echo "running; records in $state, log: journalctl --user -u mtg-watch"
echo "daily review at 09:00 $(date +%Z), reports in $state/reports: systemctl --user list-timers mtg-review.timer"
echo "wait for an incident: python3 $app/wait_incident.py --help"
