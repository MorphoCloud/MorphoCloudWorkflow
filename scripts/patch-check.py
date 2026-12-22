#!/usr/bin/env python3
"""Daily check that every MorphoCloud server VM installs its security updates
(SERVER_UPDATES.md). Runs on the acquire runner (runner-1) from its crontab,
never inside a workflow.

Each host answers the read-only `patch` request of mc-journal-read.py: through
the `mcjournal` account's forced command over SSH, or, for `local`, by running
the reader beside this script. The answer is judged here (problems()); every
problem on every host goes into one email to the admins through
admin-alert.yml, every day while it lasts. On Mondays (or with --weekly) a
summary of all hosts is emailed even when nothing is wrong, so a check that
stopped running shows as a missing Monday email rather than as silence.

Hosts: MC_PATCH_HOSTS, `name=target` pairs separated by commas, target
`local` or `user@address`. State (the security updates each host had pending
at the previous run): ~/patch-check/state.json. Log: stdout (the crontab
appends it to ~/patch-check/patch-check.log).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home() / "patch-check"
STATE = HOME / "state.json"
MAIL_FAILURES = HOME / "mail-failures.log"
READER = Path(__file__).resolve().parent / "mc-journal-read.py"
INSTANCES = os.environ.get("MORPHOCLOUD_DISPATCH_REPO", "MorphoCloud/Instances")
TOKEN_FILE = Path(
    os.environ.get(
        "MORPHOCLOUD_DISPATCH_TOKEN_FILE", "~/.config/morphocloud/dispatch.pat"
    )
).expanduser()
SSH_TIMEOUT = 180
LISTS_MAX_H = 48  # the package lists are downloaded daily
REBOOT_MAX_H = 8 * 24  # the reboot runs weekly
MONDAY = 0


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}", flush=True)  # noqa: T201


def hosts_from(spec: str) -> list[tuple[str, str]]:
    out = []
    for item in spec.split(","):
        name, sep, target = item.strip().partition("=")
        if not sep or not name or not target:
            msg = f"MC_PATCH_HOSTS: expected name=target, got {item!r}"
            raise SystemExit(msg)
        out.append((name, target))
    return out


def parse(text: str) -> dict[str, str] | None:
    """The reader's `key=value` lines, or None when the answer is not whole."""
    lines = text.strip().splitlines()
    if not lines or lines[-1] != "##PATCH ok":
        return None
    st = {}
    for ln in lines[:-1]:
        k, sep, v = ln.partition("=")
        if not sep:
            return None
        st[k] = v
    return st


def _int(v: str | None) -> int | None:
    try:
        return int(v or "")
    except ValueError:
        return None


def problems(st: dict[str, str], prev_pending: list[str]) -> list[str]:  # noqa: PLR0912 — one branch per problem
    """What is wrong on one host, in plain words; [] when nothing is."""
    out = []
    if st.get("uu_enabled") != "1" or st.get("lists_enabled") != "1":
        out.append("automatic updates are turned off (APT::Periodic)")
    if st.get("timers") != "active,active":
        out.append(f"the daily apt timers are not both active ({st.get('timers')})")
    last = st.get("uu_last", "")
    if last == "error":
        out.append(
            f"the last automatic update run failed (started {st.get('uu_last_at')} UTC)"
        )
    elif last == "none":
        out.append("the unattended-upgrades log has no run")
    elif last != "ok":
        out.append(f"the unattended-upgrades log cannot be read ({last})")
    age = _int(st.get("lists_age_h"))
    if age is None:
        out.append("no record of a successful package-list download")
    elif age > LISTS_MAX_H:
        out.append(
            f"the package lists are {age} h old (the daily download is not working)"
        )
    audit = _int(st.get("dpkg_audit"))
    if audit is None:
        out.append("dpkg --audit did not answer")
    elif audit:
        out.append("dpkg reports packages left half-installed (dpkg --audit)")
    pending = [n for n in st.get("security_names", "").split(",") if n]
    if st.get("security", "") == "":
        out.append("apt list --upgradable did not answer")
    else:
        stuck = sorted(set(pending) & set(prev_pending))
        if stuck:
            out.append(
                f"{len(stuck)} security update(s) still not installed a day later: {', '.join(stuck[:10])}"
            )
    if st.get("nvidia_pkgs") == "unknown":
        out.append(
            "dpkg-query did not answer (cannot tell whether NVIDIA software is installed)"
        )
    elif st.get("nvidia_gpus") == "0" and st.get("nvidia_pkgs"):
        out.append(
            "NVIDIA software is installed on a server without a GPU "
            f"({st['nvidia_pkgs'].replace(',', ', ')}): remove it with scripts/remove-nvidia-software.sh"
        )
    if st.get("reboot_cron") != "yes":
        out.append("no weekly reboot cron (/etc/cron.d/morphocloud-reboot)")
    reboot_age = _int(st.get("reboot_age_h"))
    if (
        st.get("reboot_required") == "yes"
        and reboot_age is not None
        and reboot_age > REBOOT_MAX_H
    ):
        out.append(
            f"a reboot has been needed for {reboot_age // 24} days (the weekly reboot did not happen;"
            f" for: {st.get('reboot_pkgs') or 'unknown'})"
        )
    return out


def ask(target: str) -> tuple[dict[str, str] | None, str]:
    """(state, "") or (None, why)."""
    if target == "local":
        cmd = [sys.executable, str(READER)]
        env = {**os.environ, "SSH_ORIGINAL_COMMAND": "patch"}
    else:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", target, "patch"]
        env = None
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=SSH_TIMEOUT,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, type(e).__name__
    st = parse(r.stdout)
    if st is None:
        return (
            None,
            f"exit {r.returncode}: {(r.stderr.strip() or r.stdout.strip())[-200:]}",
        )
    return st, ""


def email(subject: str, body: str) -> bool:
    """One email to the admins through admin-alert.yml (the runner cannot send
    mail). A failure is logged in ~/patch-check/mail-failures.log."""
    try:
        token = TOKEN_FILE.read_text().strip()
        r = subprocess.run(
            [
                "gh",
                "workflow",
                "run",
                "admin-alert.yml",
                "-R",
                INSTANCES,
                "--ref",
                "main",
                "-f",
                f"subject={subject}",
                "-f",
                f"body={body}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "GH_TOKEN": token},
        )
        result = "ok" if r.returncode == 0 else f"FAILED {r.stderr.strip()[-200:]}"
        # The uniform runner-side line (scripts/check-dispatch-logging.py).
        log(
            f"DISPATCH admin-alert.yml repo={INSTANCES} issue=- by=patch-check.py result={result}"
        )
        if r.returncode == 0:
            return True
        why = r.stderr.strip()[-300:]
    except Exception as e:
        why = f"{type(e).__name__}: {e}"
    HOME.mkdir(parents=True, exist_ok=True)
    with MAIL_FAILURES.open("a") as f:
        f.write(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {subject}: {why}\n"
        )
    return False


def summary_line(name: str, st: dict[str, str] | None) -> str:
    if st is None:
        return f"{name}: no answer"
    reboot = (
        f"reboot needed ({st.get('reboot_age_h')} h)"
        if st.get("reboot_required") == "yes"
        else "no reboot needed"
    )
    return (
        f"{name}: kernel {st.get('kernel')}, up {(_int(st.get('uptime_h')) or 0) // 24} days, "
        f"{st.get('security')} security update(s) pending, last update run {st.get('uu_last')} "
        f"({st.get('uu_last_at')} UTC), lists {st.get('lists_age_h')} h old, {reboot}"
    )


def run(hosts: list[tuple[str, str]], weekly: bool, now: float | None = None) -> int:
    now = time.time() if now is None else now
    try:
        saved = json.loads(STATE.read_text())
    except (OSError, ValueError):
        saved = {}
    prev = saved.get("pending", {})
    prev_since = saved.get("reboot_since", {})
    found: dict[str, list[str]] = {}
    states: dict[str, dict[str, str] | None] = {}
    pending_now: dict[str, list[str]] = {}
    since_now: dict[str, float] = {}
    for name, target in hosts:
        st, why = ask(target)
        states[name] = st
        if st is None:
            found[name] = [f"could not read its update state ({why})"]
            pending_now[name] = prev.get(name, [])
            if name in prev_since:
                since_now[name] = prev_since[name]
            continue
        pending_now[name] = [n for n in st.get("security_names", "").split(",") if n]
        if st.get("reboot_required") == "yes":
            # dpkg rewrites /var/run/reboot-required for every package that asks,
            # so its age can restart: count from the earliest sign instead.
            since = prev_since.get(name, now)
            age = _int(st.get("reboot_age_h"))
            if age is not None:
                since = min(since, now - age * 3600)
            since_now[name] = since
            st["reboot_age_h"] = str(int((now - since) // 3600))
        p = problems(st, prev.get(name, []))
        if p:
            found[name] = p
        log(f"{name}: {'; '.join(p) if p else 'ok'}")
    HOME.mkdir(parents=True, exist_ok=True)
    STATE.write_text(
        json.dumps(
            {"pending": pending_now, "reboot_since": since_now},
            indent=1,
            sort_keys=True,
        )
    )
    table = "\n".join(summary_line(n, states[n]) for n, _ in hosts)
    if found:
        body = "\n\n".join(
            f"{n}:\n" + "\n".join(f"  - {p}" for p in ps) for n, ps in found.items()
        )
        body += (
            "\n\nEvery server:\n"
            + table
            + "\n\nThis email repeats daily while a problem lasts. "
            "What to do for each problem: SERVER_UPDATES.md in MorphoCloudWorkflow."
        )
        email(
            f"Server updates: {sum(map(len, found.values()))} problem(s) on {', '.join(found)}",
            body,
        )
    elif weekly or time.gmtime(now).tm_wday == MONDAY:
        email(
            f"Server updates: all {len(hosts)} servers current",
            "Weekly summary (SERVER_UPDATES.md); a missing Monday email means the check stopped running.\n\n"
            + table,
        )
    return 1 if found else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--weekly",
        action="store_true",
        help="email the summary even when it is not Monday",
    )
    args = ap.parse_args()
    spec = os.environ.get("MC_PATCH_HOSTS", "")
    if not spec:
        msg = "MC_PATCH_HOSTS is not set"
        raise SystemExit(msg)
    return run(hosts_from(spec), args.weekly)


if __name__ == "__main__":
    raise SystemExit(main())
