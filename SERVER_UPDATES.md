# Security updates on the server VMs

Asked for by the maintainer on 2026-12-22: "make sure all critical security
updates are applied and going to be checked and applied regularly", and fix the
join VM's monthly reboot.

This covers the five server VMs, not member instances (those are covered by
STORAGE_REDESIGN_PLAN.md decisions 18 and 19 and the monthly image bake):

| Name here   | VM (BIO180006)                 | Address the runner uses | Weekly reboot (Sunday, UTC) |
| ----------- | ------------------------------ | ----------------------- | --------------------------- |
| runner-1    | morphocloud-instances-runner   | local                   | 05:30                       |
| runner-2    | morphocloud-instances-runner-2 | 10.0.16.66              | 04:45                       |
| join        | morphocloud-org-server         | 10.0.16.245             | 04:15                       |
| mc-portal   | mc-portal                      | 10.0.16.108             | 04:30                       |
| morphodepot | morphoDepot-server             | 10.0.16.161             | 04:15                       |

## What was wrong (checked 2026-12-20 and 2026-12-22)

- **join**: every automatic update run failed from 2026-07-18 to 2026-12-22 (155
  runs). A leftover NVIDIA GRID driver (`nvidia-linux-grid-535`; the VM has no
  GPU) failed to build its module for kernel 7.0, dpkg stopped, and
  unattended-upgrades rolled the whole batch back each day. 239 security updates
  were waiting (openssl, nginx, sudo, curl, Python, ...). Its
  `/etc/cron.d/monthly-reboot` had no user field, so cron ignored the file ("bad
  username") and the VM had not rebooted in 32 weeks.
- **morphodepot**: the daily package-list download hung on 2026-11-15 and held
  the apt lock for five weeks, so nothing was downloaded or installed.
- **mc-portal, runner-1, runner-2**: updates installed, but no reboot had loaded
  the new kernel and libc.
- Nothing told anyone: unattended-upgrades fails silently.

Fixed by hand on 2026-12-22: the GRID driver was removed from join, every VM was
brought to zero pending security updates, and each was rebooted (the runners
only with no job running, their agents stopped first).

## The rules from now on

1. **Updates install daily on each VM**, as they already did when nothing was
   broken: Ubuntu's `unattended-upgrades`, security pockets only (its default
   configuration; unchanged here).
2. **A weekly reboot, only when an update asked for one**
   (`/var/run/reboot-required`): `/usr/local/sbin/mc-reboot-when-required` (from
   `scripts/mc-reboot-when-required.sh`), run by root from
   `/etc/cron.d/morphocloud-reboot` on Sunday at the host's time above. It waits
   (at most 2 hours) while a GitHub Actions job, an apt or dpkg run, or the
   incident harvester is running; on a runner it then stops the runner agents
   and reboots (they start again at boot). The two runners reboot 45 minutes
   apart, so one always takes jobs. Members are signed out of the portal when
   mc-portal reboots; open desktops are not affected (the portal only hands out
   the desktop token). This replaces join's monthly reboot.
3. **A daily check, from runner-1 at 08:10 UTC** (`scripts/patch-check.py`,
   after the hosts' own update runs at about 06:00–07:00). Each VM answers the
   read-only `patch` request of `mc-journal-read.py` through the existing
   `mcjournal` account (a forced command: it can run nothing else); morphodepot
   gets that account for this. One email to the admins (through
   `admin-alert.yml`) lists every problem on every VM, every day while one
   lasts:

   | Problem                                                          | What to do                                                                                                                                                                                                                                                                                              |
   | ---------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
   | the last automatic update run failed                             | `/var/log/unattended-upgrades/unattended-upgrades-dpkg.log` names the package; fix it, then `sudo unattended-upgrade -v`                                                                                                                                                                                |
   | the package lists are N h old (more than 48)                     | `systemctl status apt-daily.service`; a hung run: `sudo systemctl stop apt-daily.service`, then `sudo apt-get update`                                                                                                                                                                                   |
   | security update(s) still not installed a day later               | `sudo unattended-upgrade -v` and read why it skips them. A held package (`apt-mark showhold`; join and MorphoDepot hold network-manager from the image) is reported every day while it has a security update: unhold or remove it, because a security fix that never installs is what this check is for |
   | dpkg reports packages left half-installed                        | `sudo dpkg --configure -a`                                                                                                                                                                                                                                                                              |
   | a reboot has been needed for more than 8 days                    | the weekly reboot did not run or gave up: `journalctl -t mc-reboot` (counted from the first day the check saw it: dpkg rewrites `/var/run/reboot-required` for each package that asks)                                                                                                                  |
   | automatic updates are turned off / the apt timers are not active | someone changed `/etc/apt/apt.conf.d/20auto-upgrades` or the timers; put them back                                                                                                                                                                                                                      |
   | no weekly reboot cron                                            | `scripts/install-reboot-when-required.sh` for that host                                                                                                                                                                                                                                                 |
   | NVIDIA software is installed on a server without a GPU           | `scripts/remove-nvidia-software.sh <admin user@host>` (below, "No GPU software on the servers")                                                                                                                                                                                                         |
   | could not read its update state                                  | the VM is down, or its `mcjournal` account is gone (`scripts/install-journal-reader.sh`)                                                                                                                                                                                                                |

   Every **Monday** a summary of all five VMs is emailed even when nothing is
   wrong: a missing Monday email means the check itself stopped.

## No GPU software on the servers

None of these VMs has a GPU (runners and mc-portal are m3.small, join and
morphodepot m3.tiny), and none should (maintainer, 2026-12-22). JS2's Featured
Ubuntu image and the Exosphere image carry the NVIDIA GRID driver, whose DKMS
module is rebuilt for every new kernel, and Docker's GPU add-on
(`nvidia-container-toolkit`, `nvidia-docker2`). On a CPU VM they do nothing; the
module's failed build on kernel 7.0 is what stopped join's updates.

They were removed from all five on 2026-12-22 with
`scripts/remove-nvidia-software.sh`, which refuses on a host with an NVIDIA PCI
device, waits for no job on a runner, purges only those packages (on mc-portal
`linux-firmware-nvidia-graphics` stays: removing it takes the kernel
meta-packages with it), moves the GRID installer's unowned unit files
(`nvidia-gridd`, `nvidia-persistenced`, `nvidia-topologyd`) to
`/root/nvidia-leftovers-bak-<date>/`, drops Docker's `nvidia` runtime and
restarts Docker. A VM rebuilt from those images brings them back; the daily
check reports it (`nvidia_gpus`, `nvidia_pkgs` in the `patch` answer) and this
script removes them.

The `nvidia_gpus` and `nvidia_pkgs` fields exist only once the new
`mc-journal-read.py` is on the host (`/usr/local/lib/morphocloud/` on the four
other VMs, `~/mc-journal-read.py` on runner-1); a host with the old reader
answers without them and is not checked for this.

## The other actors

| Actor                                                 | What it does                            | Rule                                                                                                                                            |
| ----------------------------------------------------- | --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| A GitHub Actions job on a runner                      | runs up to hours (a /create)            | The reboot waits for it; after 2 hours it skips the week and logs at priority err; the check reports the overdue reboot.                        |
| The incident harvester (runner-1, every 5 min)        | commits to the incident store           | The reboot waits while it runs. The harvester reads each VM's journal; a VM rebooting at that moment gives one failed read, retried next cycle. |
| apt-daily / unattended-upgrades                       | runs ~06:00–07:00 UTC with random delay | The reboot (04:15–05:30, Sundays) waits while apt or dpkg runs.                                                                                 |
| The runner-1 crontab (once a minute pickup, dispatch) | runs on runner-1                        | Paused for the ~1 minute runner-1 is down; nothing is lost (each run reads the current state).                                                  |
| A member on the portal                                | signed in                               | Signed out by mc-portal's reboot (Sunday 04:30 UTC, only in a week with a kernel or libc update).                                               |

## Install (from this checkout, each step on its own)

```bash
# the weekly reboot, one host at a time
scripts/install-reboot-when-required.sh exouser@149.165.151.191 04:15   # join
scripts/install-reboot-when-required.sh exouser@149.165.152.240 04:15   # morphodepot
MWF_SSH_JUMP=exouser@149.165.152.104 scripts/install-reboot-when-required.sh ubuntu@149.165.170.226 04:30  # mc-portal
scripts/install-reboot-when-required.sh exouser@149.165.154.131 04:45   # runner-2
scripts/install-reboot-when-required.sh exouser@149.165.152.104 05:30   # runner-1

# the reader with the `patch` form: replace it on each host that has the
# mcjournal account (it only adds the `patch` form; the harvester's forms are
# unchanged) ...
for h in exouser@149.165.154.131 exouser@149.165.151.191; do
  scp scripts/mc-journal-read.py "$h:/tmp/" && ssh "$h" 'sudo install -o root -g root -m 755 /tmp/mc-journal-read.py /usr/local/lib/morphocloud/mc-journal-read.py'
done
# (mc-portal the same way, through MWF_SSH_JUMP's runner) ... and give
# morphodepot the account (no log files of ours to allow there):
scripts/install-journal-reader.sh exouser@149.165.152.240 exouser@149.165.152.104 10.0.16.161

# runner-1: patch-check.py and the reader beside the harvester, exouser in group
# adm (to read the unattended-upgrades log), and the crontab
scripts/restore-instances-dispatcher.sh
```

Then run the check once by hand with `--weekly` and confirm the email arrives.

## Not in this change

Ubuntu Pro (Livepatch would apply kernel fixes without a reboot); removing the
GNOME desktop and other image leftovers from the server VMs; member instances.
