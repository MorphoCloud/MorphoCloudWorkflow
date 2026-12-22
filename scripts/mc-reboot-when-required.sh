#!/bin/sh
# Weekly reboot of a MorphoCloud server VM, only when an update asked for one
# (a new kernel, libc, ...): SERVER_UPDATES.md. Installed as
# /usr/local/sbin/mc-reboot-when-required by install-reboot-when-required.sh and
# run by root from /etc/cron.d/morphocloud-reboot, once a week, at a time set per
# host so the two runners are never down together.
#
# Before it reboots it waits (at most WAIT_ROUNDS x 5 minutes) while any of
# these runs: a GitHub Actions job (Runner.Worker), an apt or dpkg run, the
# incident harvester. On a runner host it then stops the runner agents, so no
# new job starts in the minute before the reboot; they start again at boot
# (enabled units). When the wait runs out, it reboots nothing this week and
# says so at priority err, which the harvester ships and patch-check.py reports
# when the reboot is overdue.
set -u
WAIT_ROUNDS=24
TAG=mc-reboot

[ -f /var/run/reboot-required ] || exit 0

busy() {
  pgrep -f '[R]unner\.Worker' >/dev/null && return 0
  # the upgrade run itself, not unattended-upgrade-shutdown (always running)
  pgrep -f '^/usr/bin/python3 /usr/bin/[u]nattended-upgrade( |$)' >/dev/null && return 0
  pgrep -x 'apt-get|apt|dpkg' >/dev/null && return 0
  pgrep -f '[h]arvest-incidents\.py' >/dev/null && return 0
  return 1
}

i=0
while busy; do
  i=$((i + 1))
  if [ "$i" -gt "$WAIT_ROUNDS" ]; then
    logger -p user.err -t "$TAG" "still busy after $((WAIT_ROUNDS * 5)) minutes; no reboot this week"
    exit 1
  fi
  sleep 300
done

# --plain: no '●' before a failed unit, so the first field is always the unit name
runners=$(systemctl list-units --plain --type=service --all --no-legend 'actions.runner.*' | awk '{print $1}')
if [ -n "$runners" ]; then
  # shellcheck disable=SC2086  # one unit name per word
  systemctl stop $runners
  if pgrep -f '[R]unner\.Worker' >/dev/null; then
    # A job started in the moment before the stop: give the agents back.
    # shellcheck disable=SC2086
    systemctl start $runners
    logger -p user.err -t "$TAG" "a job started while stopping the runner agents; no reboot this week"
    exit 1
  fi
fi

logger -t "$TAG" "rebooting for: $(tr '\n' ' ' </var/run/reboot-required.pkgs 2>/dev/null)"
if ! /sbin/shutdown -r now "MorphoCloud weekly reboot for security updates"; then
  # shellcheck disable=SC2086
  [ -n "$runners" ] && systemctl start $runners
  logger -p user.err -t "$TAG" "shutdown failed; runner agents started again"
  exit 1
fi
