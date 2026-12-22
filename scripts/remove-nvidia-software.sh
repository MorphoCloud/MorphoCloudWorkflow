#!/usr/bin/env bash
# Remove NVIDIA driver and GPU-container software from a MorphoCloud server VM
# that has no GPU (SERVER_UPDATES.md, "No GPU software on the servers").
# RUN FROM THE MAINTAINER'S MACHINE (this MWF checkout).
#
# JS2's Featured Ubuntu image and the Exosphere image carry the GRID driver
# (a DKMS module rebuilt for every new kernel) and Docker's GPU add-on. On a CPU
# VM they do nothing, and a failed module build stops every security update
# (join, 2026-07-18 to 2026-12-22). patch-check.py reports a server that has
# them; this script removes them. On the target host it:
#   - refuses when the host has an NVIDIA PCI device (it has a GPU);
#   - on a runner, refuses while a GitHub Actions job runs;
#   - purges the packages, refusing if apt would remove anything else (on
#     mc-portal, linux-firmware-nvidia-graphics is kept: removing it takes the
#     kernel meta-packages, and so kernel updates, with it);
#   - moves the GRID installer's unit files (no package owns them) to
#     /root/nvidia-leftovers-bak-<date>/ and drops Docker's `nvidia` runtime;
#   - restarts Docker (containers with a restart policy come back).
# No reboot: the module is never loaded on a host without a GPU.
#
# Usage: remove-nvidia-software.sh <admin user@host>
# Environment: MWF_SSH_JUMP=<user@host> to reach the host through a jump host.
set -euo pipefail
[[ $# -eq 1 ]] || { sed -n '2,22p' "$0"; exit 2; }
SSH=(ssh -o BatchMode=yes)
[[ -n ${MWF_SSH_JUMP:-} ]] && SSH+=(-J "$MWF_SSH_JUMP")

"${SSH[@]}" "$1" 'bash -s' <<'EOF'
set -u
PKG_RE='^(nvidia-linux-grid|nvidia-driver|nvidia-dkms|nvidia-docker2|nvidia-container-toolkit|libnvidia-container)'
if grep -qx 0x10de /sys/bus/pci/devices/*/vendor 2>/dev/null; then
  echo "$(hostname) has an NVIDIA device: not removing anything"; exit 3
fi
if systemctl list-units --plain --no-legend 'actions.runner.*' | grep -q . && pgrep -f '[R]unner\.Worker' >/dev/null; then
  echo "a job is running on $(hostname): try again later"; exit 3
fi
pkgs=$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' | awk -v re="$PKG_RE" '$1 == "ii" && $2 ~ re {print $2}' | tr '\n' ' ')
B=/root/nvidia-leftovers-bak-$(date -u +%F)
sudo -n mkdir -p "$B"
if [ -n "$pkgs" ]; then
  # </dev/null on every command that may read stdin: the script itself arrives
  # on bash's stdin, and apt or dpkg would otherwise eat the rest of it.
  extra=$(sudo -n apt-get -s purge $pkgs 2>&1 </dev/null | awk '/^(Purg|Remv)/ {print $2}' | grep -vE "$PKG_RE" || true)
  [ -z "$extra" ] || { echo "apt would also remove: $extra -- nothing done"; exit 4; }
  [ -f /etc/docker/daemon.json ] && sudo -n cp -p /etc/docker/daemon.json "$B/daemon.json"
  sudo -n DEBIAN_FRONTEND=noninteractive apt-get -y -q purge $pkgs >/tmp/nvidia-purge.log 2>&1 </dev/null \
    || { echo "purge failed: /tmp/nvidia-purge.log"; exit 1; }
fi
for u in $(systemctl list-unit-files --no-legend 'nvidia*' | awk '{print $1}'); do
  p=$(systemctl show "$u" -p FragmentPath --value)
  if [ -n "$p" ] && [ -f "$p" ] && ! dpkg -S "$p" >/dev/null 2>&1; then
    sudo -n systemctl disable --now "$u" >/dev/null 2>&1 </dev/null || true
    sudo -n mv "$p" "$B/"
  fi
done
for d in /etc/systemd/system/nvidia-*.service.d /usr/lib/systemd/system/nvidia-*.service.d; do
  [ -d "$d" ] && sudo -n mv "$d" "$B/"
done
sudo -n systemctl daemon-reload
sudo -n systemctl reset-failed
if [ -f /etc/docker/daemon.json ]; then
  # -c, not a heredoc: stdin stays /dev/null (see above). default-runtime
  # "nvidia" goes too, or Docker would not start.
  sudo -n python3 -c '
import json
p = "/etc/docker/daemon.json"
d = json.load(open(p))
r = d.get("runtimes", {})
r.pop("nvidia", None)
if d.get("default-runtime") == "nvidia":
    d.pop("default-runtime")
if not r:
    d.pop("runtimes", None)
open(p, "w").write(json.dumps(d, indent=4) + "\n")
' </dev/null
fi
if systemctl is-active --quiet docker; then
  sudo -n systemctl restart docker </dev/null
  sleep 5
fi
echo "$(hostname): removed [${pkgs:-nothing}]; left: [$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' | awk -v re="$PKG_RE" '$1 == "ii" && $2 ~ re {print $2}' | tr '\n' ' ')]; dkms: [$(dkms status 2>/dev/null | tr '\n' ' ')]; failed units: [$(systemctl --failed --no-legend --plain | awk '{print $1}' | grep -i nvidia | tr '\n' ' ')]; docker: $(systemctl is-active docker 2>/dev/null)"
EOF
