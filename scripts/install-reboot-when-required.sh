#!/usr/bin/env bash
# Install the weekly reboot-when-required on one MorphoCloud server VM
# (SERVER_UPDATES.md). RUN FROM THE MAINTAINER'S MACHINE (this MWF checkout).
#
# On the target host it:
#   - installs scripts/mc-reboot-when-required.sh as root-owned
#     /usr/local/sbin/mc-reboot-when-required;
#   - writes /etc/cron.d/morphocloud-reboot: Sundays at <HH:MM> UTC, as root;
#   - removes /etc/cron.d/monthly-reboot if present (the join VM's old line had
#     no user field, so cron ignored it: "bad username");
#   - waits for cron to re-read /etc/cron.d and fails if cron logged an error
#     for the new file.
#
# Usage:
#   install-reboot-when-required.sh <admin user@host> <HH:MM>
#   e.g. install-reboot-when-required.sh exouser@149.165.151.191 04:15
#   the portal (reached through the runner):
#        MWF_SSH_JUMP=exouser@149.165.152.104 install-reboot-when-required.sh ubuntu@149.165.170.226 04:30
# Times in use (SERVER_UPDATES.md): join 04:15, MorphoDepot 04:15,
# mc-portal 04:30, runner-2 04:45, runner-1 05:30 (Sundays, UTC).
set -euo pipefail

[[ $# -eq 2 ]] || { sed -n '2,20p' "$0"; exit 2; }
HOST=$1
WHEN=$2
[[ $WHEN =~ ^([01][0-9]|2[0-3]):([0-5][0-9])$ ]] || { echo "HH:MM, 24 h UTC: $WHEN" >&2; exit 2; }
HH=$((10#${BASH_REMATCH[1]}))
MM=$((10#${BASH_REMATCH[2]}))
HERE=$(cd "$(dirname "$0")" && pwd)
SSH=(ssh -o BatchMode=yes)
[[ -n ${MWF_SSH_JUMP:-} ]] && SSH+=(-J "$MWF_SSH_JUMP")

"${SSH[@]}" "$HOST" "cat > /tmp/mc-reboot-when-required" <"$HERE/mc-reboot-when-required.sh"
"${SSH[@]}" "$HOST" "bash -s" <<EOF
set -euo pipefail
sudo -n install -o root -g root -m 755 /tmp/mc-reboot-when-required /usr/local/sbin/mc-reboot-when-required
rm -f /tmp/mc-reboot-when-required
printf '%s\n' \
  '# SERVER_UPDATES.md (MorphoCloudWorkflow): weekly reboot, only when an update asked for one.' \
  'SHELL=/bin/sh' \
  'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
  '$MM $HH * * 0 root /usr/local/sbin/mc-reboot-when-required' \
  | sudo -n tee /etc/cron.d/morphocloud-reboot >/dev/null
sudo -n chmod 644 /etc/cron.d/morphocloud-reboot
sudo -n rm -f /etc/cron.d/monthly-reboot
since=\$(date -u '+%Y-%m-%d %H:%M:%S')
sleep 70  # cron re-reads /etc/cron.d once a minute
# sudo: the admin account may not read the journal; a read that fails fails the install
cronlog=\$(sudo -n journalctl -u cron --since "\$since" --no-pager -o cat) || { echo "cannot read cron's journal" >&2; exit 1; }
if printf '%s\n' "\$cronlog" | grep -i 'morphocloud-reboot' | grep -iE 'error|bad'; then
  echo "cron refused /etc/cron.d/morphocloud-reboot" >&2
  exit 1
fi
echo "INSTALLED \$(hostname): \$(grep -v '^#' /etc/cron.d/morphocloud-reboot | tail -1)"
EOF
