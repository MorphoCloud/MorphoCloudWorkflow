"""patch-check.py and the reader's `patch` form (SERVER_UPDATES.md)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pc = load("patch_check", "patch-check.py")
reader = load("mc_journal_read_patch", "mc-journal-read.py")

GOOD = {
    "uu_last": "ok",
    "uu_last_at": "2026-12-22 06:30:01",
    "uu_enabled": "1",
    "lists_enabled": "1",
    "timers": "active,active",
    "lists_age_h": "3",
    "security": "0",
    "security_names": "",
    "dpkg_audit": "0",
    "reboot_required": "no",
    "reboot_age_h": "",
    "reboot_pkgs": "",
    "reboot_cron": "yes",
    "kernel": "7.0.0-44-generic",
    "uptime_h": "50",
}

UU_LOG_OK = """2026-12-20 06:23:43,295 INFO Starting unattended upgrades script
2026-12-20 06:23:43,295 INFO Allowed origins are: o=Ubuntu,a=noble-security
2026-12-20 06:27:41,817 INFO All upgrades installed
"""
UU_LOG_FAILED = """2026-12-20 06:23:43,295 INFO Starting unattended upgrades script
2026-12-20 06:34:23,367 ERROR Installing the upgrades failed!
2026-12-20 06:34:23,371 ERROR error message: installArchives() failed
"""
UU_LOG_BUSY = """2026-12-22 18:04:13,699 INFO Starting unattended upgrades script
2026-12-22 18:04:17,190 ERROR Lock file is already taken, exiting
"""


def test_a_good_host_has_no_problem():
    assert pc.problems(GOOD, []) == []


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"uu_enabled": "0"}, "turned off"),
        ({"timers": "inactive,active"}, "timers"),
        ({"uu_last": "error"}, "failed"),
        ({"uu_last": "none"}, "has no run"),
        ({"uu_last": "unreadable-PermissionError"}, "cannot be read"),
        ({"lists_age_h": "840"}, "840 h old"),
        ({"lists_age_h": ""}, "no record"),
        ({"dpkg_audit": "3"}, "half-installed"),
        ({"dpkg_audit": ""}, "did not answer"),
        ({"security": ""}, "did not answer"),
        ({"reboot_cron": "no"}, "no weekly reboot cron"),
        (
            {
                "reboot_required": "yes",
                "reboot_age_h": "200",
                "reboot_pkgs": "linux-image-x",
            },
            "8 days",
        ),
    ],
)
def test_each_problem_is_reported(change, words):
    out = pc.problems({**GOOD, **change}, [])
    assert len(out) == 1
    assert words in out[0]


def test_a_reboot_needed_for_less_than_a_week_is_not_a_problem():
    assert (
        pc.problems({**GOOD, "reboot_required": "yes", "reboot_age_h": "100"}, []) == []
    )


def test_security_updates_are_a_problem_only_when_still_pending_a_day_later():
    today = {**GOOD, "security": "2", "security_names": "curl,openssl"}
    assert (
        pc.problems(today, []) == []
    )  # new since yesterday: the next run installs them
    assert pc.problems(today, ["zlib1g"]) == []  # yesterday's were installed
    out = pc.problems(today, ["openssl"])
    assert len(out) == 1
    assert "openssl" in out[0]
    assert "curl" not in out[0]


def test_parse_needs_the_end_line():
    text = "".join(f"{k}={v}\n" for k, v in GOOD.items())
    assert pc.parse(text + "##PATCH ok\n") == GOOD
    assert pc.parse(text) is None  # cut short
    assert pc.parse("mc-journal-read: refused: ...") is None


def test_hosts_from():
    assert pc.hosts_from("runner-1=local, join=mcjournal@10.0.16.245") == [
        ("runner-1", "local"),
        ("join", "mcjournal@10.0.16.245"),
    ]
    with pytest.raises(SystemExit):
        pc.hosts_from("join")


@pytest.mark.parametrize(
    ("log", "want"),
    [
        (UU_LOG_OK, ("ok", "2026-12-20 06:23:43")),
        (UU_LOG_FAILED, ("error", "2026-12-20 06:23:43")),
        (
            UU_LOG_OK + UU_LOG_BUSY,
            ("ok", "2026-12-20 06:23:43"),
        ),  # a busy run says nothing
        (UU_LOG_FAILED + UU_LOG_BUSY, ("error", "2026-12-20 06:23:43")),
        (UU_LOG_BUSY, ("none", "")),
        ("", ("none", "")),
    ],
)
def test_last_unattended_upgrade_run(log, want):
    assert reader.uu_last_run(log) == want


def test_security_pending_reads_the_pocket():
    apt = """Listing...
curl/noble-updates,noble-security 8.5.0-2ubuntu10.7 amd64 [upgradable from: 8.5.0-2ubuntu10.6]
snapd/noble-updates 2.68 amd64 [upgradable from: 2.67]
libssl3t64/noble-security 3.0.13-0ubuntu3.6 amd64 [upgradable from: 3.0.13-0ubuntu3.5]
"""
    assert reader.security_pending(apt) == ["curl", "libssl3t64"]


def test_the_patch_form_writes_whole_lines_and_the_end(tmp_path, monkeypatch):
    (tmp_path / "uu.log").write_text(UU_LOG_FAILED)
    (tmp_path / "stamp").write_text("")
    os.utime(tmp_path / "stamp", (1000.0, 1000.0))
    monkeypatch.setattr(reader, "UU_LOG", tmp_path / "uu.log")
    monkeypatch.setattr(reader, "UPDATE_STAMP", tmp_path / "stamp")
    monkeypatch.setattr(reader, "REBOOT_FILE", tmp_path / "none")
    monkeypatch.setattr(reader, "REBOOT_CRON", tmp_path / "cron")
    monkeypatch.setattr(reader, "PCI_DEVICES", tmp_path / "no-pci")
    answers = {
        "apt-config": (
            0,
            'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n',
        ),
        "systemctl": (0, "active\nactive\n"),
        "apt": (0, "Listing...\ncurl/noble-security 1 amd64 [upgradable from: 0]\n"),
        "dpkg": (0, ""),
        "dpkg-query": (0, "ii  nvidia-linux-grid-535\n"),
    }
    monkeypatch.setattr(reader, "_cmd", lambda args: answers[args[0]])
    out = io.StringIO()
    assert reader.patch_status(out, now=1000.0 + 5 * 3600) == 0
    st = pc.parse(out.getvalue())
    assert st["uu_last"] == "error"
    assert st["lists_age_h"] == "5"
    assert st["security"] == "1"
    assert st["security_names"] == "curl"
    assert st["reboot_required"] == "no"
    assert st["reboot_cron"] == "no"
    assert pc.problems(st, ["curl"]) == [
        "the last automatic update run failed (started 2026-12-20 06:23:43 UTC)",
        "1 security update(s) still not installed a day later: curl",
        "NVIDIA software is installed on a server without a GPU (nvidia-linux-grid-535):"
        " remove it with scripts/remove-nvidia-software.sh",
        "no weekly reboot cron (/etc/cron.d/morphocloud-reboot)",
    ]


def test_the_reader_answers_patch_through_ssh(monkeypatch):
    called = []
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "patch")
    monkeypatch.setattr(reader, "patch_status", lambda _out: called.append(1) or 0)
    assert reader.main() == 0
    assert called == [1]


def test_one_email_for_all_problems_and_a_monday_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "HOME", tmp_path)
    monkeypatch.setattr(pc, "STATE", tmp_path / "state.json")
    sent = []
    monkeypatch.setattr(pc, "email", lambda s, b: sent.append((s, b)) or True)
    answers = {
        "a": ({**GOOD}, ""),
        "b": ({**GOOD, "uu_last": "error"}, ""),
        "c": (None, "TimeoutExpired"),
    }
    monkeypatch.setattr(pc, "ask", lambda t: answers[t])
    hosts = [("runner-1", "a"), ("join", "b"), ("portal", "c")]
    tuesday = 1766448000.0  # 2025-12-23 00:00 UTC, a Tuesday
    assert pc.run(hosts, weekly=False, now=tuesday) == 1
    assert len(sent) == 1
    assert "2 problem(s) on join, portal" in sent[0][0]
    assert "could not read its update state (TimeoutExpired)" in sent[0][1]
    sent.clear()
    answers.update({"b": ({**GOOD}, ""), "c": ({**GOOD}, "")})
    assert pc.run(hosts, weekly=False, now=tuesday) == 0  # quiet on a good Tuesday
    assert sent == []
    assert pc.run(hosts, weekly=False, now=tuesday - 86400) == 0  # Monday: the summary
    assert len(sent) == 1
    assert sent[0][0] == "Server updates: all 3 servers current"


def test_the_crontab_runs_the_check_daily():
    extra = (SCRIPTS / "instances-runner.crontab.extra").read_text()
    line = [ln for ln in extra.splitlines() if "patch-check.py" in ln]
    assert len(line) == 1
    assert line[0].split()[2:5] == ["*", "*", "*"]
    assert "MC_PATCH_HOSTS=" in line[0]
    assert "morphodepot=" in line[0]


def test_a_reboot_is_overdue_from_the_first_day_it_was_seen(tmp_path, monkeypatch):
    """dpkg rewrites /var/run/reboot-required for each package that asks, so the
    file's age can restart; the check counts from the first day it saw it."""
    monkeypatch.setattr(pc, "HOME", tmp_path)
    monkeypatch.setattr(pc, "STATE", tmp_path / "state.json")
    sent = []
    monkeypatch.setattr(pc, "email", lambda s, b: sent.append((s, b)) or True)
    st = {
        **GOOD,
        "reboot_required": "yes",
        "reboot_age_h": "2",
        "reboot_pkgs": "linux-image-x",
    }
    monkeypatch.setattr(pc, "ask", lambda _t: (dict(st), ""))
    tuesday = 1766448000.0
    assert pc.run([("join", "b")], weekly=False, now=tuesday) == 0
    assert (
        pc.run([("join", "b")], weekly=False, now=tuesday + 8 * 86400) == 1
    )  # the file still says 2 h
    assert "a reboot has been needed for 8 days" in sent[-1][1]


def test_the_state_of_an_unreachable_host_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "HOME", tmp_path)
    monkeypatch.setattr(pc, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(pc, "email", lambda _s, _b: True)
    answers = {
        "b": (
            {
                **GOOD,
                "security": "1",
                "security_names": "curl",
                "reboot_required": "yes",
                "reboot_age_h": "1",
            },
            "",
        )
    }
    monkeypatch.setattr(pc, "ask", lambda t: answers[t])
    pc.run([("join", "b")], weekly=False, now=1766448000.0)
    answers["b"] = (None, "TimeoutExpired")
    pc.run([("join", "b")], weekly=False, now=1766448000.0 + 86400)
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["pending"] == {"join": ["curl"]}
    assert "join" in saved["reboot_since"]


def test_nvidia_software_on_a_server_without_a_gpu_is_a_problem():
    st = {
        **GOOD,
        "nvidia_gpus": "0",
        "nvidia_pkgs": "nvidia-linux-grid-535,nvidia-docker2",
    }
    out = pc.problems(st, [])
    assert len(out) == 1
    assert "nvidia-linux-grid-535, nvidia-docker2" in out[0]
    assert "remove-nvidia-software.sh" in out[0]


def test_nvidia_software_on_a_server_with_a_gpu_is_not_a_problem():
    assert (
        pc.problems(
            {**GOOD, "nvidia_gpus": "1", "nvidia_pkgs": "nvidia-linux-grid-535"}, []
        )
        == []
    )
    assert pc.problems({**GOOD, "nvidia_gpus": "0", "nvidia_pkgs": ""}, []) == []


def test_nvidia_packages_reads_installed_ones_only():
    dpkg = """ii  accountsservice
ii  nvidia-linux-grid-535
rc  nvidia-docker2
ii  linux-firmware-nvidia-graphics
ii  libnvidia-container1:amd64
"""
    assert reader.nvidia_packages(dpkg) == [
        "nvidia-linux-grid-535",
        "libnvidia-container1:amd64",
    ]


def test_nvidia_gpus_counts_the_vendor(tmp_path):
    vendors = ["0x1af4", "0x10de", "0x8086", "0x10de"]
    for i, vendor in enumerate(vendors):
        (tmp_path / f"0000:00:0{i}.0").mkdir()
        (tmp_path / f"0000:00:0{i}.0" / "vendor").write_text(vendor + "\n")
    assert reader.nvidia_gpus(tmp_path) == vendors.count("0x10de")


def test_an_unanswered_package_list_is_reported_not_read_as_clean():
    out = pc.problems({**GOOD, "nvidia_gpus": "0", "nvidia_pkgs": "unknown"}, [])
    assert len(out) == 1
    assert "dpkg-query did not answer" in out[0]
