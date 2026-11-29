"""The incident harvester (INCIDENT_STORE_PHASE1_DESIGN.md, PR A), no network.
Run: python -m pytest scripts/test_harvest_incidents.py"""

from __future__ import annotations

import calendar
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent


def load(name: str, module: str):
    spec = importlib.util.spec_from_file_location(module, SCRIPTS / name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module] = mod
    spec.loader.exec_module(mod)
    return mod


hv = load("harvest-incidents.py", "harvest")
clock = load("check-workflow-clock.py", "clock")
SED = ROOT / ".github" / "actions" / "record-facts" / "redact.sed"


@pytest.fixture(scope="module")
def cfg():
    return hv.load_config(ROOT)


# --- T11: redaction ----------------------------------------------------------------

FIXTURE = """\
token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 and github_pat_11AAAAAAA0bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
-----BEGIN OPENSSH PRIVATE KEY-----
b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW
-----END OPENSSH PRIVATE KEY-----
OS_PASSWORD=hunter2secret
  password: clouds-yaml-secret
"password": "json-secret"
exoPw:Correct-Horse-Battery
vncpasswd=abc123 VNC_PASSWORD: zzz
"access_key": "AQBhZmFjZXM4Zm9vYmFyYmF6Cg=="
alice.smith@example.edu wrote to Bob.Jones@uw.edu
MAIL_PASSWORD=first tailone
  password: spaced tailtwo
"password": "json spaced tailthree"
secret: 'single tailfour'
OS_PASSWORD="quoted tailfive"
VNCPW: two tailsix
Password: Capital tailseven
PASSWORD=upper taileight
{'password': 'pyrepr taillnine', 'user': 'kept'}
APPLICATION_CREDENTIAL_SECRET: appcred tailten
"""


def test_redaction_fixture_comes_out_clean():
    key = b"k" * 32
    red = hv.Redactor(SED, key)
    out, n = red.text(FIXTURE)
    for secret in (
        "ghp_ABCDEFGHIJ",
        "github_pat_11AAAAAAA",
        "b3BlbnNzaC1rZXkt",
        "hunter2secret",
        "clouds-yaml-secret",
        "json-secret",
        "Correct-Horse-Battery",
        "abc123",
        "zzz",
        "AQBhZmFjZXM4",
        "alice.smith@example.edu",
        "Bob.Jones@uw.edu",
        # values with spaces (review on #311): nothing after the first space
        "tailone",
        "tailtwo",
        "tailthree",
        "tailfour",
        "tailfive",
        "tailsix",
        # any case, and single-quoted keys (second review on #311)
        "tailseven",
        "taileight",
        "taillnine",
        "tailten",
    ):
        assert secret not in out, out
    assert "BEGIN OPENSSH PRIVATE KEY" not in out
    assert out.count("[email:") == 2  # noqa: PLR2004 — two addresses in the fixture
    assert n >= 10  # noqa: PLR2004 — one replacement per secret, at least
    # the HMAC is stable across runs and case-insensitive on the address
    again, _ = red.text("Alice.Smith@example.edu")
    assert again in out


def test_redaction_without_key_drops_addresses():
    red = hv.Redactor(SED, None)
    out, _ = red.text("mail bob@example.org now")
    assert out == "mail [email] now"
    assert red.email_hash == "unavailable"


# --- T12: the read-only wrapper -----------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["server", "delete", "x"],
        ["server", "set", "x"],
        ["floating", "ip", "create", "public"],
        ["server", "unshelve", "x"],
    ],
)
def test_wrapper_refuses_writes(args):
    r = subprocess.run(
        ["bash", str(SCRIPTS / "openstack-ro"), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2  # noqa: PLR2004 — the wrapper's refusal exit code
    assert "refused" in r.stderr


def test_harvester_only_calls_the_wrapper():
    src = (SCRIPTS / "harvest-incidents.py").read_text()
    # the only way the harvester names the client is the wrapper constant
    assert re.search(r'"openstack"', src) is None
    assert 'with_name("openstack-ro")' in src
    assert src.count("subprocess.run(\n        [OPENSTACK_RO") == 1


# --- the installer writes the renderer's line ------------------------------------------


def test_installer_crontab_line_matches_renderer():
    installer = (SCRIPTS / "install-harvester.sh").read_text()
    m = re.search(r'LINE="(\*/5 \* \* \* \* .*)"', installer)
    assert m, "install-harvester.sh has no LINE="
    line = (
        m.group(1)
        .replace("$OS_CLOUD_NAME", "{cloud}")
        .replace("$SOURCE_REPO", "{repo}")
        .replace("$STORE_REPO", "{store}")
    )
    rendered = next(
        f"{cron} {cmd}" for cron, cmd in clock.RUNNER_SCRIPTS if "{store}" in cmd
    )
    assert line == rendered


# --- classification -------------------------------------------------------------------


def test_signatures_first_match_wins(cfg):
    assert (
        hv.classify(cfg, "HTTP 502 Bad Gateway from api.github.com", None, "x.yml")
        == "github.api_5xx"
    )
    assert (
        hv.classify(cfg, "No valid host was found", None, "create-instance.yml")
        == "create.no_capacity"
    )
    assert (
        hv.classify(cfg, None, None, "report-dropped-command.yml")
        == "github.command_dropped"
    )
    assert hv.classify(cfg, "something new", "Some step", "x.yml") == "unclassified"
    assert (
        hv.classify(
            cfg, "Process completed with exit code 1.", None, "expire-shares.yml"
        )
        == "share.expire_failed"
    )


def test_api_5xx_only_on_the_error_line(cfg):
    # a github.com URL in the error line is not a 5xx
    assert (
        hv.classify(cfg, "https://github.com/x failed: exit 1", None, "y.yml")
        == "unclassified"
    )


def test_base_result():
    assert hv.base_result("timed_out") == "failure"
    assert hv.base_result("cancelled") == "cancelled"
    assert hv.base_result(None) == "unknown"


def test_skipped_runs_are_counts_only():
    assert not hv.needs_detail("command", "skipped")
    assert not hv.needs_detail("alert", "skipped")
    assert not hv.needs_detail("sweep", "success")
    assert hv.needs_detail("command", "success")
    assert hv.needs_detail("sweep", "failure")
    assert not hv.wants_outcome_line("command", "skipped")
    assert hv.wants_outcome_line("command", "success")
    assert hv.wants_outcome_line("sweep", "cancelled")
    assert not hv.wants_outcome_line("sweep", "success")


def test_finalize_dropped_report_and_alerts(cfg):
    reported = [
        {
            "steps": [
                {
                    "name": "Tell the user the command was dropped",
                    "conclusion": "success",
                }
            ]
        }
    ]
    silent = [
        {
            "steps": [
                {
                    "name": "Tell the user the command was dropped",
                    "conclusion": "skipped",
                }
            ]
        }
    ]
    wf = "report-dropped-command.yml"
    assert hv.finalize(cfg, wf, "alert", "success", reported) == ("dropped", True)
    assert hv.finalize(cfg, wf, "alert", "success", silent) == ("success", False)
    assert hv.finalize(cfg, wf, "alert", "skipped", []) == ("skipped", False)
    assert hv.finalize(cfg, "on-admin-mention.yml", "alert", "success", []) == (
        "success",
        True,
    )
    assert hv.finalize(cfg, "on-admin-mention.yml", "alert", "skipped", []) == (
        "skipped",
        False,
    )
    assert hv.finalize(cfg, "control-instance.yml", "command", "refused", []) == (
        "refused",
        False,
    )
    assert hv.finalize(cfg, "control-instance.yml", "command", "success", []) == (
        "success",
        False,
    )
    assert hv.finalize(cfg, "follow-through.yml", "sweep", "cancelled", []) == (
        "cancelled",
        True,
    )
    assert hv.finalize(cfg, "ci.yml", "other", "failure", []) == ("failure", True)


def test_refusal(cfg):
    assert (
        hv.is_refusal(cfg, {"job": "authorize", "step": "unshelve command"}, "")
        == "job:authorize"
    )
    assert (
        hv.is_refusal(cfg, {"job": "create", "step": "Check authorization"}, "")
        == "Check authorization"
    )
    assert (
        hv.is_refusal(
            cfg, {"job": "create", "step": "Poll"}, "x\nREFUSED reason=maintenance\n"
        )
        == "maintenance"
    )
    assert hv.is_refusal(cfg, {"job": "create", "step": "Poll"}, "no") is None


def test_first_failed_step():
    jobs = [
        {
            "name": "a",
            "conclusion": "success",
            "steps": [{"name": "s", "conclusion": "success", "number": 1}],
        },
        {
            "name": "b",
            "conclusion": "failure",
            "steps": [
                {"name": "ok", "conclusion": "success", "number": 1},
                {
                    "name": "Poll instance until ACTIVE",
                    "conclusion": "failure",
                    "number": 2,
                },
                {"name": "later", "conclusion": "failure", "number": 3},
            ],
        },
    ]
    assert hv.first_failed_step(jobs)["step"] == "Poll instance until ACTIVE"
    assert hv.first_failed_step([jobs[0]]) is None


# --- the log archive ----------------------------------------------------------------------


def make_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "1_control.txt",
            "2026-11-09T00:00:00.0Z line one\n2026-11-09T00:00:01.0Z ##[error]Process completed with exit code 1.\n",
        )
        zf.writestr("0_authorize.txt", "2026-11-09T00:00:00.0Z auth ok\n")
        zf.writestr("control/system.txt", "sys\n")
        zf.writestr(
            "control/3_Poll instance until ACTIVE.txt",
            "".join(f"2026-11-09T00:00:0{i % 10}.0Z poll {i}\n" for i in range(250))
            + "2026-11-09T00:00:09.0Z ##[error]Timed out waiting for ACTIVE (unshelve)\n",
        )
    return buf.getvalue()


def test_assemble_log_order_tail_and_error_line():
    whole, tail, error = hv.assemble_log(
        make_zip(),
        {"job": "control", "step": "Poll instance until ACTIVE", "number": 3},
    )
    assert whole.index("===== 0_authorize.txt =====") < whole.index(
        "===== 1_control.txt ====="
    )
    assert tail.count("\n") == hv.TAIL_LINES
    assert tail.endswith("##[error]Timed out waiting for ACTIVE (unshelve)\n")
    assert error == "##[error]Timed out waiting for ACTIVE (unshelve)".replace(
        "##[error]", ""
    )


def test_assemble_log_without_failed_step_uses_last_error_in_whole_log():
    whole, tail, error = hv.assemble_log(make_zip(), None)
    assert tail == ""
    assert error == "Process completed with exit code 1."


# --- issue, instance, command --------------------------------------------------------------


def test_identify_from_title_and_log(cfg):
    run = {
        "display_title": "MC-Individual-230",
        "event": "issue_comment",
        "path": ".github/workflows/control-instance.yml",
    }
    ident = hv.identify(
        run,
        "2026-11-10T04:42:59.8005509Z   command_name: unshelve\n"
        "server morpho-cloud-test_instance-230 ACTIVE",
        "morpho-cloud-test_instance-",
        cfg,
    )
    assert ident == {
        "issue": 230,
        "name": "morpho-cloud-test_instance-230",
        "name_source": "log",
        "command": "/unshelve",
    }


def test_identify_derives_name_and_command_fallback(cfg):
    run = {
        "display_title": "MC-Individual-12",
        "event": "issue_comment",
        "path": ".github/workflows/create-instance.yml",
    }
    ident = hv.identify(run, "nothing useful", "instance-", cfg)
    assert ident == {
        "issue": 12,
        "name": "instance-12",
        "name_source": "derived",
        "command": "/create",
    }


# Excerpts of production run 42757567985 (a member's /unshelve, 2026-11-10),
# which the first-command-word rule recorded as /delete_all: the help comment
# the workflow posts, the step inputs GitHub prints for every possible command,
# the script source it echoes, and the one typed-command line.
UNSHELVE_LOG = """\
2026-11-10T04:42:45.9061944Z   command: /unshelve
2026-11-10T04:42:46.8959325Z   command: /shelve
2026-11-10T04:42:46.9000000Z   command: /delete_instance
2026-11-10T04:42:47.0646937Z   COMMAND: /unshelve
2026-11-10T04:42:59.8005509Z   command_name: unshelve
2026-11-10T04:42:59.8126193Z \x1b[36;1m  echo "::error ::Unknown command name '$COMMAND_NAME'."\x1b[0m
2026-11-10T04:44:10.0000000Z - `/delete_instance`: Delete **instance-250**
2026-11-10T04:44:10.0000001Z - `/delete_all`: Delete both **instance-250** and associated volume
2026-11-10T04:44:12.0000000Z   COMMAND: shelve
"""


# The shape of production logs from before record-command-context (runs
# 34112474461 and 39682165336): one github/command step per command served.
def _gh_step(command: str, outcome: str) -> str:
    return (
        "2026-10-21T21:52:03.0546931Z ##[group]Run github/command@3442f3fa\n"
        "2026-10-21T21:52:03.0548000Z with:\n"
        f"2026-10-21T21:52:03.0549091Z   command: {command}\n"
        "2026-10-21T21:52:03.0550000Z   reaction: rocket\n"
        "2026-10-21T21:52:03.0560000Z ##[endgroup]\n"
        "2026-10-21T21:52:03.1260634Z \U0001f6f8 github/command v2.0.3\n"
        f"2026-10-21T21:52:03.1300000Z {outcome}\n"
    )


NO = "⛔ no command detected in comment"
OLD_MATCHED_LOG = (
    _gh_step("/unshelve", NO)
    + _gh_step("/shelve", "\U0001f680 success!")
    + _gh_step("/delete_instance", NO)
    + "2026-10-21T21:52:03.3612373Z ##[group]Run if [[ x ]]; then\n"
)
OLD_NO_COMMAND_LOG = (
    _gh_step("/renew", NO) + "2026-10-21T21:52:03.3612373Z ##[group]Run echo\n"
)


@pytest.mark.parametrize(
    ("workflow", "logtext", "expected"),
    [
        # the typed command wins over every other mention
        ("control-instance.yml", UNSHELVE_LOG, "/unshelve"),
        # delete-instance-and-volume: typed /delete_all, action "delete"
        (
            "delete-instance-and-volume.yml",
            "2026-11-03T04:00:41.4641745Z   COMMAND: /delete_all\n"
            "2026-11-03T04:00:57.2635010Z   command_name: delete\n",
            "/delete_all",
        ),
        # started by a workflow: no typed command, the first action
        (
            "control-instance-from-workflow.yml",
            "2026-11-06T12:01:42.8541396Z   command_name: delete\n"
            "2026-11-06T12:01:53.4766532Z   command_name: unapprove\n",
            "/delete",
        ),
        # only the help text names commands: the workflow's own, never /delete_all
        (
            "send-email.yml",
            "2026-11-10T04:44:10.0000001Z - `/delete_all`: Delete both\n",
            "/email",
        ),
        ("control-instance.yml", "- `/delete_all`: Delete both\n", None),
        ("update-renew-label.yml", None, "/renew"),
        # before record-command-context: the github/command step that matched
        ("control-instance.yml", OLD_MATCHED_LOG, "/shelve"),
        # ... and when every step said "no command detected", no command at
        # all, not the workflow's default (a plain comment on the issue)
        ("update-renew-label.yml", OLD_NO_COMMAND_LOG, None),
        # report-dropped-command: the dropped command's context
        (
            "report-dropped-command.yml",
            '2026-10-21T21:46:10.9045985Z   "command": "/unshelve"\n',
            "/unshelve",
        ),
    ],
)
def test_command_is_the_typed_command_never_a_word_in_the_log(
    cfg, workflow, logtext, expected
):
    assert hv.command_of(logtext, workflow, cfg) == expected


def test_identify_workflow_dispatch_title_is_not_an_issue(cfg):
    run = {
        "display_title": "Reconcile Instances",
        "event": "workflow_dispatch",
        "path": ".github/workflows/reconcile-instances.yml",
    }
    assert hv.identify(run, "issue_number=77 shelving", "instance-", cfg)["issue"] == 77  # noqa: PLR2004
    assert hv.identify(run, None, "instance-", cfg)["issue"] is None


# --- actor_kind ---------------------------------------------------------------------------------


def dispatch_log(tmp_path: Path, lines: list[str]) -> hv.Dispatches:
    p = tmp_path / "morphocloud-dispatch.log"
    p.write_text("\n".join(lines) + "\n")
    return hv.Dispatches([p, tmp_path / "missing.log"])


def run_of(
    actor,
    event="workflow_dispatch",
    wf="follow-through.yml",
    created="2026-11-09T03:00:05Z",
    trigger=None,
):
    return {
        "actor": {"login": actor},
        "triggering_actor": {"login": trigger or actor},
        "event": event,
        "path": f".github/workflows/{wf}",
        "created_at": created,
    }


def test_rule1_dispatch_line_makes_automation_whoever_the_actor_is(cfg, tmp_path):
    d = dispatch_log(
        tmp_path,
        [
            "2026-11-09T03:00:01Z DISPATCH follow-through.yml repo=MorphoCloud/Instances issue=- by=morphocloud-dispatch.sh result=ok"
        ],
    )
    assert hv.actor_kind(
        cfg, run_of("muratmaga"), "MorphoCloud/Instances", None, None, d
    ) == ("automation", "dispatch-line")
    # a RERUN keeps attempt 1's created_at, so the line it matches is attempt
    # 1's; the person who clicked re-run is the actor of attempt 2 (T6 on Test)
    rerun = dict(run_of("muratmaga"), run_attempt=2)
    assert hv.actor_kind(cfg, rerun, "MorphoCloud/Instances", None, None, d) == (
        "admin",
        "admin",
    )
    # 61 s away, or another repository: not this clock's dispatch
    late = run_of("muratmaga", created="2026-11-09T03:01:02Z")
    assert (
        hv.actor_kind(cfg, late, "MorphoCloud/Instances", None, None, d)[0] == "admin"
    )
    assert (
        hv.actor_kind(cfg, run_of("muratmaga"), "MorphoCloud/Other", None, None, d)[0]
        == "admin"
    )


def test_rule1_legacy_dispatched_line_and_issue_match(cfg, tmp_path):
    d = dispatch_log(
        tmp_path,
        [
            "2026-11-09T03:00:01Z dispatched reconcile-instances.yml",
            "2026-11-09T03:00:02Z DISPATCH admin-alert.yml repo=MorphoCloud/Instances issue=214 by=police-floating-ips.py result=ok",
        ],
    )
    assert (
        hv.actor_kind(
            cfg,
            run_of("muratmaga", wf="reconcile-instances.yml"),
            "MorphoCloud/Instances",
            None,
            None,
            d,
        )[0]
        == "automation"
    )
    alert = run_of("muratmaga", wf="admin-alert.yml")
    assert (
        hv.actor_kind(cfg, alert, "MorphoCloud/Instances", 214, None, d)[0]
        == "automation"
    )
    assert (
        hv.actor_kind(cfg, alert, "MorphoCloud/Instances", 215, None, d)[0] == "admin"
    )


def test_schedule_and_workflow_run_events_are_automation(cfg, tmp_path):
    d = dispatch_log(tmp_path, [])
    # GitHub credits a schedule run to the workflow file's last committer
    sched = run_of("jcfr", event="schedule", wf="collect-instance-uptime.yml")
    assert hv.actor_kind(cfg, sched, "r", None, None, d) == (
        "automation",
        "event:schedule",
    )
    # a RERUN of a scheduled run is whoever clicked: the five rules decide
    rerun = dict(sched, run_attempt=2, triggering_actor={"login": "muratmaga"})
    assert hv.actor_kind(cfg, rerun, "r", None, None, d) == ("admin", "admin")
    follow = run_of("Sarah-G-88", event="workflow_run", wf="report-dropped-command.yml")
    assert hv.actor_kind(cfg, follow, "r", None, None, d) == (
        "automation",
        "event:workflow_run",
    )


def test_rules_2_to_5(cfg, tmp_path):
    d = dispatch_log(tmp_path, [])
    assert hv.actor_kind(cfg, run_of("github-actions[bot]"), "r", None, None, d) == (
        "automation",
        "bot",
    )
    assert hv.actor_kind(
        cfg, run_of("amm554", event="issue_comment"), "r", 5, "amm554", d
    ) == ("test", "test-account")
    assert hv.actor_kind(
        cfg, run_of("muratmaga", event="issue_comment"), "r", 5, "someone", d
    ) == ("admin", "admin")
    assert hv.actor_kind(
        cfg, run_of("muratmaga", event="issue_comment"), "r", 5, "muratmaga", d
    ) == ("member", "admin-own-issue")
    assert hv.actor_kind(
        cfg, run_of("Sarah-G-88", event="issue_comment"), "r", 5, "Sarah-G-88", d
    ) == ("member", "default")


# --- outside context ------------------------------------------------------------------------------


ACCESS_ROWS = [
    {
        "URN": "urn:1",
        "Subject": "Jetstream2 Scheduled Maintenance",
        "OutageStart": "2026-10-06T12:00:00Z",
        "OutageEnd": "2026-10-07T00:00:00Z",
        "OutageType": "Partial",
        "AffectedResources": "[{'ResourceID': 'jetstream2-gpu.indiana.access-ci.org'}]",
    },
    {
        "URN": "urn:2",
        "Subject": "Anvil Outage",
        "OutageStart": "2026-10-06T12:00:00Z",
        "OutageEnd": "2026-10-07T00:00:00Z",
        "OutageType": "Full",
        "AffectedResources": "[{'ResourceID': 'anvil.purdue.access-ci.org'}]",
    },
]


def test_access_context_filters_resource_and_overlap():
    t = hv.parse_ts("2026-10-06T15:00:00Z")
    ctx = hv.access_context(ACCESS_ROWS, "jetstream", t, t + 600)
    assert ctx["status"] == "outage"
    assert [o["urn"] for o in ctx["outages"]] == ["urn:1"]
    later = hv.parse_ts("2026-10-08T00:00:00Z")
    assert (
        hv.access_context(ACCESS_ROWS, "jetstream", later, later + 1)["status"]
        == "operational"
    )
    assert hv.access_context(None, "jetstream", t, t)["status"] == "unavailable"


def test_github_status_unknown_beyond_the_feed():
    inc = [
        {
            "id": "a",
            "name": "API",
            "impact": "minor",
            "created_at": "2026-11-08T10:00:00Z",
            "resolved_at": "2026-11-08T12:00:00Z",
            "components": [{"name": "API Requests"}],
        }
    ]
    inside = hv.parse_ts("2026-11-08T11:00:00Z")
    assert hv.github_status_context(inc, inside, inside + 1)["status"] == "incident"
    quiet = hv.parse_ts("2026-11-09T11:00:00Z")
    assert hv.github_status_context(inc, quiet, quiet + 1)["status"] == "operational"
    old = hv.parse_ts("2026-09-01T00:00:00Z")
    assert hv.github_status_context(inc, old, old + 1)["status"] == "unknown"


def test_grafana_points_and_flavor_table(cfg):
    data = {
        "results": {
            "A": {"frames": [{"data": {"values": [[1, 2], [23, 12]]}}]},
            "B": {"frames": []},
        }
    }
    assert hv.grafana_points(data, "A") == [[1, 23], [2, 12]]
    assert hv.grafana_points(data, "B") == []
    assert hv.grafana_vacancy(cfg, "m3.large", 0, 1) == {
        "status": "not_tracked",
        "flavor": "m3.large",
    }
    assert hv.grafana_vacancy(cfg, None, 0, 1) == {"status": "no_flavor"}


# --- labels at a moment, owner rule --------------------------------------------------------------------


def test_labels_at_and_flavor():
    tl = [
        {
            "event": "labeled",
            "created_at": "2026-11-01T00:00:00Z",
            "label": "flavor:g3.xl",
        },
        {
            "event": "labeled",
            "created_at": "2026-11-01T00:00:00Z",
            "label": "followup:unshelve",
        },
        {
            "event": "unlabeled",
            "created_at": "2026-11-02T00:00:00Z",
            "label": "followup:unshelve",
        },
        {
            "event": "labeled",
            "created_at": "2026-11-03T00:00:00Z",
            "label": "invariant-violation",
        },
    ]
    at = hv.labels_at(tl, "2026-11-01T12:00:00Z")
    assert at == ["flavor:g3.xl", "followup:unshelve"]
    assert hv.flavor_of(at) == "g3.xl"
    assert hv.owner_rule(at) == "follow-through"
    assert hv.owner_rule(hv.labels_at(tl, "2026-11-04T00:00:00Z")) == "reconcile"
    assert hv.owner_rule(["followup:setup"]) == "setup-watch"


# --- the store: dedupe, rollups, dry run -----------------------------------------------------------------


def test_store_marks_and_dedupes(tmp_path):
    st = hv.Store(tmp_path, "instances", dry_run=False)
    assert not st.recorded("2026-11-09T03:00:07Z", 1, 1)
    st.mark("2026-11-09T03:00:07Z", 1, 1, "follow-through.yml", "success")
    st.mark("2026-11-09T03:00:07Z", 2, 1, "follow-through.yml", "success")
    st.mark("2026-11-09T03:00:07Z", 1, 2, "follow-through.yml", "failure")
    assert st.recorded("2026-11-09T03:00:07Z", 1, 1)
    assert st.recorded("2026-11-09T03:00:07Z", 1, 2)
    assert not (tmp_path / "rollups").exists()  # nothing on disk until flush()
    st.flush()
    roll = json.loads((tmp_path / "rollups/2026/11/09/instances.json").read_text())
    assert roll["counts"] == {"follow-through.yml": {"success": 2, "failure": 1}}
    assert roll["recorded"] == ["1-1", "1-2", "2-1"]
    # a fresh Store reads the same day file back
    assert hv.Store(tmp_path, "instances", dry_run=False).recorded(
        "2026-11-09T03:00:07Z", 2, 1
    )


def test_store_dry_run_writes_nothing(tmp_path):
    st = hv.Store(tmp_path, "instances", dry_run=True)
    st.mark("2026-11-09T03:00:07Z", 1, 1, "x.yml", "success")
    st.write_gz("logs/a.log.gz", "text")
    st.append_jsonl("outcomes/x.jsonl", {"a": 1})
    st.flush()
    assert list(tmp_path.iterdir()) == []
    assert st.writes == 3  # noqa: PLR2004 — gz, jsonl, and the flushed rollup


def test_runner_log_offsets_restart_on_rotation(tmp_path, monkeypatch, cfg):
    store = hv.Store(tmp_path / "store", "test-instances", dry_run=False)
    local = hv.Local(tmp_path / "local.json", dry_run=False)
    logf = tmp_path / "fip-police.log"
    logf.write_text("one bob@x.org\ntwo\npartial")
    cfg2 = hv.Config(
        dict(
            cfg.raw,
            runner_logs=[{"name": "fip-police", "path": str(logf)}],
            diag_dir=None,
        ),
        {},
    )
    gh = hv.GitHub("t")
    h = hv.Harvester.__new__(hv.Harvester)
    h.cfg, h.store, h.local, h.redactor, h.src = (
        cfg2,
        store,
        local,
        hv.Redactor(SED, None),
        {"short": "test-instances"},
    )
    monkeypatch.setattr(hv.socket, "gethostname", lambda: "host1")
    now = hv.parse_ts("2026-11-09T04:00:00Z")
    h.runner_logs(now)
    shipped = tmp_path / "store/runner/2026/11/09/host1/fip-police.log"
    assert shipped.read_text() == "one [email]\ntwo\n"  # the partial last line waits
    assert local.data["offsets"]["fip-police"] == len("one bob@x.org\ntwo\n")
    logf.write_text("fresh\n")  # rotated: shorter than the offset
    h.runner_logs(now)
    assert shipped.read_text() == "one [email]\ntwo\nfresh\n"
    assert local.data["offsets"]["fip-police"] == len("fresh\n")
    assert gh.calls == 0


# --- time -----------------------------------------------------------------------------------------------------


def test_timestamps_are_utc():
    assert hv.to_iso(hv.parse_ts("2026-11-09T03:00:07Z")) == "2026-11-09T03:00:07Z"
    assert hv.day_path("2026-11-09T03:00:07Z") == "2026/11/09"
    assert hv.month_path("2026-11-09T03:00:07Z") == "2026/11"
    assert hv.parse_ts(None) == 0.0


# --- review findings (local review of PR #402) ---------------------------------------------


def test_identify_sweep_runs_take_no_instance_from_the_log(cfg):
    run = {
        "display_title": "Reconcile Instances",
        "event": "workflow_dispatch",
        "path": ".github/workflows/reconcile-instances.yml",
    }
    logtext = "checking instance-12 ... instance-57 ... issue_number=57"
    ident = hv.identify(run, logtext, "instance-", cfg, kind="sweep")
    assert ident["issue"] is None
    assert ident["name"] is None
    # an alert fired on an issue comment still gets its issue from the title
    alert = {
        "display_title": "MC-Individual-230",
        "event": "issue_comment",
        "path": ".github/workflows/on-admin-mention.yml",
    }
    ident = hv.identify(alert, logtext, "instance-", cfg, kind="alert")
    assert ident["issue"] == 230  # noqa: PLR2004
    assert ident["name"] is None  # not derived for an alert


def test_feeds_empty_is_not_unavailable(cfg, monkeypatch):
    monkeypatch.setattr(
        hv,
        "fetch_json",
        lambda *_a, **_k: {"results": [], "incidents": []},
    )
    feeds = hv.Feeds(cfg)
    assert feeds.access() == []
    assert feeds.github() == []
    assert (
        hv.access_context(feeds.access(), "jetstream", 0, 1)["status"] == "operational"
    )
    assert hv.github_status_context(feeds.github(), 0, 1)["status"] == "operational"


def test_diag_new_lines_primes_then_ships_each_line_once(tmp_path):
    d = tmp_path / "_diag"
    d.mkdir()
    f = d / "Runner_1.log"
    f.write_text("INFO ok\nERR one\n")
    offsets: dict = {}
    pat = re.compile("ERR|Exception")
    # first cycle: history is recorded, not shipped
    assert hv.diag_new_lines(d, offsets, pat) == []
    assert offsets == {"Runner_1.log": f.stat().st_size}
    assert hv.diag_new_lines(d, offsets, pat) == []  # touched, nothing new
    with f.open("a") as fh:
        fh.write("INFO more\nException two\npartial")
    assert hv.diag_new_lines(d, offsets, pat) == ["# Runner_1.log\n", "Exception two\n"]
    (d / "Worker_2.log").write_text("ERR new file\n")  # born after priming: from 0
    assert hv.diag_new_lines(d, offsets, pat) == ["# Worker_2.log\n", "ERR new file\n"]
    f.unlink()
    (d / "Worker_2.log").unlink()
    assert hv.diag_new_lines(d, offsets, pat) == []
    assert offsets == {}


def test_diag_match_is_the_runners_err_level_only():
    sources = hv.yaml.safe_load(
        (hv.data_dir() / "incident-sources.yml").read_text("utf-8")
    )
    pat = re.compile(sources["diag_match"])
    assert pat.search(
        "[2026-11-09 04:50:49Z ERR  GitHubActionsService] GET request failed"
    )
    for noise in (
        "[2026-11-09 16:50:36Z INFO ProcessInvokerWrapper] STDOUT/STDERR stream read finished.",
        " ---> System.Net.Sockets.SocketException (125): Operation canceled",
        "   at System.Net.Sockets.Socket.AwaitableSocketAsyncEventArgs.ThrowException(SocketError e)",
        '                "lit": "BASELINE_ERROR_REQS"',
        "[2026-11-09 04:50:49Z WARN GitHubActionsService] slow",
    ):
        assert not pat.search(noise), noise


def test_ship_diag_caps_a_day_once(tmp_path, monkeypatch):
    monkeypatch.setattr(hv, "DIAG_DAY_CAP", 40)
    h = hv.Harvester.__new__(hv.Harvester)
    h.store = hv.Store(tmp_path / "store", "instances", dry_run=False)
    h.redactor = SimpleNamespace(text=lambda t: (t, 0))
    rel = "runner/2026/11/09/host/diag.log"
    h.ship_capped(rel, ["# A.log\n", "ERR one\n"])  # 16 bytes, under the cap
    h.ship_capped(rel, ["# B.log\n", "ERR two is longer than the rest\n"])  # crosses it
    h.ship_capped(rel, ["# C.log\n", "ERR three\n"])  # dropped
    text = (tmp_path / "store" / rel).read_text()
    assert text.startswith(
        "# A.log\nERR one\n# B.log\nERR two is longer than the rest\n"
    )
    assert text.count("# capped:") == 1
    assert "ERR three" not in text


def test_safe_record_contains_one_bad_run(monkeypatch):
    h = hv.Harvester.__new__(hv.Harvester)
    h.errors = []
    monkeypatch.setattr(
        h, "record", lambda _run: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert h.safe_record({"id": 1, "run_attempt": 1}) is False
    assert h.errors == ["run 1/1: RuntimeError: boom"]


def test_dispatch_sh_logs_the_failure_reason(tmp_path):
    """The bash '${err: -200}' trap: an empty tail when stderr is short."""
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "gh").write_text("#!/bin/sh\necho 'HTTP 502: Bad Gateway' >&2\nexit 1\n")
    (fake / "gh").chmod(0o755)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "dispatch.pat").write_text("x\n")
    env = {
        "PATH": f"{fake}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "MORPHOCLOUD_DISPATCH_REPO": "MorphoCloud/Test-Instances",
        "MORPHOCLOUD_DISPATCH_TOKEN_FILE": str(cfg_dir / "dispatch.pat"),
    }
    subprocess.run(
        ["bash", str(SCRIPTS / "morphocloud-dispatch.sh"), "follow-through.yml"],
        env=env,
        check=True,
    )
    line = (tmp_path / "morphocloud-dispatch.log").read_text().strip()
    assert (
        " DISPATCH follow-through.yml repo=MorphoCloud/Test-Instances issue=- by=morphocloud-dispatch.sh result=FAILED HTTP 502: Bad Gateway"
        in line
    )
    assert hv.DISPATCH_RE.match(line)


def test_assemble_log_matches_a_sanitized_job_folder():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("0_Create _ provision_ step.txt", "x\n")
        zf.writestr("Create _ provision_ step/2_Poll.txt", "a\n##[error]boom\n")
        zf.writestr("Other job/2_Poll.txt", "##[error]not this one\n")
    _, tail, error = hv.assemble_log(
        buf.getvalue(), {"job": "Create / provision: step", "step": "Poll", "number": 2}
    )
    assert error == "boom"
    assert tail == "a\n##[error]boom\n"


def _diag_h(tmp_path, replies, sent):
    """A harvester whose host_call answers the `diag` request with `replies`."""
    h = hv.Harvester.__new__(hv.Harvester)
    h.cfg = hv.Config({}, {})
    h.store = hv.Store(tmp_path / "store", "instances", dry_run=False)
    h.redactor = SimpleNamespace(text=lambda t: (t, 0))
    h.errors = []

    def fake_call(host, request, trailer, stdin=None):
        sent.append((host["ssh"], request, trailer, json.loads(stdin)))
        return replies.pop(0)

    h.host_call = fake_call
    return h


RUNNER2 = {"name": "runner-2", "ssh": "mcjournal@10.0.16.66", "diag": True}
NOW = 1_795_000_000.0


def test_host_diag_first_sight_primes_without_shipping(tmp_path):
    sent: list = []
    h = _diag_h(tmp_path, [(["==FILE Runner_1.log 900\n"], "ok", None)], sent)
    st: dict = {}
    assert h.host_diag(RUNNER2, st, NOW, "2026/11/25") is None
    assert sent == [
        (
            "mcjournal@10.0.16.66",
            "diag",
            "##DIAG ",
            {"prime": True, "offsets": {}, "forget_before": int(NOW - hv.DIAG_KEEP)},
        )
    ]
    assert st["diag"] == {"Runner_1.log": [900, int(NOW)]}
    assert not (tmp_path / "store/runner").exists()


def test_host_diag_ships_named_files_and_keeps_the_others(tmp_path):
    sent: list = []
    reply = [
        "==FILE Worker_1.log 40\n",
        "[2026-11-25 01:02:03Z ERR  JobDispatcher] lost the job\n",
        "==FILE Worker_2.log 7\n",
    ]
    h = _diag_h(tmp_path, [(reply, "ok", None)], sent)
    old = int(NOW) - 3600
    st = {
        "diag": {
            "Worker_1.log": [10, old],
            "Runner_capped.log": [500, old],  # not named this call (cap): kept
            "Runner_gone.log": [
                5,
                int(NOW) - hv.DIAG_KEEP - 1,
            ],  # a week unnamed: forgotten
        }
    }
    assert h.host_diag(RUNNER2, st, NOW, "2026/11/25") is None
    assert sent[0][3] == {
        "prime": False,
        "offsets": {"Worker_1.log": 10, "Runner_capped.log": 500, "Runner_gone.log": 5},
        "forget_before": int(NOW - hv.DIAG_KEEP),
    }
    assert st["diag"] == {
        "Worker_1.log": [40, int(NOW)],
        "Worker_2.log": [7, int(NOW)],
        "Runner_capped.log": [500, old],
    }
    shipped = (tmp_path / "store/runner/2026/11/25/runner-2/diag.log").read_text()
    assert (
        shipped
        == "# Worker_1.log\n[2026-11-25 01:02:03Z ERR  JobDispatcher] lost the job\n"
    )


def test_host_diag_failure_keeps_offsets_and_reaches_last_error_after_two_hours(
    tmp_path,
):
    sent: list = []
    down = ([], "", "mc-journal-read: refused: no 'diag-dir' line")
    h = _diag_h(tmp_path, [down, down, ([], "ok", None)], sent)
    st = {"diag": {"Worker_1.log": [10, int(NOW)]}}
    h.diag_of(RUNNER2, st, NOW, "2026/11/25")
    assert st["diag"] == {"Worker_1.log": [10, int(NOW)]}
    assert h.errors == []  # a short failure is only logged
    h.diag_of(RUNNER2, st, NOW + hv.DIAG_DOWN + 1, "2026/11/25")
    assert len(h.errors) == 1
    assert "runner-2: runner logs (_diag) unreadable since" in h.errors[0]
    h.diag_of(RUNNER2, st, NOW + hv.DIAG_DOWN + 400, "2026/11/25")
    assert "diag_down_since" not in st


def test_journals_reads_diag_only_for_a_host_marked_diag(tmp_path, cfg, monkeypatch):
    hosts = [
        {"name": "join", "ssh": "mcjournal@10.0.0.1", "units": ["x"]},
        {**RUNNER2, "units": ["x"]},
    ]
    h = _jh(tmp_path, cfg, hosts)
    monkeypatch.setattr(h, "read_journal", lambda _h, _c: ([], "c1", None))
    called = []
    monkeypatch.setattr(h, "diag_of", lambda host, *_a: called.append(host["name"]))
    assert h.journals(NOW) == {"join": "ok", "runner-2": "ok"}
    assert called == ["runner-2"]


def test_assemble_log_empty_archive_means_no_log():
    """A run cancelled in the concurrency queue has an empty archive (seen on
    Test: 61 of 189 backfilled incidents); no empty job.log.gz is written."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w"):
        pass
    assert hv.assemble_log(buf.getvalue(), None) == (None, "", None)
    # an archive with only nested files is still kept
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("job/system.txt", "sys\n")
    whole, _, _ = hv.assemble_log(buf.getvalue(), None)
    assert whole == "===== job/system.txt =====\nsys\n"
    # nested files without a trailing newline, and a non-text entry, in the fallback
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("job/a.txt", "no newline")
        zf.writestr("job/b.txt", "second")
        zf.writestr("job/blob.bin", b"\x00\x01")
    whole, _, _ = hv.assemble_log(buf.getvalue(), None)
    assert whole == "===== job/a.txt =====\nno newline\n===== job/b.txt =====\nsecond\n"


# --- the :00 race between the dispatcher and the harvester (production, 2026-11-09 07:15Z)


def test_dispatch_index_refreshes_for_a_run_newer_than_the_read(cfg, tmp_path):
    logf = tmp_path / "morphocloud-dispatch.log"
    logf.write_text("")
    d = hv.Dispatches([logf])
    now = hv.to_iso(d.loaded_at + 1)
    run = run_of("muratmaga", created=now)
    # the dispatcher writes its line a moment after the harvester read the log
    logf.write_text(f"{now} dispatched follow-through.yml\n")
    assert hv.actor_kind(cfg, run, "MorphoCloud/Instances", None, None, d) == (
        "automation",
        "dispatch-line",
    )
    # a human dispatch in the same window re-reads the logs once, not on every miss
    human = run_of("muratmaga", wf="reconcile-instances.yml", created=now)
    assert (
        hv.actor_kind(cfg, human, "MorphoCloud/Instances", None, None, d)[0] == "admin"
    )
    loaded = d.loaded_at
    assert (
        hv.actor_kind(cfg, human, "MorphoCloud/Instances", None, None, d)[0] == "admin"
    )
    assert d.loaded_at == loaded


def test_too_fresh_runs_wait_for_the_next_cycle():
    now = hv.parse_ts("2026-11-09T07:15:03Z")
    assert hv.too_fresh({"created_at": "2026-11-09T07:15:02Z"}, now)
    assert hv.too_fresh({"created_at": "2026-11-09T07:13:10Z"}, now)
    assert not hv.too_fresh({"created_at": "2026-11-09T07:12:50Z"}, now)


# --- coverage amendment: classes I, J, K -------------------------------------------

jr = load("mc-journal-read.py", "journal_reader")


def _entry(us: int, msg: str, **kw) -> str:
    e = {"__REALTIME_TIMESTAMP": str(us), "__CURSOR": f"s=x;i={us}", "MESSAGE": msg}
    e.update(kw)
    return json.dumps(e) + "\n"


class _FakeJournal:
    """subprocess.Popen stand-in for journalctl -o json."""

    def __init__(self, lines: list[str], rc: int = 0):
        self.lines, self.rc, self.argv = lines, rc, None

    def __call__(self, argv, **_kw):
        self.argv = argv
        self.stdout = iter(self.lines)
        return self

    def terminate(self):
        return None

    def wait(self, timeout=None):  # noqa: ARG002 — Popen's signature
        return self.rc


def test_reader_accepts_only_its_two_forms():
    assert jr.parse_request("journal - actions.runner.*,cron.service") == (
        "-",
        ["actions.runner.*", "cron.service"],
    )
    assert jr.parse_request("journal s=ab;i=12 none") == ("s=ab;i=12", ["none"])
    for bad in (
        "journal - a;rm -rf /",
        "journal $(id) x",
        "bash -c id",
        "journal - x extra",
        "",
    ):
        assert jr.parse_request(bad) is None, bad


def test_reader_ships_warnings_kernel_and_listed_units_only(monkeypatch):
    lines = [
        _entry(
            1_700_000_000_000_000, "routine", PRIORITY="6", _SYSTEMD_UNIT="gdm.service"
        ),
        _entry(
            1_700_000_001_000_000, "disk full", PRIORITY="3", _SYSTEMD_UNIT="x.service"
        ),
        _entry(
            1_700_000_002_000_000,
            "libceph: mds7 rejected session",
            PRIORITY="6",
            _TRANSPORT="kernel",
        ),
        _entry(
            1_700_000_003_000_000,
            "mail 524 too frequently",
            PRIORITY="6",
            _SYSTEMD_UNIT="mc-data-portal.service",
        ),
    ]
    fake = _FakeJournal(lines)
    monkeypatch.setattr(jr.subprocess, "Popen", fake)
    out = io.StringIO()
    last, n, rc = jr.read(["--after-cursor=s=x;i=1"], ["mc-data-*.service"], "c0", out)
    text = out.getvalue()
    assert (n, rc) == (4, 0)
    assert last == "s=x;i=1700000003000000"
    assert "routine" not in text
    assert "disk full" in text
    assert "mds7 rejected" in text
    assert "524" in text
    assert text.startswith("2023-11-14T22:13:21Z x.service p3: disk full")


def test_reader_stops_at_budget_and_resumes_from_last_read(monkeypatch):
    lines = [_entry(1_700_000_000_000_000 + i, f"m{i}", PRIORITY="3") for i in range(5)]
    monkeypatch.setattr(jr.subprocess, "Popen", _FakeJournal(lines))
    monkeypatch.setattr(jr, "BUDGET", -1)  # out of time after the first entry
    out = io.StringIO()
    last, n, rc = jr.read([], [], "c0", out)
    assert (n, rc) == (1, 0)
    assert last == "s=x;i=1700000000000000"
    assert out.getvalue().count("\n") == 1


def test_reader_file_form_reads_only_the_allowlist(tmp_path):
    log = tmp_path / "w.log"
    log.write_text("one\ntwo\npart")
    allow = tmp_path / "allow"
    allow.write_text(f"welcomes {log}\nbad name /etc/shadow\n")
    out = io.StringIO()
    assert jr.read_file("welcomes", "0", out, str(allow)) == 0
    assert out.getvalue() == "one\ntwo\n##OFFSET 8\n"
    out = io.StringIO()
    assert jr.read_file("welcomes", "999", out, str(allow)) == 0  # rotated: from 0
    assert out.getvalue().endswith("##OFFSET 8\n")
    assert jr.read_file("shadow", "0", io.StringIO(), str(allow)) == 2  # noqa: PLR2004
    assert jr.read_file("welcomes", "-1", io.StringIO(), str(allow)) == 2  # noqa: PLR2004


ERR_LINE = "[2026-11-25 01:02:03Z ERR  JobDispatcher] lost the job\n"
INFO_LINE = "[2026-11-25 01:02:04Z INFO JobDispatcher] fine\n"


def _diag_dir(tmp_path, now):
    d = tmp_path / "_diag"
    d.mkdir()
    (d / "Worker_new.log").write_text(
        INFO_LINE + ERR_LINE + "[2026-11-25 01:02:05Z ERR  partial"
    )
    (d / "Runner_1.log").write_text(INFO_LINE * 3)
    old = d / "Worker_old.log"
    old.write_text(ERR_LINE)
    os.utime(old, (now - jr.DIAG_WINDOW - 60, now - jr.DIAG_WINDOW - 60))
    secret = tmp_path / "secret"
    secret.write_text(ERR_LINE)
    (d / "Worker_link.log").symlink_to(secret)  # never followed
    allow = tmp_path / "allow"
    allow.write_text(f"diag-dir {d}\n")
    return d, allow


def test_reader_diag_first_sight_names_recent_files_only(tmp_path):
    now = time.time()
    _, allow = _diag_dir(tmp_path, now)
    out = io.StringIO()
    stdin = io.StringIO('{"prime": true, "offsets": {}}')
    assert jr.read_diag(stdin, out, str(allow), now) == 0
    assert out.getvalue().splitlines() == [
        f"==FILE Runner_1.log {len(INFO_LINE) * 3}",
        f"==FILE Worker_new.log {len(INFO_LINE) + len(ERR_LINE)}",  # never mid-line
        "##DIAG ok",
    ]


def test_reader_diag_ships_only_err_lines_from_each_offset(tmp_path):
    now = time.time()
    _, allow = _diag_dir(tmp_path, now)
    out = io.StringIO()
    stdin = io.StringIO(
        json.dumps({"prime": False, "offsets": {"Runner_1.log": len(INFO_LINE) * 3}})
    )
    assert jr.read_diag(stdin, out, str(allow), now) == 0
    whole = len(INFO_LINE) + len(ERR_LINE)  # the partial last line waits
    assert out.getvalue() == (
        f"==FILE Runner_1.log {len(INFO_LINE) * 3}\n"
        f"==FILE Worker_new.log {whole}\n{ERR_LINE}##DIAG ok\n"
    )


@pytest.mark.parametrize(
    "stdin",
    [
        "not json",
        '{"offsets": {}}',
        '{"prime": false, "offsets": {"../etc/passwd": 0}}',
        '{"prime": false, "offsets": {"a.log": -1}}',
        '{"prime": false, "offsets": {"a.log": true}}',
        '{"prime": false, "offsets": {"..": 0}}',
        '{"prime": false, "offsets": {".hidden": 0}}',
        '{"prime": false, "offsets": {}, "forget_before": "x"}',
        '{"prime": false, "offsets": {}, "forget_before": -1}',
        '{"prime": false, "offsets": {}, "forget_before": NaN}',
    ],
)
def test_reader_diag_refuses_a_bad_request(tmp_path, stdin):
    _, allow = _diag_dir(tmp_path, time.time())
    assert jr.read_diag(io.StringIO(stdin), io.StringIO(), str(allow)) == 2  # noqa: PLR2004


def test_reader_diag_needs_the_allowlist_line_and_is_not_a_file(tmp_path):
    d, allow = _diag_dir(tmp_path, time.time())
    empty = tmp_path / "empty"
    empty.write_text("")
    req = '{"prime": true, "offsets": {}}'
    assert jr.read_diag(io.StringIO(req), io.StringIO(), str(empty)) == 2  # noqa: PLR2004
    # the directory's allowlist name never opens it through the file form
    assert jr.read_file("diag-dir", "0", io.StringIO(), str(allow)) == 2  # noqa: PLR2004


def _diag_req(offsets, forget_before=0):
    return io.StringIO(
        json.dumps({"prime": False, "offsets": offsets, "forget_before": forget_before})
    )


def test_reader_diag_caps_the_first_file_too_and_names_the_rest(tmp_path, monkeypatch):
    """Review of #464: the cap applies from the first file; a capped call
    names every remaining known file with the caller's own offset."""
    now = time.time()
    d = tmp_path / "_diag"
    d.mkdir()
    (d / "A_crash.log").write_text(ERR_LINE * 10)
    (d / "B_known.log").write_text(ERR_LINE * 2)
    (d / "C_new.log").write_text(ERR_LINE)
    allow = tmp_path / "allow"
    allow.write_text(f"diag-dir {d}\n")
    monkeypatch.setattr(jr, "CAP", len(ERR_LINE) * 3)
    out = io.StringIO()
    assert jr.read_diag(_diag_req({"B_known.log": 0}), out, str(allow), now) == 0
    assert out.getvalue() == (
        f"==FILE A_crash.log {len(ERR_LINE) * 3}\n"
        + ERR_LINE * 3
        + "==FILE B_known.log 0\n"  # kept, not read; C_new is read next call
        + "##DIAG ok\n"
    )


def test_reader_diag_one_line_longer_than_the_cap_is_cut_not_stuck(
    tmp_path, monkeypatch
):
    now = time.time()
    d = tmp_path / "_diag"
    d.mkdir()
    long_line = "[2026-11-25 01:02:03Z ERR  X] " + "y" * 100 + "\n"
    (d / "A.log").write_text(long_line)
    allow = tmp_path / "allow"
    allow.write_text(f"diag-dir {d}\n")
    monkeypatch.setattr(jr, "CAP", 40)
    out = io.StringIO()
    assert jr.read_diag(_diag_req({}), out, str(allow), now) == 0
    lines = out.getvalue().splitlines()
    assert lines[0] == f"==FILE A.log {len(long_line)}"  # moved past it
    assert len(lines[1]) == 39  # noqa: PLR2004 — cut to the cap
    assert lines[1].endswith(" [truncated]")


def test_reader_diag_skips_a_run_without_newline_longer_than_a_read(
    tmp_path, monkeypatch
):
    now = time.time()
    d = tmp_path / "_diag"
    d.mkdir()
    (d / "A.log").write_text("x" * 50)
    allow = tmp_path / "allow"
    allow.write_text(f"diag-dir {d}\n")
    monkeypatch.setattr(jr, "DIAG_READ_MAX", 20)
    out = io.StringIO()
    jr.read_diag(_diag_req({}), out, str(allow), now)
    assert out.getvalue().startswith("==FILE A.log 20\n")  # never stuck at 0


def test_reader_diag_a_forgotten_old_file_starts_at_its_end(tmp_path):
    """Review of #464: an offset the harvester forgot (DIAG_KEEP) must not
    make the file's old lines ship again. A file the caller does not know
    starts at its end when its name dates it before forget_before, and is
    read from 0 when it is newer or carries no date (a new file)."""
    now = time.time()
    d = tmp_path / "_diag"
    d.mkdir()
    (d / "Worker_20260101-000000-utc.log").write_text(ERR_LINE)  # old, touched again
    (d / "Worker_20261124-000000-utc.log").write_text(
        ERR_LINE
    )  # newer than forget_before
    (d / "nodate.log").write_text(ERR_LINE)
    allow = tmp_path / "allow"
    allow.write_text(f"diag-dir {d}\n")
    forget = calendar.timegm((2026, 10, 25, 0, 0, 0))
    out = io.StringIO()
    assert jr.read_diag(_diag_req({}, forget), out, str(allow), now) == 0
    assert out.getvalue() == (
        f"==FILE Worker_20260101-000000-utc.log {len(ERR_LINE)}\n"
        f"==FILE Worker_20261124-000000-utc.log {len(ERR_LINE)}\n{ERR_LINE}"
        f"==FILE nodate.log {len(ERR_LINE)}\n{ERR_LINE}"
        "##DIAG ok\n"
    )


def test_reader_diag_first_sight_names_every_file_past_the_time_budget(
    tmp_path, monkeypatch
):
    """Review of #464: a first sight out of time still names every file, so
    none is read from 0 later."""
    now = time.time()
    _, allow = _diag_dir(tmp_path, now)
    monkeypatch.setattr(jr, "BUDGET", -1)  # out of time from the start
    out = io.StringIO()
    stdin = io.StringIO('{"prime": true, "offsets": {}}')
    assert jr.read_diag(stdin, out, str(allow), now) == 0
    assert [x.split()[1] for x in out.getvalue().splitlines()[:-1]] == [
        "Runner_1.log",
        "Worker_new.log",
    ]


def test_journal_installer_refuses_a_diag_dir_with_a_trailing_slash(tmp_path):
    for bad in ("/home/exouser/actions-runner/_diag/", "/home//exouser/_diag"):
        r = subprocess.run(
            [
                "bash",
                str(SCRIPTS / "install-journal-reader.sh"),
                "a@h",
                "r@h",
                "10.0.0.1",
                "--diag",
                bad,
            ],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        )
        assert r.returncode == 1, bad
        assert "bad --diag directory" in r.stdout, bad


def test_diag_keep_outlives_the_readers_window_and_keeps_the_request_small():
    """A file the reader still names (changed in its window) must never be
    forgotten, and the offsets of runner-2's ~920 Worker logs a day must stay
    well under the request limit (rollout measurement, 2026-11-25)."""
    assert hv.DIAG_KEEP > jr.DIAG_WINDOW
    per_day = 920
    entry = len('"Worker_20261124-123456-utc.log": 1234567, ')
    days = (hv.DIAG_KEEP + jr.DIAG_WINDOW) / 86400
    assert per_day * days * entry < jr.DIAG_REQUEST_MAX / 4


def test_reader_diag_pattern_is_the_configs(cfg):
    assert jr.DIAG_MATCH.pattern == cfg.diag_match.pattern


def test_reader_main_routes_diag(monkeypatch):
    seen = []
    monkeypatch.setattr(jr, "read_diag", lambda _i, _o: seen.append(1) or 0)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "diag")
    assert jr.main() == 0
    assert seen == [1]
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "diag extra")
    assert jr.main() == 2  # noqa: PLR2004


def test_code_kind_is_counted_never_evidence(cfg):
    assert cfg.kind("claude-code-review.yml") == "code"
    assert not hv.needs_detail("code", "failure")
    assert not hv.wants_outcome_line("code", "failure")
    assert hv.finalize(cfg, "ci.yml", "code", "failure", []) == ("failure", False)


def _jh(tmp_path, cfg, hosts):
    h = hv.Harvester.__new__(hv.Harvester)
    h.cfg = cfg
    h.store = hv.Store(tmp_path / "store", "instances", dry_run=False)
    h.local = hv.Local(tmp_path / "local.json", dry_run=False)
    h.redactor = SimpleNamespace(text=lambda t: (t, 0))
    h.src = {"short": "instances", "hosts": hosts}
    h.errors = []
    return h


def test_journals_file_lines_by_day_summarize_firewall_and_noise(
    tmp_path, cfg, monkeypatch
):
    h = _jh(
        tmp_path, cfg, [{"name": "portal", "ssh": "mcjournal@10.1.1.1", "units": ["x"]}]
    )
    replies = [
        (
            [
                "2026-11-09T20:00:00Z kernel p6: libceph: mds7 rejected session\n",
                "2026-11-09T20:00:01Z kernel p4: [UFW BLOCK] IN=ens3 SRC=1.2.3.4 DST=x PROTO=TCP DPT=23 \n",
                "2026-11-09T20:00:02Z user@1002.service p4: jackdbus: Failed\n",
                "2026-11-10T01:00:00Z mc-data-portal.service p6: share 14 unreadable\n",
            ],
            "s=next",
            None,
        )
    ]
    monkeypatch.setattr(h, "host_call", lambda *_a: replies.pop(0))
    status = h.journals(hv.parse_ts("2026-11-10T02:00:00Z"))
    assert status == {"portal": "ok"}
    day9 = (tmp_path / "store/runner/2026/11/09/portal/journal.log").read_text()
    day10 = (tmp_path / "store/runner/2026/11/10/portal/journal.log").read_text()
    assert "mds7 rejected session" in day9
    assert "UFW" not in day9.split("# daily")[0]
    assert "jackdbus" not in day9.split("# daily")[0]
    assert "firewall blocks 1; top ports 23x1; top sources 1.2.3.0/24x1" in day9
    assert "noise removed pipewire-jackdbus=1" in day9
    assert "share 14 unreadable" in day10
    assert h.local.data["journal"]["portal"]["cursor"] == "s=next"


def test_journals_record_a_host_going_down_once_and_coming_back(
    tmp_path, cfg, monkeypatch
):
    h = _jh(
        tmp_path, cfg, [{"name": "join", "ssh": "mcjournal@10.0.0.9", "units": ["x"]}]
    )
    replies = [([], "", "timed out"), ([], "", "timed out"), ([], "s=1", None)]
    monkeypatch.setattr(h, "host_call", lambda *_a: replies.pop(0))
    t = hv.parse_ts("2026-11-09T18:00:00Z")
    assert h.journals(t)["join"] == "unreachable since 2026-11-09T18:00:00Z"
    assert h.journals(t + 300)["join"] == "unreachable since 2026-11-09T18:00:00Z"
    assert h.journals(t + 600)["join"] == "ok"
    text = (tmp_path / "store/runner/2026/11/09/join/journal.log").read_text()
    assert text.count("unreachable") == 1
    assert "reachable again" in text
    assert (
        h.local.data["journal"]["join"]["cursor"] == "s=1"
    )  # never advanced while down


def test_platform_writes_only_transitions(tmp_path, cfg, monkeypatch):
    h = _jh(tmp_path, cfg, [{"name": "runner", "nova": "morphocloud-instances-runner"}])
    monkeypatch.setenv("OS_CLOUD", "X")
    states = [
        [
            {
                "Name": "morphocloud-instances-runner",
                "Status": "ACTIVE",
                "Power State": "Running",
            }
        ],
        [
            {
                "Name": "morphocloud-instances-runner",
                "Status": "ACTIVE",
                "Power State": "Running",
            }
        ],
        [
            {
                "Name": "morphocloud-instances-runner",
                "Status": "PAUSED",
                "Power State": "Paused",
            }
        ],
    ]
    monkeypatch.setattr(hv, "ro_json", lambda *_a: states.pop(0))
    t = hv.parse_ts("2026-11-09T17:50:00Z")
    for i in range(3):
        assert h.platform(t + 300 * i) == "ok"
    rows = [
        json.loads(x)
        for x in (tmp_path / "store/platform/2026/11/09.jsonl").read_text().splitlines()
    ]
    assert [r["to"]["status"] for r in rows] == ["ACTIVE", "PAUSED"]
    assert rows[1]["from"]["status"] == "ACTIVE"
    assert rows[1]["at"] == "2026-11-09T18:00:00Z"


def test_extra_repos_is_the_explicit_list_and_production_lists_only_the_monitor(
    tmp_path, cfg
):
    h = _jh(tmp_path, cfg, [])
    h.repo = "MorphoCloud/Instances"
    h.src = {
        "short": "instances",
        "extra_repos": ["MorphoCloud/Instances", "MorphoCloud/x"],
    }
    assert h.extra_repos() == ["MorphoCloud/x"]  # never the source itself
    # the maintainer's scope (2026-11-10): no course repositories, no user data
    prod = cfg.raw["sources"]["MorphoCloud/Instances"]["extra_repos"]
    assert prod == ["MorphoCloud/morphocloud-monitor"]


def test_production_is_the_only_source(cfg):
    """Test-Instances was sunset on 2026-11-24 (INCIDENT_STORE_PLAN.md,
    "Reconcile with production after the migration")."""
    assert list(cfg.raw["sources"]) == ["MorphoCloud/Instances"]


def test_a_listed_repository_the_token_cannot_read_is_named(tmp_path, cfg, monkeypatch):
    h = _jh(tmp_path, cfg, [])
    h.repo, h.extras, h.unreadable = "MorphoCloud/Instances", {}, {}
    h.src = {"short": "instances", "extra_repos": ["MorphoCloud/hidden"]}
    h.gh = SimpleNamespace(get=lambda *_a, **_k: None)  # 404
    called = []
    monkeypatch.setattr(
        h,
        "extra",
        lambda repo: SimpleNamespace(new_runs=lambda _n: called.append(repo)),
    )
    h.extras_cycle(1000.0)
    assert called == []  # never mistaken for "no runs"
    assert "not readable" in h.unreadable["MorphoCloud/hidden"]


def test_one_failing_repository_does_not_stop_the_others(tmp_path, cfg, monkeypatch):
    h = _jh(tmp_path, cfg, [])
    h.extras, h.unreadable = {}, {}
    monkeypatch.setattr(h, "extra_repos", lambda: ["MorphoCloud/A", "MorphoCloud/B"])
    h.gh = SimpleNamespace(get=lambda *_a, **_k: {"full_name": "x"})
    seen = []

    def fake_extra(repo):
        def boom(_now):
            msg = "HTTP 403"
            raise RuntimeError(msg)

        def fine(_now):
            seen.append(repo)

        return SimpleNamespace(
            new_runs=boom if repo.endswith("A") else fine,
            watch=lambda: None,
            lookback=lambda _n: None,
            followups=lambda _n: None,
        )

    monkeypatch.setattr(h, "extra", fake_extra)
    h.extras_cycle(1000.0)
    assert seen == ["MorphoCloud/B"]
    assert "HTTP 403" in h.unreadable["MorphoCloud/A"]


def test_every_host_entry_is_complete(cfg):
    for repo, src in cfg.raw["sources"].items():
        hosts = src.get("hosts") or []
        assert hosts, f"{repo} lists no hosts"
        assert sum(1 for x in hosts if x.get("ssh") == "local") == 1, repo
        for host in hosts:
            assert host.get("name"), host
            assert host.get("nova"), host
            assert host.get("units"), host
            assert host["ssh"] == "local" or host["ssh"].startswith("mcjournal@"), host
            assert jr.UNITS_RE.match(",".join(host["units"])), host
            for name, path in (host.get("files") or {}).items():
                assert jr.NAME_RE.match(name), name
                assert path.startswith("/"), path


def test_reader_refuses_when_it_cannot_see_the_system_journal(monkeypatch):
    monkeypatch.setattr(jr.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(jr.os, "getgroups", lambda: [1000])
    monkeypatch.setattr(
        jr.grp, "getgrgid", lambda _g: SimpleNamespace(gr_name="exouser")
    )
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "journal - none")
    assert jr.main() == 2  # noqa: PLR2004 — refused, nothing read


@pytest.mark.parametrize(
    "path",
    [
        "dynamic/dependabot/dependabot-updates",
        "dynamic/copilot-swe-agent/copilot",
        "dynamic/copilot-pull-request-reviewer/copilot-pull-request-reviewer",
        ".github/workflows/claude-code-review.yml",
    ],
)
def test_github_synthetic_runs_are_code(cfg, path):
    """The `path` values GitHub returned for these runs on 2026-11-10."""
    assert cfg.kind(hv.workflow_file({"path": path})) == "code"


def test_journal_installer_rejects_quote_breaking_input():
    text = (SCRIPTS / "install-journal-reader.sh").read_text()
    assert "awk '{print $1, $2}'" in text  # the key comment never reaches the host
    assert "^/[A-Za-z0-9._/-]{1,255}$" in text  # no quote can appear in a path
    # --diag: traverse only on the parents, then a check that it can read
    assert "setfacl -m u:mcjournal:x" in text
    assert 'ALLOW+="diag-dir $DIAG"' in text


def test_production_hosts_after_the_migration(cfg):
    """INCIDENT_STORE_PLAN.md, "Reconcile with production after the migration"."""
    hosts = {h["name"]: h for h in cfg.raw["sources"]["MorphoCloud/Instances"]["hosts"]}
    portal = hosts["mc-portal"]
    assert portal["nova"] == "mc-portal"
    assert portal["ssh"] == "mcjournal@10.0.16.108"
    assert {"mc-data-portal.service", "mc-data-worker.service",
            "mc-data-transfer.service", "mnt-shares-*.mount"} <= set(portal["units"])  # fmt: skip
    # _diag through mcjournal only on the control runner; the acquire runner reads its own
    assert [n for n, h in hosts.items() if h.get("diag")] == [
        "morphocloud-instances-runner-2"
    ]
    assert "control_host" not in cfg.raw["sources"]["MorphoCloud/Instances"]
    assert "mc-k8s-portal" not in hosts  # out of scope, said in a comment


def test_bake_and_pickup_dispatch_lines_are_found_where_they_are_written(cfg, tmp_path):
    """The bake prints its DISPATCH line to ~/bake/cron.log (its crontab line's
    redirect) and the portal's pickup to ~/mc-data/pickup.log: both are runner
    logs, so rule 1 finds them and their runs are automation, not admin."""
    paths = {e["name"]: e["path"] for e in cfg.runner_logs}
    extra = (SCRIPTS / "instances-runner.crontab.extra").read_text()
    assert ">> /home/exouser/bake/cron.log" in extra
    assert paths["bake"] == "~/bake/cron.log"
    assert paths["pickup"] == "~/mc-data/pickup.log"
    bake = tmp_path / "cron.log"
    bake.write_text(
        "2026-11-24T23:51:43Z DISPATCH admin-alert.yml repo=MorphoCloud/Instances"
        " issue=- by=bake-monthly.py result=ok\n"
    )
    pickup = tmp_path / "pickup.log"
    pickup.write_text(
        "2026-11-25T02:00:04Z DISPATCH control-instance-from-workflow.yml"
        " repo=MorphoCloud/Instances issue=287 by=pickup result=ok\n"
    )
    d = hv.Dispatches([bake, pickup])
    alert = run_of("muratmaga", wf="admin-alert.yml", created="2026-11-24T23:51:42Z")
    assert hv.actor_kind(cfg, alert, "MorphoCloud/Instances", None, None, d) == (
        "automation",
        "dispatch-line",
    )
    shelve = run_of(
        "muratmaga",
        wf="control-instance-from-workflow.yml",
        created="2026-11-25T02:00:05Z",
    )
    assert hv.actor_kind(cfg, shelve, "MorphoCloud/Instances", 287, None, d) == (
        "automation",
        "dispatch-line",
    )


# One example per noise entry, each FORMATTED BY THE READER ITSELF: a pattern
# written for another log format (syslog's `CRON[123]:`) cannot pass. Every
# entry in incident-sources.yml must have an example here, and must not match
# the lines below that have to keep shipping.
NOISE_EXAMPLES = {
    "pipewire-jackdbus": (
        {"_SYSTEMD_UNIT": "user@1002.service"},
        "mod.jackdbus-detect: Failed to receive jackdbus reply",
    ),
    "exosphere-automount": (
        {"_SYSTEMD_UNIT": "init.scope"},
        "automount-volume@loop3.service: Failed with result 'exit-code'.",
    ),
    "networkd-dispatcher": (
        {"_SYSTEMD_UNIT": "networkd-dispatcher.service"},
        "Unknown state for interface",
    ),
    "cron-job-start": (
        {"_SYSTEMD_UNIT": "cron.service", "_PID": "2628358"},
        "(root) CMD (/opt/system_load_json.py > /dev/console)",
    ),
    "cron-session": (
        {"_SYSTEMD_UNIT": "cron.service", "_PID": "1"},
        "pam_unix(cron:session): session opened for user root(uid=0) by root(uid=0)",
    ),
    "runner-job-start": (
        {"_SYSTEMD_UNIT": "actions.runner.MorphoCloud-X.r.service", "_PID": "9"},
        "2026-11-05 17:00:01Z: Running job: follow-through",
    ),
    "runner-job-succeeded": (
        {"_SYSTEMD_UNIT": "actions.runner.MorphoCloud-X.r.service", "_PID": "9"},
        "2026-11-05 17:00:41Z: Job follow-through completed with result: Succeeded",
    ),
    "http-access-not-5xx": (
        {"_SYSTEMD_UNIT": "morphocloud-intake.service", "_PID": "7"},
        'INFO:     1.2.3.4:5555 - "GET /index.php HTTP/1.1" 404 Not Found',
    ),
    "httpx-request-ok": (
        {"_SYSTEMD_UNIT": "morphocloud-intake.service", "_PID": "5"},
        'INFO:httpx:HTTP Request: GET https://api.github.com/orgs/MorphoCloud/memberships/someone "HTTP/1.1 200 OK"',
    ),
    "httpx-membership-pending": (
        {"_SYSTEMD_UNIT": "morphocloud-intake.service", "_PID": "5"},
        'INFO:httpx:HTTP Request: GET https://api.github.com/orgs/MorphoCloud/memberships/someone "HTTP/1.1 404 Not Found"',
    ),
    "copyparty-progress": (
        {"_SYSTEMD_UNIT": "copyparty.service", "_PID": "3"},
        "17:00:01.123 1.2.3.4 4     BTW: got 12 more chunks, 3 left",
    ),
}
MUST_SHIP = [
    (
        {"_SYSTEMD_UNIT": "morphocloud-intake.service", "_PID": "5"},
        'INFO:httpx:HTTP Request: GET https://api.github.com/repos/MorphoCloud/Instances/issues/9 "HTTP/1.1 404 Not Found"',
    ),
    (
        {"_SYSTEMD_UNIT": "morphocloud-intake.service", "_PID": "5"},
        'INFO:httpx:HTTP Request: POST https://api.github.com/app/installations/1/access_tokens "HTTP/1.1 401 Unauthorized"',
    ),
    (
        {"_SYSTEMD_UNIT": "actions.runner.MorphoCloud-X.r.service", "_PID": "9"},
        "2026-11-05 17:00:41Z: Job reconcile completed with result: Failed",
    ),
    (
        {"_SYSTEMD_UNIT": "actions.runner.MorphoCloud-X.r.service", "_PID": "9"},
        "2026-11-05 17:00:41Z: Runner connect error: The HTTP request timed out",
    ),
    (
        {"_SYSTEMD_UNIT": "mc-data-portal.service", "_PID": "7"},
        'INFO:     1.2.3.4:5555 - "POST /share/reset HTTP/1.1" 500 Internal Server Error',
    ),
    (
        {"_SYSTEMD_UNIT": "cron.service", "_PID": "7"},
        "(CRON) info (No MTA installed, discarding output)",
    ),
    (
        {"_TRANSPORT": "kernel"},
        "libceph: mds7 (1)10.0.0.1:6800 socket closed (con state OPEN)",
    ),
    (
        {"_SYSTEMD_UNIT": "copyparty.service", "_PID": "3"},
        "17:00:01.123 1.2.3.4 4     ERROR: disk full writing upload",
    ),
]


def _formatted(fields: dict, msg: str) -> str:
    return jr.line_of(
        {
            "__REALTIME_TIMESTAMP": "1762362000000000",
            "PRIORITY": "6",
            "MESSAGE": msg,
            **fields,
        }
    )


def test_every_noise_entry_matches_a_reader_formatted_example(cfg):
    names = [n for n, _ in cfg.journal_noise]
    assert sorted(names) == sorted(NOISE_EXAMPLES), (
        "add an example for each noise entry"
    )
    for name, rx in cfg.journal_noise:
        line = _formatted(*NOISE_EXAMPLES[name])
        assert rx.search(line), (name, line)


@pytest.mark.parametrize(("fields", "msg"), MUST_SHIP)
def test_lines_that_matter_survive_the_noise_list(cfg, fields, msg):
    line = _formatted(fields, msg)
    hit = [n for n, rx in cfg.journal_noise if rx.search(line)]
    assert not hit, (hit, line)


def test_a_day_read_across_two_calls_gets_one_summary(tmp_path, cfg, monkeypatch):
    h = _jh(tmp_path, cfg, [{"name": "r", "ssh": "local", "units": ["x"]}])
    cron = "cron.service[1] p6: (root) CMD (x)\n"
    replies = [
        ([f"2026-11-03T10:00:00Z {cron}"], "s=1", None),  # first chunk: Nov 3 only
        ([f"2026-11-03T20:00:00Z {cron}", f"2026-11-04T01:00:00Z {cron}"], "s=2", None),
        ([], "s=2", None),  # caught up
    ]
    monkeypatch.setattr(h, "host_call", lambda *_a: replies.pop(0))
    t = hv.parse_ts("2026-11-10T02:00:00Z")
    h.journals(t)
    assert not (tmp_path / "store/runner/2026/11/03/r/journal.log").exists()
    h.journals(t + 300)
    day3 = (tmp_path / "store/runner/2026/11/03/r/journal.log").read_text()
    assert day3.count("# daily summary") == 1
    assert "cron-job-start=2" in day3
    h.journals(t + 600)
    day4 = (tmp_path / "store/runner/2026/11/04/r/journal.log").read_text()
    assert "cron-job-start=1" in day4


def test_reader_file_first_sight_starts_at_the_end(tmp_path):
    log = tmp_path / "w.log"
    log.write_text("months of history\n" * 100)
    allow = tmp_path / "allow"
    allow.write_text(f"welcomes {log}\n")
    out = io.StringIO()
    assert jr.read_file("welcomes", "-", out, str(allow)) == 0
    assert out.getvalue() == f"##OFFSET {log.stat().st_size}\n"  # no history


def test_harvester_asks_for_first_sight_of_a_new_file(tmp_path, cfg, monkeypatch):
    h = _jh(tmp_path, cfg, [])
    sent = []

    def call(_host, request, _trailer):
        sent.append(request)
        return ([], "1700", None)

    monkeypatch.setattr(h, "host_call", call)
    st: dict = {}
    host = {"name": "join", "files": {"welcomes": "/var/log/w.log"}}
    h.host_files(host, st, "2026/11/10")
    h.host_files(host, st, "2026/11/10")
    assert sent == ["file welcomes -", "file welcomes 1700"]


# --- every workflow has a kind; unlisted ones are named until listed ----------------


def test_every_mwf_workflow_has_a_kind(cfg):
    """MWF's workflows are what Instances runs; the few files that exist only
    there, or no longer exist, are listed by hand (incident-sources.yml)."""
    names = sorted(p.name for p in (ROOT / ".github" / "workflows").glob("*.yml"))
    assert names
    assert [n for n in names if n not in cfg.kinds] == []


def test_an_unlisted_workflow_stays_in_last_error_until_listed(cfg):
    data: dict = {}
    note = hv.unmapped_note(cfg, {"brand-new.yml", "ci.yml"}, data)
    assert note is not None
    assert "brand-new.yml" in note
    assert "ci.yml" not in note
    # a later cycle that records no run of it still reports it
    assert "brand-new.yml" in (hv.unmapped_note(cfg, set(), data) or "")
    listed = hv.Config(
        dict(cfg.raw, workflows={**cfg.raw["workflows"], "sweep": ["brand-new.yml"]}),
        {},
    )
    assert hv.unmapped_note(listed, set(), data) is None
    assert data["unmapped_workflows"] == []


# --- each shipped line is filed under the day it carries ---------------------------


def test_split_by_day_follows_the_lines_own_dates():
    lines = [
        '{"candidates":9}\n',  # undated before anything dated: the day shipped
        "2026-06-02T16:00:01Z dispatched x.yml\n",
        "  continuation of the June line\n",
        "# Worker_20261109.log\n",  # a _diag header goes with the line after it
        "[2026-11-09 12:00:00Z ERR  Worker] boom\n",
        "2026-11-10T00:00:06Z held=5\n",
    ]
    assert hv.split_by_day(lines, "2026/11/10") == {
        "2026/11/10": ['{"candidates":9}\n', "2026-11-10T00:00:06Z held=5\n"],
        "2026/06/02": [
            "2026-06-02T16:00:01Z dispatched x.yml\n",
            "  continuation of the June line\n",
        ],
        "2026/11/09": [
            "# Worker_20261109.log\n",
            "[2026-11-09 12:00:00Z ERR  Worker] boom\n",
        ],
    }


def test_a_first_read_of_a_long_log_lands_in_each_lines_day(tmp_path, monkeypatch, cfg):
    store = hv.Store(tmp_path / "store", "instances", dry_run=False)
    logf = tmp_path / "morphocloud-dispatch.log"
    logf.write_text(
        "2026-06-08T14:30:01Z dispatched a.yml\n2026-11-09T23:59:01Z dispatched b.yml\n"
    )
    h = hv.Harvester.__new__(hv.Harvester)
    h.cfg = hv.Config(
        dict(
            cfg.raw,
            runner_logs=[{"name": "morphocloud-dispatch", "path": str(logf)}],
            diag_dir=None,
        ),
        {},
    )
    h.store, h.local, h.src = (
        store,
        hv.Local(tmp_path / "local.json", dry_run=False),
        {"short": "instances"},
    )
    h.redactor = SimpleNamespace(text=lambda t: (t, 0))
    monkeypatch.setattr(hv.socket, "gethostname", lambda: "runner")
    h.runner_logs(hv.parse_ts("2026-11-10T00:05:00Z"))
    base = tmp_path / "store/runner"
    assert (base / "2026/06/08/runner/morphocloud-dispatch.log").read_text() == (
        "2026-06-08T14:30:01Z dispatched a.yml\n"
    )
    assert (base / "2026/11/09/runner/morphocloud-dispatch.log").read_text() == (
        "2026-11-09T23:59:01Z dispatched b.yml\n"
    )
    assert not (base / "2026/11/10").exists()


# --- --rederive ------------------------------------------------------------------------


def _gz(text: str) -> bytes:
    import gzip  # noqa: PLC0415 — only these tests write archives

    return gzip.compress(text.encode())


def _rec(run_id: int, workflow: str, result: str, **src) -> dict:
    return {
        "id": f"instances-{run_id}-1" + ("-0" if result == "failure" else ""),
        "command": "/delete_all",
        "result": result,
        "refusal_reason": None,
        "signature": "unclassified" if result == "failure" else None,
        "jobs": [],
        "source": {
            "run_id": run_id,
            "run_attempt": 1,
            "created_at": "2026-11-09T06:19:12Z",
            "workflow_file": workflow,
            "kind": "other",
            "failed_job": None,
            "failed_step": None,
            **src,
        },
    }


def _store_with_old_records(root: Path) -> None:
    unshelve = _rec(1, "control-instance.yml", "success")
    unshelve["source"]["kind"] = "command"
    refusal = _rec(
        2,
        "validate-command-instance.yml",
        "failure",
        failed_job="validate",
        failed_step="Validate instance command",
    )
    out = root / "outcomes/2026/11/09"
    out.mkdir(parents=True)
    (out / "instances.jsonl").write_text(
        json.dumps(unshelve) + "\n" + json.dumps(refusal) + "\n"
    )
    (root / "logs/2026/11/09").mkdir(parents=True)
    (root / "logs/2026/11/09/1-1.log.gz").write_bytes(_gz(UNSHELVE_LOG))
    inc = root / "incidents/2026/11/instances-2-1-0"
    inc.mkdir(parents=True)
    (inc / "incident.json").write_text(json.dumps(refusal))
    (inc / "job.log.gz").write_bytes(
        _gz("##[error]Process completed with exit code 1.\n")
    )
    (inc / "context.json").write_text("{}")
    roll = root / "rollups/2026/11/09"
    roll.mkdir(parents=True)
    (roll / "instances.json").write_text(
        json.dumps(
            {
                "counts": {
                    "control-instance.yml": {"success": 1},
                    "validate-command-instance.yml": {"failure": 1},
                },
                "recorded": ["1-1", "2-1"],
            }
        )
    )
    run_dir = root / "runner/2026/11/09/runner"
    run_dir.mkdir(parents=True)
    (run_dir / "morphocloud-dispatch.log").write_text(
        "2026-06-08T14:30:01Z dispatched a.yml\n2026-11-09T01:00:01Z dispatched b.yml\n"
    )
    (run_dir / "journal.log").write_text("# daily summary 2026/11/08: kept as is\n")


def test_rederive_fixes_what_is_stored_and_a_second_run_changes_nothing(
    tmp_path, cfg, monkeypatch
):
    monkeypatch.setattr(
        hv.Store, "commit_push", lambda self, _msg: (self.flush(), True)
    )
    root = tmp_path / "store"
    _store_with_old_records(root)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert hv.rederive(cfg, root, dry_run=True) == 0
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before

    assert hv.rederive(cfg, root, dry_run=False) == 0
    lines = [
        json.loads(x)
        for x in (root / "outcomes/2026/11/09/instances.jsonl").read_text().splitlines()
    ]
    assert lines[0]["command"] == "/unshelve"
    assert lines[1]["result"] == "refused"
    assert lines[1]["id"] == "instances-2-1"
    assert lines[1]["refusal_reason"] == "Validate instance command"
    assert lines[1]["signature"] is None
    assert lines[1]["source"]["kind"] == "sweep"
    assert not (root / "incidents/2026/11/instances-2-1-0").exists()
    assert (root / "logs/2026/11/09/2-1.log.gz").is_file()  # the evidence stays
    roll = json.loads((root / "rollups/2026/11/09/instances.json").read_text())
    assert roll["counts"]["validate-command-instance.yml"] == {"refused": 1}
    assert roll["recorded"] == ["1-1", "2-1"]
    assert (root / "runner/2026/06/08/runner/morphocloud-dispatch.log").read_text() == (
        "2026-06-08T14:30:01Z dispatched a.yml\n"
    )
    assert (root / "runner/2026/11/09/runner/morphocloud-dispatch.log").read_text() == (
        "2026-11-09T01:00:01Z dispatched b.yml\n"
    )
    assert (
        (root / "runner/2026/11/09/runner/journal.log")
        .read_text()
        .startswith("# daily summary 2026/11/08")
    )

    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert hv.rederive(cfg, root, dry_run=False) == 0
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == after


# --- capacity failures (real excerpts, November 2026) ---------------------------------


def _log(*lines: str) -> str:
    return "".join(
        f"2026-11-10T16:22:{i % 60:02d}.0000000Z {x}\n" for i, x in enumerate(lines)
    )


def _diag(fault: str, *actions: str) -> list[str]:
    return [
        "<details><summary>Jetstream2 diagnostics for admins (captured 2026-11-10T16:22:15Z)</summary>",
        "```",
        "server      morpho-cloud-test_instance-538  57535b5c-14c2-4f91-a866-80404b6e53c6",
        "flavor      g3.xl",
        "host_id     (none)",
        f"fault       {fault}",
        "",
        "Recent actions, newest first (step  result  host_id; only compute_* steps run on the compute host):",
        *actions,
        "```",
    ]


SCRIPT_ECHO = [  # the run script GitHub echoes: must never count
    '\x1b[36;1m    echo "::error ::no ${flavor:-flavor} capacity on Jetstream2 (unshelve request $failed_req failed at scheduling)."\x1b[0m',
    '\x1b[36;1m        echo "::error ::No capacity available for flavor $FLAVOR"\x1b[0m',
    '\x1b[36;1m# "No valid host" from builds failing on every host tried.\x1b[0m',
]
EXIT = "##[error]Process completed with exit code 1."
# Test-Instances run 42853462672 (#538): the scheduler found no g3.xl host.
UNSHELVE_NO_HOST = _log(
    *SCRIPT_ECHO,
    "Attempt 1 found no host for the flavor (request req-38c26c9d-71ff-4fa0-9b83-daad9b0cd173): no capacity.",
    "##[error]no g3.xl capacity on Jetstream2 (unshelve request req-38c26c9d-71ff-4fa0-9b83-daad9b0cd173 failed at scheduling).",
    EXIT,
    *_diag(
        "(none recorded)",
        "2026-11-10T16:21:21  unshelve  Error  req-38c26c9d-71ff-4fa0-9b83-daad9b0cd173",
        "    schedule_instances  Error  92dcff2d",
        "    get_image_info  Success  92dcff2d",
        "2026-11-10T08:11:28  shelve  -  req-48ca049c-abd4-4985-bc6d-c981647aca93",
        "    compute_shelve_instance  Success  6a983ccd",
    ),
)
# Test-Instances #539 (run 42864454776): create, "No valid host", scheduler only.
CREATE_NO_HOST = _log(
    *SCRIPT_ECHO,
    "Detected capacity error - no instance available",
    *_diag(
        "500 No valid host was found.  (at 2026-11-10T17:24:10Z)",
        "2026-11-10T17:24:07  create  Error  req-fc3755ad-f3df-464d-be7e-d12fae401ba5",
        "    conductor_schedule_and_build_instances  Error  92dcff2d",
    ),
    "##[error]No capacity available for flavor g3.xl",
    EXIT,
)
# Test-Instances run 41544021619: placed on a host, every build failed; the
# workflow still says "No capacity available".
CREATE_HOSTS_FAILED = _log(
    "Detected capacity error - no instance available",
    *_diag(
        "500 Exceeded maximum number of retries. Exhausted all hosts available for retrying build failures for instance fdad5197-043c-4b71-b390-3d8576bfb06d. (at 2026-11-02T23:21:43Z)",
        "2026-11-02T23:20:39  create  -  req-d5fa86a7-be72-4a3e-be6c-9ae7a4759a81",
        "    compute__do_build_and_run_instance  Success  42629bc0",
    ),
    "##[error]No capacity available for flavor g3.large",
    EXIT,
)
# Test-Instances run 41538635871: placed on 172ae0b9, still spawning at the deadline.
CREATE_BUILD_TIMEOUT = _log(
    *_diag(
        "(none recorded)",
        "2026-11-02T22:54:46  create  -  req-98c78156-4c8e-41c3-870c-27c68588ae1b",
        "    compute__do_build_and_run_instance  -  172ae0b9",
    ),
    "Instance did not reach ACTIVE in time (status: BUILD); deleting the partial instance.",
    "##[error]Instance failed to reach ACTIVE state. Current status: BUILD",
    EXIT,
)
# Test-Instances run 41538863343 (2026-11-02, before the schedule_instances
# check): the workflow said "failed on the compute host"; Nova says neither
# request found a host.
UNSHELVE_OLD_HOST_LABEL = _log(
    "Attempt 1 failed on the compute host (request req-3f939280-ff13-4f47-ba16-e9d192577af4).",
    "Attempt 2 failed on the compute host (request req-2ecf13aa-c19b-4345-8833-b704236d1489).",
    "##[error]unshelve failed on the compute host after 2 attempt(s) this run (2 recent failures total).",
    EXIT,
    *_diag(
        "(none recorded)",
        "2026-11-02T22:45:06  unshelve  Error  req-2ecf13aa-c19b-4345-8833-b704236d1489",
        "    schedule_instances  Error  38c86f90",
        "    get_image_info  Success  38c86f90",
        "2026-11-02T22:44:13  unshelve  Error  req-3f939280-ff13-4f47-ba16-e9d192577af4",
        "    schedule_instances  Error  92dcff2d",
        "    get_image_info  Success  92dcff2d",
        "2026-10-27T18:45:02  shelve  -  req-2dfec2da-dc75-4202-93f6-8cf8f99c4bc8",
        "    compute_shelve_instance  Success  08360f46",
    ),
)
UNSHELVE_HOST_FAILED = _log(
    "Attempt 1 failed on the compute host (request req-a1; failed step: compute_unshelve_instance).",
    "Attempt 2 failed on the compute host (request req-a2; failed step: compute_unshelve_instance).",
    "##[error]unshelve failed on the compute host after 2 attempt(s) this run (2 recent failures total).",
    EXIT,
    *_diag(
        "(none recorded)",
        "2026-11-10T16:21:40  unshelve  Error  req-a2",
        "    compute_unshelve_instance  Error  6a983ccd",
        "    schedule_instances  Success  92dcff2d",
        "2026-11-10T16:21:00  unshelve  Error  req-a1",
        "    compute_unshelve_instance  Error  172ae0b9",
        "    schedule_instances  Success  92dcff2d",
    ),
)
# Test-Instances run 41536458418: placed on 172ae0b9, still spawning at 300 s.
UNSHELVE_TIMEOUT = _log(
    "##[error]Maximum wait time (300 seconds) exceeded.",
    EXIT,
    *_diag(
        "(none recorded)",
        "2026-11-02T22:21:39  unshelve  -  req-1adacbc0-6d48-4f10-9f02-a48d1c4c8d4d",
        "    compute_unshelve_instance  -  172ae0b9",
        "    schedule_instances  Success  92dcff2d",
        "2026-11-01T20:46:24  shelve  -  req-9cbd9391-d7f0-44b9-b01d-0e3918e30e3a",
        "    compute_shelve_instance  Success  f77da792",
    ),
)
# Production, no diagnostics block: Instances runs 42549117229, 41520095839, 41538645590.
PROD_UNSHELVE = _log(
    "Attempt 1 found no host for the flavor (request req-5706c9ed-304e-4c0f-b940-b31561cd2255): no capacity.",
    "##[error]no g3.xl capacity on Jetstream2 (unshelve request req-5706c9ed-304e-4c0f-b940-b31561cd2255 failed at scheduling).",
    EXIT,
)
PROD_UNSHELVE_OLD_HOST = _log(
    "Attempt 1 failed on the compute host (request req-9fa6b93c-fcba-4607-bc81-cba01517da06).",
    "Attempt 2 failed on the compute host (request req-c5c3a607-2150-40c1-b9cd-83fad01562a2).",
    "##[error]unshelve failed on the compute host after 2 attempt(s) this run (2 recent failures total).",
    EXIT,
)
PROD_CREATE = _log(
    "Detected capacity error - no instance available",
    "##[error]No capacity available for flavor g3.xl",
    EXIT,
)

RUN_START = {
    UNSHELVE_NO_HOST: "2026-11-10T16:20:02Z",
    CREATE_NO_HOST: "2026-11-10T17:23:27Z",
    CREATE_HOSTS_FAILED: "2026-11-02T23:15:38Z",
    CREATE_BUILD_TIMEOUT: "2026-11-02T22:36:01Z",
    UNSHELVE_OLD_HOST_LABEL: "2026-11-02T22:37:40Z",
    UNSHELVE_HOST_FAILED: "2026-11-10T16:20:30Z",
    UNSHELVE_TIMEOUT: "2026-11-02T22:20:44Z",
    PROD_UNSHELVE: "2026-11-09T02:06:59Z",
    PROD_UNSHELVE_OLD_HOST: "2026-11-02T20:32:14Z",
    PROD_CREATE: "2026-11-02T22:36:06Z",
}


def _cap(log: str, command: str, flavor: str = "g3.xl") -> dict | None:
    whole = hv.TS_LINE_RE.sub("", log)
    error = hv.pick_error(hv.ERROR_RE.findall(whole))
    return hv.capacity_of(log, error, command, RUN_START.get(log), flavor)


@pytest.mark.parametrize(
    ("log", "command", "want"),
    [
        (UNSHELVE_NO_HOST, "/unshelve", ("no_host", "nova", ["no_host"], [[]])),
        (CREATE_NO_HOST, "/create", ("no_host", "nova", ["no_host"], [[]])),
        (
            CREATE_HOSTS_FAILED,
            "/create",
            ("host_failed", "nova", ["host_failed"], [["42629bc0"]]),
        ),
        (
            CREATE_BUILD_TIMEOUT,
            "/create",
            ("timed_out", "nova", ["in_progress"], [["172ae0b9"]]),
        ),
        (
            UNSHELVE_OLD_HOST_LABEL,
            "/unshelve",
            ("no_host", "nova", ["no_host", "no_host"], [[], []]),
        ),
        (
            UNSHELVE_HOST_FAILED,
            "/unshelve",
            (
                "host_failed",
                "nova",
                ["host_failed", "host_failed"],
                [["6a983ccd"], ["172ae0b9"]],
            ),
        ),
        (
            UNSHELVE_TIMEOUT,
            "/unshelve",
            ("timed_out", "nova", ["in_progress"], [["172ae0b9"]]),
        ),
        (PROD_UNSHELVE, "/unshelve", ("no_host", "workflow", ["no_host"], [None])),
        (
            PROD_UNSHELVE_OLD_HOST,
            "/unshelve",
            ("unknown", "workflow", ["unknown", "unknown"], [None, None]),
        ),
        (PROD_CREATE, "/create", ("unknown", "none", [], [])),
    ],
)
def test_capacity_cause_comes_from_nova_when_the_log_has_it(log, command, want):
    cap = _cap(log, command)
    got = (
        cap["cause"],
        cap["evidence"],
        [r["outcome"] for r in cap["requests"]],
        [r.get("hosts") for r in cap["requests"]],
    )
    assert got == want


def test_capacity_keeps_the_fault_flavor_and_message():
    cap = _cap(CREATE_HOSTS_FAILED, "/create", flavor="g3.xl")
    assert cap["flavor"] == "g3.large"  # the message's flavor, not the label's
    assert cap["fault"].startswith("500 Exceeded maximum number of retries")
    assert cap["message"] == "No capacity available for flavor g3.large"
    assert (
        cap["requests"][0]["request_id"] == "req-d5fa86a7-be72-4a3e-be6c-9ae7a4759a81"
    )
    assert _cap(UNSHELVE_TIMEOUT, "/unshelve", flavor="g3.xl")["flavor"] == "g3.xl"


@pytest.mark.parametrize(
    ("log", "command"),
    [
        (UNSHELVE_TIMEOUT, "/shelve"),  # a shelve that ran out of time is not capacity
        (UNSHELVE_TIMEOUT, "/delete_instance"),
        (_log(*SCRIPT_ECHO, EXIT), "/create"),
        (
            _log(
                "##[error]Failed to associate 1.2.3.4 with instance-1 after 120s", EXIT
            ),
            "/create",
        ),
        (_log("##[error]User u has 2/2 instances", EXIT), "/create"),
        (PROD_CREATE, None),
    ],
)
def test_capacity_is_null_for_anything_else(log, command):
    assert _cap(log, command) is None


def test_error_line_is_the_steps_reason_not_the_exit_code_line():
    assert hv.pick_error(
        ["no g3.xl capacity on Jetstream2 (x).", "Process completed with exit code 1."]
    ) == ("no g3.xl capacity on Jetstream2 (x).")
    assert (
        hv.pick_error(["Process completed with exit code 2."])
        == "Process completed with exit code 2."
    )
    assert hv.pick_error([]) is None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("1_control.txt", UNSHELVE_NO_HOST)
        zf.writestr("control/4_Control instance.txt", UNSHELVE_NO_HOST)
    _, _, error = hv.assemble_log(
        buf.getvalue(), {"job": "control", "step": "Control instance", "number": 4}
    )
    assert error.startswith(
        "no g3.xl capacity on Jetstream2 (unshelve request req-38c26c9d"
    )


# --- refusals ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("User teleaslamellatus has 2/2 instances", "user_instance_limit"),
        (
            "User aaronjhoag has 2 open instance requests (limit: 2)",
            "user_request_limit",
        ),
        ("### ⚠️ Cannot proceed with operation", "not_operator"),
        ("/create refused on closed issue #208", "closed_issue"),
        ("/create refused on #227: an earlier command is still in flight", "in_flight"),
        (
            "Instance instance-220 already exists (SHELVED_OFFLOADED); /create is redundant",
            "already_exists",
        ),
        ("Instance instance-131 does not exist", "no_instance"),
        (
            "/email requires an ACTIVE instance; instance-220 is SHELVED_OFFLOADED",
            "wrong_state",
        ),
        (
            "Instance morpho-cloud-test_instance-425 management not approved",
            "not_approved",
        ),
        ("184461216 has no data share", "no_storage"),
        ("Unsupported command [/SHELVE]", "unsupported_command"),
        ("Request opened outside the portal; closed (portal-only mode)", "portal_only"),
        ("Workshop request validation failed; issue closed", "invalid_request"),
        ("User amm554 is not an active member of MorphoCloudUsers", "not_member"),
        ("Workshop organizer amm554 is not a member of MorphoCloudUsers", "not_member"),
        (
            "/create attempted before the 12h window opens (now=1 < open=2)",
            "workshop_window",
        ),
    ],
)
def test_a_refusal_is_named_by_the_steps_own_message(cfg, error, reason):
    assert (
        hv.is_refusal(cfg, {"job": "create", "step": "Create instance"}, "", error)
        == reason
    )


def test_a_github_error_in_the_authorize_job_is_a_failure(cfg):
    authorize = {"job": "authorize", "step": "create command"}
    for error in (
        "No server is currently available to service your request. Sorry about that.",
        "Not Found - https://docs.github.com/rest/reactions/reactions#create-reaction-for-an-issue-comment",
    ):
        assert hv.is_refusal(cfg, authorize, "", error) is None
    # with no reason of its own, the authorize job still means refused
    assert (
        hv.is_refusal(cfg, authorize, "", "Process completed with exit code 1.")
        == "job:authorize"
    )
    assert hv.is_refusal(cfg, authorize, "", None) == "job:authorize"


def _source_messages() -> list[str]:
    """Every ::error message in MWF's workflows and actions, its shell and
    expression variables replaced by a sample value."""
    out = []
    for p in (ROOT / ".github").rglob("*"):
        if p.suffix not in (".yml", ".yaml", ".sh", ".py") or not p.is_file():
            continue
        for m in re.finditer(r"::error ?::([^\"\n]*)", p.read_text("utf-8", "replace")):
            msg = re.sub(r"\$\{\{[^}]*\}\}", "u1", m.group(1))
            msg = re.sub(r"\$\(\([^)]*\)\)|\$\{[^}]*\}|\$[A-Za-z_]\w*", "1", msg)
            out.append(msg.strip())
    return out


def test_every_refusal_message_is_one_a_workflow_prints(cfg):
    messages = _source_messages()
    for reason, regex in cfg.refusal_errors:
        if reason == "not_operator":  # printed by github/command, not by MWF
            continue
        assert any(regex.search(m) for m in messages), reason


def test_rederive_replaces_capacity_and_corrects_refusals(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(
        hv.Store, "commit_push", lambda self, _msg: (self.flush(), True)
    )
    root = tmp_path / "store"
    unshelve = _rec(
        3,
        "control-instance.yml",
        "failure",
        failed_job="control",
        failed_step="Control instance",
        error_line="Process completed with exit code 1.",
        run_started_at="2026-11-10T16:20:02Z",
    )
    unshelve["command"] = "/unshelve"
    unshelve["source"]["kind"] = "command"
    unshelve["capacity"] = {
        "verdict": "no_capacity",
        "host_tried": False,
    }  # #416's shape
    limit = _rec(
        4,
        "create-instance.yml",
        "failure",
        failed_job="create",
        failed_step="Check quota",
        error_line="User teleaslamellatus has 2/2 instances",
    )
    limit["source"]["kind"] = "command"
    github = _rec(
        5,
        "create-instance.yml",
        "refused",
        failed_job="authorize",
        failed_step="create command",
        error_line="No server is currently available to service your request.",
    )
    github["id"] = "instances-5-1"
    github["refusal_reason"] = "job:authorize"
    github["signature"] = None
    github["source"]["kind"] = "command"
    out = root / "outcomes/2026/11/09"
    out.mkdir(parents=True)
    (out / "instances.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in (unshelve, limit, github))
    )
    inc = root / "incidents/2026/11/instances-3-1-0"
    inc.mkdir(parents=True)
    (inc / "incident.json").write_text(json.dumps(unshelve))
    (inc / "job.log.gz").write_bytes(
        _gz(_log("  COMMAND: /unshelve") + UNSHELVE_NO_HOST)
    )
    (inc / "failed-step.log").write_text(UNSHELVE_NO_HOST)
    assert hv.rederive(cfg, root, dry_run=False) == 0
    lines = [json.loads(x) for x in (out / "instances.jsonl").read_text().splitlines()]
    new = json.loads((inc / "incident.json").read_text())
    assert lines[0] == new
    assert new["source"]["error_line"].startswith("no g3.xl capacity on Jetstream2")
    assert new["capacity"]["cause"] == "no_host"
    assert "verdict" not in new["capacity"]
    assert (lines[1]["result"], lines[1]["refusal_reason"]) == (
        "refused",
        "user_instance_limit",
    )
    assert lines[1]["capacity"] is None
    assert (lines[2]["result"], lines[2]["refusal_reason"]) == ("failure", None)
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert hv.rederive(cfg, root, dry_run=False) == 0
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == after


def test_rederive_finds_a_reason_above_the_stored_tail(cfg):
    rec = _rec(
        4,
        "control-instance.yml",
        "failure",
        failed_job="control",
        failed_step="Control instance",
        error_line="Process completed with exit code 1.",
    )
    rec["source"]["kind"] = "command"
    whole = _log(
        "##[error]Maximum wait time (300 seconds) exceeded.",
        EXIT,
        "##[error]Could not add the 'failure' outcome reaction to comment 1.",
    )
    tail = _log(*[f"poll {i}" for i in range(5)], EXIT)
    new = hv.rederive_record(cfg, rec, whole, tail)
    assert new["source"]["error_line"] == "Maximum wait time (300 seconds) exceeded."


def test_nova_evidence_needs_the_run_start_and_a_request_of_this_run():
    # no run start: the diagnostics block cannot be tied to this run
    cap = hv.capacity_of(
        PROD_UNSHELVE + UNSHELVE_NO_HOST,
        "no g3.xl capacity on Jetstream2 (unshelve request req-5706c9ed-304e-4c0f-b940-b31561cd2255 failed at scheduling).",
        "/unshelve",
        None,
        "g3.xl",
    )
    assert (cap["evidence"], cap["fault"]) == ("workflow", None)
    # every Nova request predates the run: the fault is not this run's
    cap = hv.capacity_of(
        CREATE_HOSTS_FAILED,
        "No capacity available for flavor g3.large",
        "/create",
        "2026-11-03T00:00:00Z",
        "g3.large",
    )
    assert (cap["evidence"], cap["fault"], cap["cause"]) == ("none", None, "unknown")


# --- error_detail: a failed step that printed no error line of its own ------------------

# Instances run 43031951898 (update-request-status-label, 2026-11-11): the step's
# reason is plain output; its only error line is the runner's exit code.
STATUS_LABEL_GRAPHQL = _log(
    "##[group]Run python update_labels.py",
    '\x1b[36;1mfor issue in $(gh issue list ...); do echo "::error ::never printed"; done\x1b[0m',
    "shell: /usr/bin/bash -e {0}",
    "env:",
    "  GH_TOKEN: ***",
    "##[endgroup]",
    "Updating issue 231 adding label [status:shelved_offloaded] and removing labels []",
    "https://github.com/MorphoCloud/Instances/issues/231",
    "",
    "Updating issue 230 adding label [status:shelved_offloaded] and removing labels []",
    "failed to update https://github.com/MorphoCloud/Instances/issues/230: GraphQL: Something went wrong while executing your query on 2026-11-11T13:46:13Z.",
    "failed to update 1 issue",
    EXIT,
)
# Instances run 43044770233: the same step, a 502 from GitHub.
STATUS_LABEL_502 = _log(
    "Updating issue 254 adding label [status:shelved_offloaded] and removing labels []",
    'failed to update https://github.com/MorphoCloud/Instances/issues/254: non-200 OK status code: 502 Bad Gateway body: "<html>"',
    "failed to update 1 issue",
    EXIT,
)


def test_error_detail_is_the_steps_last_output_before_the_exit_line():
    detail = hv.error_detail(STATUS_LABEL_GRAPHQL)
    assert detail[-2].startswith(
        "failed to update https://github.com/MorphoCloud/Instances/issues/230: GraphQL: Something went wrong"
    )
    assert detail[-1] == "failed to update 1 issue"
    assert len(detail) == hv.DETAIL_LINES
    assert not any(
        "::error" in x or x.startswith(("env:", "shell:", "GH_TOKEN")) for x in detail
    )
    assert "502 Bad Gateway" in hv.error_detail(STATUS_LABEL_502)[-2]


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (None, None),
        ("", None),
        (_log("all good"), None),  # no exit-code line
        (_log("##[endgroup]", EXIT), None),  # nothing printed
        (_log("x" * 500, EXIT), ["x" * hv.DETAIL_CHARS]),
    ],
)
def test_error_detail_edges(text, want):
    assert hv.error_detail(text) == want


def test_error_detail_only_when_the_error_line_is_the_exit_code():
    assert hv.needs_error_detail("failure", "Process completed with exit code 1.")
    assert hv.needs_error_detail("failure", None)
    assert not hv.needs_error_detail(
        "failure", "No capacity available for flavor g3.xl"
    )
    assert not hv.needs_error_detail("success", None)
    assert not hv.needs_error_detail("refused", "Process completed with exit code 1.")


def test_rederive_records_error_detail_once(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(
        hv.Store, "commit_push", lambda self, _msg: (self.flush(), True)
    )
    root = tmp_path / "store"
    sweep = _rec(
        6,
        "update-request-status-label.yml",
        "failure",
        failed_job="update-request-status-label",
        failed_step="Update issues",
        error_line="Process completed with exit code 1.",
    )
    sweep["command"] = None
    out = root / "outcomes/2026/11/09"
    out.mkdir(parents=True)
    (out / "instances.jsonl").write_text(json.dumps(sweep) + "\n")
    inc = root / "incidents/2026/11/instances-6-1-0"
    inc.mkdir(parents=True)
    (inc / "incident.json").write_text(json.dumps(sweep))
    (inc / "job.log.gz").write_bytes(_gz(STATUS_LABEL_GRAPHQL))
    (inc / "failed-step.log").write_text(STATUS_LABEL_GRAPHQL)
    assert hv.rederive(cfg, root, dry_run=False) == 0
    line = json.loads((out / "instances.jsonl").read_text())
    assert line["source"]["error_line"] == "Process completed with exit code 1."
    assert line["source"]["error_detail"][-1] == "failed to update 1 issue"
    assert line == json.loads((inc / "incident.json").read_text())
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert hv.rederive(cfg, root, dry_run=False) == 0
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == after


def test_a_harvested_failure_carries_error_detail_and_rederive_agrees(
    tmp_path, cfg, monkeypatch
):
    monkeypatch.setattr(
        hv.Store, "commit_push", lambda self, _msg: (self.flush(), True)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("0_update-request-status-label.txt", STATUS_LABEL_GRAPHQL)
        zf.writestr(
            "update-request-status-label/3_Update issues.txt", STATUS_LABEL_GRAPHQL
        )
    failed = {
        "job": "update-request-status-label",
        "step": "Update issues",
        "number": 3,
        "conclusion": "failure",
    }
    whole, tail, error = hv.assemble_log(buf.getvalue(), failed)
    h = hv.Harvester.__new__(hv.Harvester)
    h.cfg, h.repo, h.short, h.prefix = (
        cfg,
        "MorphoCloud/Instances",
        "instances",
        "instance-",
    )
    h.store = hv.Store(tmp_path / "store", "instances", dry_run=False)
    h.redactor = SimpleNamespace(text=lambda t: (t, 0), email_hash="h")
    h.feeds = SimpleNamespace(access=list, github=list)
    h.dispatches = hv.Dispatches([])
    h.backfill, h.unmapped, h._issues = False, set(), {}
    h.runs_recorded = h.incidents_recorded = 0
    h.fetch_detail = lambda _id, _att: {
        "jobs": [
            {
                "name": "update-request-status-label",
                "conclusion": "failure",
                "steps": [
                    {"name": "Update issues", "number": 3, "conclusion": "failure"}
                ],
            }
        ],
        "failed": failed,
        "logtext": whole,
        "step_tail": tail,
        "error_line": error,
        "log": "present",
    }
    run = {
        "id": 43031951898,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "failure",
        "path": ".github/workflows/update-request-status-label.yml",
        "name": "Update Request Status Label",
        "event": "workflow_dispatch",
        "actor": {"login": "morphocloud-workflow-app[bot]"},
        "triggering_actor": {"login": "morphocloud-workflow-app[bot]"},
        "display_title": "Update Request Status Label",
        "created_at": "2026-11-11T13:45:01Z",
        "run_started_at": "2026-11-11T13:45:01Z",
        "updated_at": "2026-11-11T13:46:20Z",
        "head_sha": "x",
        "html_url": "u",
    }
    assert h.record(run)
    line = json.loads(
        (tmp_path / "store/outcomes/2026/11/11/instances.jsonl").read_text()
    )
    assert line["source"]["error_line"] == "Process completed with exit code 1."
    assert "GraphQL: Something went wrong" in line["source"]["error_detail"][-2]
    h.store.flush()
    hv.rederive(cfg, tmp_path / "store", dry_run=False)
    again = json.loads(
        (tmp_path / "store/outcomes/2026/11/11/instances.jsonl").read_text()
    )
    assert again["source"]["error_detail"] == line["source"]["error_detail"]


# --- storage usage (INCIDENT_STORE_PLAN.md "Storage usage (daily snapshot, weekly report)") ---

GIB = 2**30
MON_1300 = hv.parse_ts("2026-11-23T13:00:00Z")  # Monday of ISO week 2026-W48


def _share(gid, used_gb, start="2026-10-01", usage_at="2026-11-23T12:59:00Z", **kw):
    return {
        "github_id": gid,
        "state": "ready",
        "used_bytes": None if used_gb is None else int(used_gb * GIB),
        "size_bytes": 100 * GIB,
        "usage_at": usage_at,
        "start": start,
        "end_date": "2027-01-29",
        "extensions": 0,
        **kw,
    }


def _usage_h(tmp_path, cfg, monkeypatch, replies):
    h = _jh(tmp_path, cfg, [])
    h.src = {"short": "instances", "storage_usage": True}
    h.dry_run = False
    calls = []

    def fake(previous=0):
        calls.append(previous)
        r = replies.pop(0)
        return (None, r) if isinstance(r, str) else ({"schema": 1, "shares": r}, None)

    monkeypatch.setattr(hv, "portal_usage", fake)
    return h, calls


def _store_lines(tmp_path, rel):
    p = tmp_path / "store" / rel
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_usage_day_is_due_from_1300_utc_each_day():
    assert hv.usage_due_day(MON_1300 - 1) is None
    assert hv.usage_due_day(MON_1300) == "2026-11-23"
    assert hv.usage_due_day(MON_1300 + 86400) == "2026-11-24"  # Tuesday 13:00
    assert hv.usage_due_day(MON_1300 + 86400 - 3601) is None  # Tuesday 12:59:59
    assert hv.iso_week(MON_1300 + 6 * 86400) == "2026-W48"  # Sunday: still this week
    assert hv.iso_week(hv.parse_ts("2027-01-04T13:00:00Z")) == "2027-W01"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('{"schema": 1, "shares": [{"github_id": 1', "not JSON"),  # truncated
        ("", "not JSON"),
        ('{"schema": 2, "shares": []}', "unknown schema"),
        ('{"schema": 1}', "no shares list"),
        (
            '{"schema": 1, "shares": [{"github_id": true, "start": "2026-11-01"}]}',
            "bad row",
        ),
        (
            '{"schema": 1, "shares": [{"github_id": 5, "used_bytes": "1", "start": "2026-11-01"}]}',
            "bad row",
        ),
        ('{"schema": 1, "shares": [{"github_id": 5}]}', "bad row"),
    ],
)
def test_a_bad_usage_reply_is_a_failed_attempt(text, why):
    doc, err = hv.validate_usage(text)
    assert doc is None
    assert err.startswith(why)


def test_a_good_usage_reply_passes():
    doc, err = hv.validate_usage(
        json.dumps({"schema": 1, "at": "x", "shares": [_share(5, 1.5)]})
    )
    assert err is None
    assert doc["shares"][0]["github_id"] == 5  # noqa: PLR2004


def test_a_portal_target_that_is_not_user_at_host_is_refused(tmp_path):
    f = tmp_path / "portal_target"
    f.write_text("-oProxyCommand=evil host\n")
    assert hv.portal_usage(f) == (None, "portal target is not user@host")
    assert hv.portal_usage(tmp_path / "missing")[1].startswith("no portal target")


def test_storage_usage_runs_only_where_the_source_asks_for_it(
    tmp_path, cfg, monkeypatch
):
    h, calls = _usage_h(tmp_path, cfg, monkeypatch, [])
    h.src = {"short": "other"}
    assert h.storage_usage(MON_1300) is None
    assert calls == []
    assert cfg.raw["sources"]["MorphoCloud/Instances"]["storage_usage"] is True


def test_storage_usage_takes_each_day_once_and_keeps_the_final_use(
    tmp_path, cfg, monkeypatch
):
    week1 = [_share(1, 40), _share(2, 3), _share(3, None, usage_at=None),
             _share(4, 90, usage_at="2026-11-21T10:00:00Z")]  # fmt: skip
    week2 = [_share(1, 45, usage_at="2026-11-30T12:00:00Z"),
             _share(3, 2, usage_at="2026-11-30T12:00:00Z")]  # fmt: skip
    h, calls = _usage_h(tmp_path, cfg, monkeypatch, [week1, week2])
    assert h.storage_usage(MON_1300 - 60) == "not due"
    assert calls == []
    assert h.storage_usage(MON_1300 + 120) == "took 2026-11-23: 4 shares, 0 gone"
    assert h.storage_usage(MON_1300 + 420) == "taken 2026-11-23"
    assert len(calls) == 1
    rows = _store_lines(tmp_path, "storage/2026/11/23.jsonl")
    assert [(r["github_id"], r["stale"]) for r in rows] == [
        (1, False),
        (2, False),
        (3, True),
        (4, True),
    ]
    assert {(r["week"], r["day"]) for r in rows} == {("2026-W48", "2026-11-23")}
    assert rows[0]["schema"] == 1
    assert "login" not in json.dumps(rows)
    assert h.storage_usage(MON_1300 + 86400) == "took 2026-11-24: 2 shares, 2 gone"
    final = _store_lines(tmp_path, "storage/final.jsonl")
    assert [(r["github_id"], r["day"], r["gone_by"]) for r in final] == [
        (2, "2026-11-23", "2026-11-24T13:00:00Z"),
        (4, "2026-11-23", "2026-11-24T13:00:00Z"),
    ]
    assert (tmp_path / "store/storage/report.md").exists()
    st = h.store.read_json("state/storage-usage.json")
    assert (st["day"], st["week"]) == ("2026-11-24", "2026-W48")


def test_a_failed_usage_call_leaves_the_day_untaken(tmp_path, cfg, monkeypatch):
    h, calls = _usage_h(
        tmp_path, cfg, monkeypatch, ["Connection timed out", [_share(1, 4)]]
    )
    with pytest.raises(RuntimeError, match="portal usage: Connection timed out"):
        h.storage_usage(MON_1300 + 60)
    assert h.store.read_json("state/storage-usage.json") is None
    assert not (tmp_path / "store/storage").exists()
    assert h.storage_usage(MON_1300 + 360).startswith("took 2026-11-23")


def test_a_snapshot_already_in_the_store_is_not_taken_twice(tmp_path, cfg, monkeypatch):
    h, calls = _usage_h(tmp_path, cfg, monkeypatch, [[_share(1, 4)]])
    h.storage_usage(MON_1300)
    (tmp_path / "store/state/storage-usage.json").unlink()  # the state write was lost
    assert h.storage_usage(MON_1300 + 3600) == "taken 2026-11-23"
    assert len(calls) == 1
    assert len(_store_lines(tmp_path, "storage/2026/11/23.jsonl")) == 1


def test_usage_figures_leave_stale_and_new_shares_out():
    taken = "2026-11-23T13:00:00Z"
    rows = hv.usage_rows(
        {"shares": [
            _share(1, 2), _share(2, 8), _share(3, 50), _share(4, 85), _share(5, 99),
            _share(6, 0.1, start="2026-11-20"),  # new: not in the low counts
            _share(7, None, usage_at=None, size_bytes=None),  # never measured: not "under 5 GB"
            _share(8, 1, usage_at="2026-11-20T00:00:00Z"),  # stale
        ]},
        "2026-W48",
        taken,
    )  # fmt: skip
    f = hv.usage_figures(rows)
    assert (f["shares"], f["measured"], f["stale"], f["new"]) == (8, 6, 2, 1)
    assert (f["over80"], f["at95"], f["under5"], f["under10"]) == (2, 1, 1, 2)
    assert f["median"] == int(8 * GIB)
    assert f["p90"] == int(99 * GIB)
    assert f["size_total"] == 7 * 100 * GIB  # the never-measured share has no size yet


def test_the_report_shows_no_figures_for_a_group_under_three():
    taken = "2026-11-23T13:00:00Z"
    two = hv.usage_rows({"shares": [_share(1, 40), _share(2, 60)]}, "2026-W48", taken)
    text = hv.usage_report({"2026-W48": two}, [], taken)
    week_line = next(x for x in text.splitlines() if x.startswith("| 2026-W48"))
    assert "fewer than 3" in week_line
    assert "40.0" not in week_line
    assert "60.0" not in week_line
    many = hv.usage_rows(
        {"shares": [_share(i, 10 * i) for i in range(1, 5)]}, "2026-W48", taken
    )
    text = hv.usage_report({"2026-W48": many}, [], taken)
    week_line = next(x for x in text.splitlines() if x.startswith("| 2026-W48"))
    assert week_line.startswith("| 2026-W48 | 4 | 20.0 | 40.0 |")
    assert "| 31-60 | 4 |" in text  # 53 days since 2026-10-01


def test_every_workflow_is_listed_in_incident_sources(cfg):
    """A workflow missing from incident-sources.yml is recorded as kind `other`
    and puts an error in every cycle (2026-11-24: delete-long-shelved.yml)."""
    workflows = {p.name for p in (ROOT / ".github" / "workflows").glob("*.yml")}
    assert workflows - set(cfg.kinds) == set()


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"start": "2026-13-45"}, "bad row"),
        ({"end_date": "soon"}, "bad row"),
        ({"usage_at": "yesterday"}, "bad row"),
        ({"used_bytes": -1}, "bad row"),
        ({"state": "expired"}, "bad row"),
    ],
)
def test_a_usage_row_with_a_bad_field_is_refused(change, why):
    text = json.dumps({"schema": 1, "shares": [_share(5, 1, **change)]})
    doc, err = hv.validate_usage(text)
    assert doc is None
    assert err.startswith(why)


def test_duplicate_ids_and_an_empty_list_after_a_full_snapshot_are_refused():
    dup = json.dumps({"schema": 1, "shares": [_share(5, 1), _share(5, 2)]})
    assert hv.validate_usage(dup) == (None, "duplicate github_id")
    empty = json.dumps({"schema": 1, "shares": []})
    assert hv.validate_usage(empty, previous=40) == (
        None,
        "empty shares list after a snapshot of 40",
    )
    assert hv.validate_usage(empty)[1] is None  # a portal with no shares yet


def test_ssh_words_stay_out_of_the_store(tmp_path, monkeypatch):
    f = tmp_path / "portal_target"
    f.write_text("mcrunner@10.9.8.7\n")
    monkeypatch.setattr(
        hv.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=255, stdout="", stderr="ssh: connect to host 10.9.8.7 port 22"
        ),
    )
    doc, err = hv.portal_usage(f)
    assert doc is None
    assert "10.9.8.7" not in err


def test_final_use_is_derived_so_a_crash_between_writes_loses_nothing(
    tmp_path, cfg, monkeypatch
):
    h, calls = _usage_h(tmp_path, cfg, monkeypatch, [[_share(1, 4), _share(2, 9)]])
    h.storage_usage(MON_1300)
    # day 2's snapshot is in the store, but the cycle died before the rest
    day = tmp_path / "store/storage/2026/11/24.jsonl"
    day.write_text(
        json.dumps(
            hv.usage_rows(
                {"shares": [_share(1, 5)]}, "2026-W48", "2026-11-24T13:00:00Z"
            )[0]
        )
        + "\n"
    )
    assert h.storage_usage(MON_1300 + 86400 + 300) == "taken 2026-11-24"
    assert len(calls) == 1
    final = _store_lines(tmp_path, "storage/final.jsonl")
    assert [(r["github_id"], r["gone_by"]) for r in final] == [
        (2, "2026-11-24T13:00:00Z")
    ]
    assert h.store.read_json("state/storage-usage.json")["day"] == "2026-11-24"
    h.storage_usage(MON_1300 + 86400 + 600)
    assert len(_store_lines(tmp_path, "storage/final.jsonl")) == 1  # never repeated


def test_the_previous_snapshot_count_goes_to_the_portal_call(
    tmp_path, cfg, monkeypatch
):
    h, calls = _usage_h(
        tmp_path, cfg, monkeypatch, [[_share(1, 4), _share(2, 9)], [_share(1, 5)]]
    )
    h.storage_usage(MON_1300)
    h.storage_usage(MON_1300 + 86400)
    assert calls == [0, 2]


def test_a_state_from_the_weekly_build_counts_as_no_day_taken(
    tmp_path, cfg, monkeypatch
):
    h, calls = _usage_h(tmp_path, cfg, monkeypatch, [[_share(1, 4)]])
    h.store.write_json(
        "state/storage-usage.json",
        {"week": "2026-W48", "taken_at": "2026-11-23T13:00:00Z"},
    )
    assert h.storage_usage(MON_1300 + 86400).startswith("took 2026-11-24")


def test_the_weekly_report_uses_the_latest_snapshot_of_each_week(tmp_path):
    days = ("2026-11-23", "2026-11-26", "2026-11-29", "2026-11-30")
    snaps = {}
    for i, d in enumerate(days):
        at = f"{d}T13:00:00Z"
        snaps[at] = hv.usage_rows(
            {"shares": [_share(1, 10 + i)]}, hv.iso_week(hv.parse_ts(at)), at
        )
    weeks = hv.usage_snapshots(tmp_path, snaps)
    assert {w: rows[0]["taken_at"] for w, rows in weeks.items()} == {
        "2026-W48": "2026-11-29T13:00:00Z",  # Sunday: the last of W48
        "2026-W49": "2026-11-30T13:00:00Z",
    }


def test_final_rows_across_weekly_and_daily_files(tmp_path):
    weekly = hv.usage_rows(
        {"shares": [_share(1, 4), _share(2, 9)]}, "2026-W48", "2026-11-23T13:05:00Z"
    )
    daily1 = hv.usage_rows(
        {"shares": [_share(1, 5), _share(2, 9)]}, "2026-W48", "2026-11-28T13:00:00Z"
    )
    daily2 = hv.usage_rows(
        {"shares": [_share(1, 6)]}, "2026-W48", "2026-11-29T13:00:00Z"
    )
    for rows in (daily1, daily2):
        for r in rows:
            r["day"] = r["taken_at"][:10]
    store = tmp_path / "storage" / "2026" / "11"
    store.mkdir(parents=True)
    for rows in (weekly, daily1, daily2):
        d = rows[0]["taken_at"][8:10]
        (store / f"{d}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    finals = hv.usage_finals(hv.usage_all_snapshots(tmp_path))
    assert [(r["github_id"], r["taken_at"], r["gone_by"]) for r in finals] == [
        (2, "2026-11-28T13:00:00Z", "2026-11-29T13:00:00Z")
    ]


def _week(week, taken, shares):
    return hv.usage_rows({"shares": shares}, week, taken)


def test_a_share_that_comes_back_has_no_final_row_and_each_share_has_one():
    w = {
        "2026-W48": _week(
            "2026-W48", "2026-11-23T13:00:00Z", [_share(1, 4), _share(2, 9)]
        ),
        "2026-W49": _week(
            "2026-W49", "2026-11-30T13:00:00Z", [_share(2, 9)]
        ),  # 1 missing
        "2026-W50": _week(
            "2026-W50", "2026-12-07T13:00:00Z", [_share(1, 5), _share(2, 9)]
        ),
        "2026-W51": _week("2026-W51", "2026-12-14T13:00:00Z", [_share(1, 6)]),
    }
    final = hv.usage_finals(w)
    assert [(r["github_id"], r["week"], r["gone_by"]) for r in final] == [
        (2, "2026-W50", "2026-12-14T13:00:00Z")
    ]  # share 1 is back (alive), share 2 once at its last departure


def test_final_figures_use_the_last_known_row_even_if_stale():
    taken = "2026-11-23T13:00:00Z"
    stale = [_share(i, 30, usage_at="2026-11-10T00:00:00Z") for i in range(1, 4)]
    rows = _week("2026-W48", taken, stale)
    assert hv.usage_figures(rows)["measured"] == 0
    assert hv.usage_figures(rows, final=True)["measured"] == 3  # noqa: PLR2004


def test_a_row_without_a_size_is_not_measured():
    rows = _week("2026-W48", "2026-11-23T13:00:00Z", [_share(1, 99, size_bytes=None)])
    f = hv.usage_figures(rows)
    assert f["measured"] == 0
    assert f["over80"] == 0


def test_a_share_extended_later_is_in_the_extended_table_for_every_bin():
    early = _week(
        "2026-W41",
        "2026-10-05T13:00:00Z",
        [_share(i, 10, start="2026-09-20") for i in range(1, 4)],
    )
    later = _week(
        "2026-W48",
        "2026-11-23T13:00:00Z",
        [_share(i, 20, start="2026-09-20", extensions=1) for i in range(1, 4)],
    )
    text = hv.usage_report(
        {"2026-W41": early, "2026-W48": later}, [], "2026-11-23T13:00:00Z"
    )
    plain = text[text.index("### No extension") : text.index("### Extended")]
    extended = text[text.index("### Extended") : text.index("## Final use")]
    assert "| 0-30 | 0 |" in plain
    assert "| 0-30 | 3 |" in extended
    assert "| 61-90 | 3 |" in extended


# --- portal events (INCIDENT_STORE_PHASE1_DESIGN.md, "PR C") ------------------

T0 = 1_764_000_000.0  # 2025-11-24T16:00:00Z


def _ev(i, ts=None, **kw):
    return {"id": i, "ts": T0 + i if ts is None else ts, "github_id": 7, "login": "amm554",
            "action": "login", "detail": f"row {i}", **kw}  # fmt: skip


def _events_h(tmp_path, cfg, monkeypatch, replies, redactor=None):
    """A harvester whose export-events calls answer from `replies`: a list
    of rows (max = the last id, or the cursor) or an error string."""
    h = _jh(tmp_path, cfg, [])
    h.src = {"short": "instances", "portal_events": True}
    if redactor is not None:
        h.redactor = redactor
    calls = []
    table: dict[int, float] = {}

    def fake(since):
        calls.append(since)
        r = replies.pop(0)
        if isinstance(r, str):
            return None, r
        if isinstance(r, dict):
            return r, None
        for e in r:
            table[e["id"]] = e["ts"]
        top = max([e["id"] for e in r] + [since if since in table else 0])
        return {"schema": 1, "max": top, "cursor_ts": table.get(since), "rows": r}, None

    monkeypatch.setattr(hv, "portal_events_call", fake)
    return h, calls


def test_portal_events_ship_by_day_and_move_the_cursor_in_the_store(
    tmp_path, cfg, monkeypatch
):
    late = T0 + 86400
    h, calls = _events_h(tmp_path, cfg, monkeypatch,
                         [[_ev(1), _ev(2, ts=late)], [_ev(3, ts=late)], []])  # fmt: skip
    assert h.portal_events(T0 + 100) == "db 1: 2 rows to 2 (top 2)"
    assert h.portal_events(T0 + 400) == "db 1: 1 rows to 3 (top 3)"
    assert h.portal_events(T0 + 700) == "db 1: row 3, nothing new"
    assert calls == [0, 2, 3]
    day1 = _store_lines(tmp_path, "portal/2025/11/24.jsonl")
    day2 = _store_lines(tmp_path, "portal/2025/11/25.jsonl")
    assert [r["id"] for r in day1] == [1]
    assert [r["id"] for r in day2] == [2, 3]
    assert day1[0] == {"id": 1, "db": 1, "at": "2025-11-24T16:00:01Z", "github_id": 7,
                       "login": "amm554", "action": "login", "detail": "row 1"}  # fmt: skip
    state = json.loads((tmp_path / "store" / hv.EVENTS_STATE).read_text())
    assert (state["cursor"], state["db"], state["cursor_ts"]) == (3, 1, late)


def test_portal_events_run_only_where_the_source_asks(tmp_path, cfg, monkeypatch):
    h, calls = _events_h(tmp_path, cfg, monkeypatch, [])
    h.src = {"short": "instances"}
    assert h.portal_events(T0) is None
    assert calls == []


def test_a_failing_export_is_named_only_after_two_hours(tmp_path, cfg, monkeypatch):
    h, _ = _events_h(
        tmp_path, cfg, monkeypatch, ["ssh exit 255", "ssh exit 255", [_ev(1)]]
    )
    assert h.portal_events(T0) == "failed: ssh exit 255"
    assert h.errors == []
    assert h.portal_events(T0 + hv.EVENTS_DOWN + 1) == "failed: ssh exit 255"
    assert h.errors == [
        "portal events unreadable since 2025-11-24T16:00:00Z: ssh exit 255"
    ]
    h.portal_events(T0 + hv.EVENTS_DOWN + 300)
    assert "portal_events_down_since" not in h.local.data


@pytest.mark.parametrize("rebuilt", ["shorter", "regrown"])
def test_a_rebuilt_portal_database_starts_a_new_generation_from_row_0(
    tmp_path, cfg, monkeypatch, rebuilt
):
    after = (
        {
            "schema": 1,
            "max": 1,
            "cursor_ts": None,
            "rows": [],
        }  # fewer rows than the cursor
        if rebuilt == "shorter"
        else {
            "schema": 1,
            "max": 9,
            "cursor_ts": T0 + 5000,
            "rows": [_ev(3, ts=T0 + 5001)],
        }
    )
    h, calls = _events_h(
        tmp_path, cfg, monkeypatch, [[_ev(1), _ev(2)], after, [_ev(1, ts=T0 + 9000)]]
    )
    h.portal_events(T0 + 100)
    assert h.portal_events(T0 + 400) == "db 2: restarted"
    assert h.portal_events(T0 + 700) == "db 2: 1 rows to 1 (top 1)"
    assert calls == [0, 2, 0]
    lines = _store_lines(tmp_path, "portal/2025/11/24.jsonl")
    assert [(r.get("id"), r["db"], r["action"]) for r in lines] == [
        (1, 1, "login"),
        (2, 1, "login"),
        (None, 2, "harvester-portal-db-restarted"),
        (1, 2, "login"),
    ]


def test_portal_event_details_are_redacted_in_one_pass(tmp_path, cfg, monkeypatch):
    token = "ghp_" + "A" * 36
    rows = [
        _ev(1, detail=f"push failed: {token}"),
        _ev(2, detail="line one\nline two"),
        _ev(3, detail=None),
    ]
    h, _ = _events_h(
        tmp_path, cfg, monkeypatch, [rows], redactor=hv.Redactor(SED, None)
    )
    passes = []
    real = h.redactor.text
    h.redactor = SimpleNamespace(text=lambda t: (passes.append(t), real(t))[1])
    h.portal_events(T0 + 100)
    got = _store_lines(tmp_path, "portal/2025/11/24.jsonl")
    assert [r["detail"] for r in got] == [
        "push failed: [token]",
        "line one\nline two",
        None,
    ]
    assert len(passes) == 1
    assert token not in (tmp_path / "store/portal/2025/11/24.jsonl").read_text()


def test_a_rule_that_spans_values_falls_back_to_one_value_at_a_time(
    tmp_path, cfg, monkeypatch
):
    rows = [
        _ev(1, detail="-----BEGIN OPENSSH PRIVATE KEY-----\nabc"),
        _ev(2, detail="after"),
    ]
    h, _ = _events_h(
        tmp_path, cfg, monkeypatch, [rows], redactor=hv.Redactor(SED, None)
    )
    h.portal_events(T0 + 100)
    got = _store_lines(tmp_path, "portal/2025/11/24.jsonl")
    assert [r["detail"] for r in got] == ["[private-key]\n[private-key]", "after"]


@pytest.mark.parametrize(
    ("doc", "why"),
    [
        ("not json", "not JSON"),
        ({"schema": 2, "max": 0, "rows": []}, "unknown schema"),
        ({"schema": 1, "max": "3", "rows": []}, "bad max or rows"),
        ({"schema": 1, "max": 3, "cursor_ts": "x", "rows": []}, "bad cursor_ts"),
        (
            {"schema": 1, "max": 3, "rows": [_ev(2), _ev(1)]},
            "a bad row",
        ),  # not ascending
        ({"schema": 1, "max": 3, "rows": [_ev(4)]}, "a bad row"),  # past max
        ({"schema": 1, "max": 3, "rows": [_ev(1, detail=5)]}, "a bad row"),
        ({"schema": 1, "max": 3, "rows": [_ev(1, id=True)]}, "a bad row"),
    ],
)
def test_a_bad_export_reply_is_refused(doc, why):
    text = doc if isinstance(doc, str) else json.dumps(doc)
    assert hv.validate_events(text, 0) == (None, f"export-events: {why}")


def test_a_good_export_reply_passes():
    doc = {"schema": 1, "max": 3, "cursor_ts": T0, "rows": [_ev(2), _ev(3)]}
    assert hv.validate_events(json.dumps(doc), 1) == (doc, None)


def test_export_events_goes_through_the_gate_with_the_cursor(tmp_path, monkeypatch):
    f = tmp_path / "portal_target"
    f.write_text("mcrunner@10.9.8.7\n")
    monkeypatch.setattr(hv, "USAGE_TARGET", f)
    seen = []

    def run(cmd, **_k):
        seen.append(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"schema": 1, "max": 0, "rows": []}),
            stderr="",
        )

    monkeypatch.setattr(hv.subprocess, "run", run)
    assert hv.portal_events_call(12)[1] is None
    assert seen[0][-3:] == ["mcrunner@10.9.8.7", "export-events", "12"]


def test_the_production_source_reads_portal_events():
    sources = hv.yaml.safe_load((ROOT / "incident-sources.yml").read_text("utf-8"))[
        "sources"
    ]
    src = sources["MorphoCloud/Instances"]
    assert src.get("portal_events") is True


def test_a_missing_cursor_row_is_an_error_not_a_restart(tmp_path, cfg, monkeypatch):
    gone = {"schema": 1, "max": 5, "cursor_ts": None, "rows": [_ev(3), _ev(4), _ev(5)]}
    h, calls = _events_h(tmp_path, cfg, monkeypatch, [[_ev(1), _ev(2)], gone, gone])
    h.portal_events(T0 + 100)
    assert h.portal_events(T0 + 400) == "failed: cursor row missing"
    assert h.errors == [
        "portal events: audit row 2 is missing (top row 5); rows deleted?"
    ]
    h.portal_events(T0 + 700)
    assert calls == [0, 2, 2]  # the cursor stays
    assert [r["id"] for r in _store_lines(tmp_path, "portal/2025/11/24.jsonl")] == [
        1,
        2,
    ]


# --- admin dashboard (INCIDENT_STORE_PLAN.md "Admin dashboard") ----------------

SID = "0955d469-2bbc-451b-8c5e-d1033dba7f59"
DT0 = hv.parse_ts("2026-11-28T10:00:00Z")


def _desk_out(uuid=SID, conns=(), before="Welcome to Ubuntu\n"):
    return (
        before
        + "MC-DESK-BEGIN\n"
        + f"uuid={uuid}\n"
        + "MC-DESK-SS\n"
        + "".join(f"0      72     {c}\n" for c in conns)
        + "MC-DESK-END\n"
    )


def test_presence_reply_is_checked():
    good = {"schema": 1, "at": "2026-11-28T10:00:00Z",
            "rows": [{"github_id": 7, "since": "2026-11-28T09:50:00Z", "last_seen": "2026-11-28T09:59:00Z"}]}  # fmt: skip
    assert hv.validate_presence(json.dumps(good))[1] is None
    for bad in (
        {**good, "schema": 2},
        {**good, "rows": [{"github_id": True, "since": "x", "last_seen": "y"}]},
        {**good, "rows": [{"github_id": 7, "since": "2026-11-28T09:50:00Z"}]},
        {**good, "rows": good["rows"] * 2},  # the same member twice
        {**good, "at": None},
    ):
        assert hv.validate_presence(json.dumps(bad))[0] is None
    assert hv.validate_presence("nope")[1] == "presence: not JSON"


@pytest.mark.parametrize(
    ("props", "done"),
    [
        ({"mcSetup": "complete"}, True),
        ({"mcSetup": "pending", "exoSetup": '{"status": "complete"}'}, False),
        ('exoSetup=\'{"status": "complete"}\'', True),
        ({"exoSetup": '{"status": "running"}'}, False),
        (None, False),
    ],
)
def test_setup_finished_follows_the_portal_runner(props, done):
    assert hv.setup_finished(props) is done


@pytest.mark.parametrize(
    ("peer", "kind"),
    [
        ("172.19.0.2", "web"),  # guacd on Guacamole's compose network (measured)
        ("172.17.0.5", "web"),
        ("127.0.0.1", "turbovnc"),
        ("[::1]", "turbovnc"),
        ("[::ffff:127.0.0.1]", "turbovnc"),
        ("[::1%lo]", "turbovnc"),
        (
            "149.165.150.10",
            "turbovnc",
        ),  # the viewer straight to <ip>:1 (measured, #356)
        ("[2607:f8b0:4005:80b::200e]", "turbovnc"),
        ("10.0.16.5", "other"),  # private, not Docker's range
        ("[2001:db8::1]", "other"),  # documentation range: not global
    ],
)
def test_desktop_kind_from_the_peer_address(peer, kind):
    assert hv.desk_kind(peer) == kind


def test_desktop_output_open_closed_and_the_measured_line():
    measured = "172.17.0.1:5901 172.19.0.2:60394"  # #356, 2026-11-27
    assert hv.parse_desktop(_desk_out(conns=[measured]), SID) == ("open", "web")
    assert hv.parse_desktop(_desk_out(), SID) == ("closed", None)
    assert hv.parse_desktop(_desk_out(conns=["[::1]:5901 [::1]:41234"]), SID) == (
        "open",
        "turbovnc",
    )
    both = _desk_out(conns=["[::1]:5901 [::1]:41234", measured])
    assert hv.parse_desktop(both, SID) == ("open", "web")


@pytest.mark.parametrize(
    "out",
    [
        _desk_out(
            uuid="11111111-2222-3333-4444-555555555555"
        ),  # another server (recycled address)
        _desk_out(uuid="../../etc/passwd"),
        _desk_out().replace("MC-DESK-END\n", ""),
        _desk_out().replace("uuid=", "Traceback (most recent call last):\nuuid="),
        _desk_out(conns=["0 0 172.17.0.1:22 172.19.0.2:1"]),  # not the shape
        _desk_out(conns=["172.17.0.1:22 172.19.0.2:1"]),  # another port
        _desk_out(conns=["172.17.0.1:5901 172.19.0.2:1"] * 51),
        _desk_out() + "x" * (64 * 1024),
    ],
)
def test_desktop_output_that_is_not_exactly_right_is_unknown(out):
    assert hv.parse_desktop(out, SID) == ("unknown", None)


def test_desktop_ssh_call_is_fixed_and_forwards_nothing():
    argv = hv.desk_ssh_argv("149.165.150.75", SID)
    assert argv[:2] == ["ssh", "-T"]
    opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    for want in ("BatchMode=yes", "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes",
                 "StrictHostKeyChecking=accept-new", f"UserKnownHostsFile={hv.DESK_KNOWN_HOSTS / SID}"):  # fmt: skip
        assert want in opts
    assert argv[-2:] == ["exouser@149.165.150.75", hv.DESK_COMMAND]
    assert "{" not in hv.DESK_COMMAND.replace(
        "'( sport = :5901 )'", ""
    )  # nothing formatted in


def test_a_bad_server_id_is_never_used_as_a_file_name(monkeypatch):
    monkeypatch.setattr(hv, "server_address", lambda _i: pytest.fail("looked up"))
    assert hv.check_desktop("../x", time.time() + 60) == ("unknown", None)


def test_member_instances_are_active_finished_and_named():
    done = {"mcSetup": "complete"}
    servers = [
        {
            "Name": "instance-356",
            "Status": "ACTIVE",
            "ID": SID,
            "Properties": done,
            "Flavor": "g3.large",
        },
        {
            "Name": "instance-357",
            "Status": "SHELVED_OFFLOADED",
            "ID": SID,
            "Properties": done,
        },
        {
            "Name": "instance-358",
            "Status": "ACTIVE",
            "ID": SID,
            "Properties": {"mcSetup": "pending"},
        },
        {
            "Name": "legacy-instance-270",
            "Status": "ACTIVE",
            "ID": SID,
            "Properties": done,
        },
        {"Name": "mc-portal", "Status": "ACTIVE", "ID": SID, "Properties": done},
        {"Name": "instance-359", "Status": "ACTIVE", "ID": "nope", "Properties": done},
    ]
    assert hv.member_instances(servers, "instance-") == [
        {"id": SID, "issue": 356, "flavor": "g3.large"}
    ]
    # No flavor in the list, or one that is not a plain name: "unknown".
    for flavor in ({}, {"Flavor": None}, {"Flavor": "<b>"}):
        one = [{**servers[0], **flavor}]
        if not flavor:
            del one[0]["Flavor"]
        assert hv.member_instances(one, "instance-")[0]["flavor"] == "unknown"


def _pres(at, rows):
    return {"schema": 1, "at": hv.to_iso(at),
            "rows": [{"github_id": g, "since": hv.to_iso(s), "last_seen": hv.to_iso(seen)} for g, s, seen in rows]}  # fmt: skip


def test_portal_on_and_off_carry_the_visit_times():
    st: dict = {}
    lines = hv.apply_presence(st, _pres(DT0, [(7, DT0 - 200, DT0 - 30)]), DT0)
    assert lines == [{"at": hv.to_iso(DT0 - 200), "github_id": 7, "portal": "on"}]
    assert (
        hv.apply_presence(st, _pres(DT0 + 300, [(7, DT0 - 200, DT0 + 250)]), DT0 + 300)
        == []
    )
    lines = hv.apply_presence(
        st, _pres(DT0 + 900, [(7, DT0 - 200, DT0 + 400)]), DT0 + 900
    )
    assert lines == [{"at": hv.to_iso(DT0 + 400), "github_id": 7, "portal": "off"}]


def test_a_presence_gap_is_unknown_and_never_counted_online():
    st: dict = {}
    hv.apply_presence(st, _pres(DT0, [(7, DT0 - 60, DT0 - 10)]), DT0)
    assert hv.apply_presence(st, None, DT0 + 300) == [
        {"at": hv.to_iso(DT0 + 300), "presence": "unknown"}
    ]
    assert hv.apply_presence(st, None, DT0 + 600) == []  # once
    lines = hv.apply_presence(
        st, _pres(DT0 + 900, [(7, DT0 - 60, DT0 + 880)]), DT0 + 900
    )
    assert lines == [{"at": hv.to_iso(DT0 + 900), "presence": "ok"},
                     {"at": hv.to_iso(DT0 + 900), "github_id": 7, "portal": "on"}]  # fmt: skip
    iv = hv.activity_intervals([{"at": hv.to_iso(DT0 - 60), "github_id": 7, "portal": "on"},
                                {"at": hv.to_iso(DT0 + 300), "presence": "unknown"}, *lines], DT0 + 1200)  # fmt: skip
    assert iv["portal"] == [[7, DT0 - 60, DT0 + 300], [7, DT0 + 900, DT0 + 1200]]


def test_desktop_unknown_only_after_two_misses_dated_at_the_first():
    st: dict = {}
    inst = [{"id": SID, "issue": 356}]
    owners = {356: 7}
    assert hv.apply_desktops(st, inst, {SID: ("open", "web")}, owners, DT0) == [
        {
            "at": hv.to_iso(DT0),
            "issue": 356,
            "github_id": 7,
            "desktop": "open",
            "kind": "web",
        }
    ]
    assert (
        hv.apply_desktops(st, inst, {SID: ("unknown", None)}, owners, DT0 + 300) == []
    )
    assert (
        hv.apply_desktops(st, inst, {SID: ("open", "web")}, owners, DT0 + 600) == []
    )  # one miss: nothing
    hv.apply_desktops(st, inst, {SID: ("unknown", None)}, owners, DT0 + 900)
    lines = hv.apply_desktops(st, inst, {SID: ("unknown", None)}, owners, DT0 + 1200)
    assert lines == [
        {"at": hv.to_iso(DT0 + 900), "issue": 356, "github_id": 7, "desktop": "unknown"}
    ]
    # Then gone from the list: closed after two cycles out of it, dated at
    # the first (the same rule as a running desktop, its own count).
    assert hv.apply_desktops(st, [], {}, owners, DT0 + 1500) == []
    lines = hv.apply_desktops(st, [], {}, owners, DT0 + 1800)
    assert lines == [{"at": hv.to_iso(DT0 + 1500), "issue": 356, "github_id": 7,
                      "desktop": "closed", "why": "not checked (not ACTIVE or setup)"}]  # fmt: skip


def test_a_flap_then_one_failed_check_writes_nothing():
    st: dict = {}
    inst = [{"id": SID, "issue": 356}]
    hv.apply_desktops(st, inst, {SID: ("open", "web")}, {356: 7}, DT0)
    assert hv.apply_desktops(st, [], {}, {}, DT0 + 300) == []  # REBOOT for one cycle
    assert (
        hv.apply_desktops(st, inst, {SID: ("unknown", None)}, {356: 7}, DT0 + 600) == []
    )
    assert st["desktops"]["356"]["result"] == "open"


def test_a_desktop_that_leaves_the_list_closes_after_two_cycles():
    st: dict = {}
    inst = [{"id": SID, "issue": 356}]
    hv.apply_desktops(st, inst, {SID: ("open", "web")}, {356: 7}, DT0)
    assert hv.apply_desktops(st, [], {}, {}, DT0 + 300) == []
    lines = hv.apply_desktops(st, [], {}, {}, DT0 + 600)
    assert [(x["at"], x["desktop"]) for x in lines] == [
        (hv.to_iso(DT0 + 300), "closed")
    ]


def test_a_short_status_flap_neither_closes_nor_reopens_a_desktop():
    st: dict = {}
    inst = [{"id": SID, "issue": 356}]
    hv.apply_desktops(st, inst, {SID: ("open", "web")}, {356: 7}, DT0)
    assert hv.apply_desktops(st, [], {}, {}, DT0 + 300) == []  # REBOOT for one cycle
    assert (
        hv.apply_desktops(st, inst, {SID: ("open", "web")}, {356: 7}, DT0 + 600) == []
    )
    assert st["desktops"]["356"]["since"] == hv.to_iso(DT0)


def test_bounded_run_stops_reading_at_the_cap_and_kills():
    code, out, _ = hv.bounded_run(
        [sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)"],
        20,
        1000,
    )
    assert code is None
    assert len(out) == 1000 + 1  # the cap plus the byte that shows it was passed
    code, out, err = hv.bounded_run(
        [sys.executable, "-c", "print('ok'); import sys; sys.stderr.write('e')"],
        20,
        1000,
    )
    assert (code, out, err) == (0, b"ok\n", b"e")
    code, _, _ = hv.bounded_run(
        [sys.executable, "-c", "import time; time.sleep(30)"], 1, 1000
    )
    assert code is None


def test_online_is_the_portal_or_a_desktop_and_hours_count_overlap_once():
    lines = [
        {"at": hv.to_iso(DT0), "github_id": 7, "portal": "on"},
        {
            "at": hv.to_iso(DT0 + 600),
            "issue": 356,
            "github_id": 7,
            "desktop": "open",
            "kind": "web",
        },
        {
            "at": hv.to_iso(DT0 + 900),
            "github_id": 7,
            "portal": "off",
        },  # portal tab hidden
        {
            "at": hv.to_iso(DT0 + 3600),
            "issue": 356,
            "github_id": 7,
            "desktop": "closed",
        },
        {
            "at": hv.to_iso(DT0 + 100),
            "issue": 400,
            "github_id": 9,
            "desktop": "open",
            "kind": "turbovnc",
        },
        {
            "at": hv.to_iso(DT0 + 1900),
            "issue": 400,
            "github_id": 9,
            "desktop": "unknown",
        },
    ]
    iv = hv.activity_intervals(lines, DT0 + 7200)
    w = hv.window_activity(iv, DT0, DT0 + 7200)
    assert (w["members_online"], w["members_desktop"]) == (2, 2)
    assert w["hours_online"] == round(
        (3600 + 1800) / 3600, 2
    )  # 7: 0..3600 once; 9: 100..1900
    assert w["hours_desktop"] == round((3000 + 1800) / 3600, 2)


def _outcome(  # noqa: PLR0913 — one keyword per outcome field
    created,
    command,
    result,
    capacity=None,
    wf="control-instance.yml",
    sig=None,
    flavor="g3.xl",
):
    return {"command": command, "result": result, "capacity": capacity, "signature": sig,
            "instance": {"flavor": flavor},
            "source": {"created_at": created, "workflow_file": wf}}  # fmt: skip


def test_tallies_count_commands_by_day_and_keep_settled_days(tmp_path):
    root = tmp_path / "store"
    for day, rows in {
        "2026/11/27": [_outcome("2026-11-27T20:00:00Z", "/create", "success"),
                       _outcome("2026-11-27T21:00:00Z", "/create", "failure", {"cause": "no_host"})],
        "2026/12/05": [_outcome("2026-12-05T09:00:00Z", "/delete_instance", "success"),
                       _outcome("2026-12-05T09:30:00Z", "/shelve", "refused")],
    }.items():  # fmt: skip
        (root / "outcomes" / day).mkdir(parents=True)
        (root / "outcomes" / day / "instances.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows)
        )
    now = hv.parse_ts("2026-12-05T12:00:00Z")
    cache: dict = {}
    t = hv.tallies_part(
        root, "instances", {"portal": [], "desktop": []}, now, "2026-11-27", cache
    )
    start, today = t["windows"]["start"], t["windows"]["today"]
    assert [start[k] for k in ("created", "deleted", "failed", "no_capacity")] == [
        1,
        1,
        1,
        1,
    ]
    assert [today[k] for k in ("created", "deleted")] == [0, 1]
    assert "2026-11-27" in cache
    assert "2026-12-05" not in cache  # today is never kept


def test_problem_windows_count_failures_portal_journal_and_platform(tmp_path):
    root = tmp_path / "store"
    now = hv.parse_ts("2026-11-28T12:00:00Z")
    outs = [_outcome("2026-11-28T11:00:00Z", "/unshelve", "failure", sig="unshelve.no_host"),
            _outcome("2026-11-28T11:10:00Z", "/create", "failure", {"cause": "host_failed"}, wf="create-instance.yml"),
            _outcome("2026-11-20T11:10:00Z", "/create", "failure")]  # fmt: skip
    (root / "portal/2026/11").mkdir(parents=True)
    (root / "portal/2026/11/28.jsonl").write_text(
        "".join(json.dumps({"at": "2026-11-28T10:00:00Z", "action": a}) + "\n"
                for a in ("failure-share", "reset-failed", "install-refused", "refused", "login")))  # fmt: skip
    (root / "runner/2026/11/28/mc-portal").mkdir(parents=True)
    (root / "runner/2026/11/28/mc-portal/journal.log").write_text(
        "2026-11-28T09:00:00Z init.scope[1] p3: Failed to start motd-news.service\n"
        "2026-11-28T09:00:01Z cron.service[2] p6: fine\n"
        "# daily summary 2026-11-27: firewall blocks 3\n"
    )
    (root / "platform/2026/11").mkdir(parents=True)
    (root / "platform/2026/11/28.jsonl").write_text(
        json.dumps({"at": "2026-11-28T08:00:00Z", "vm": "x"}) + "\n"
    )
    w = hv.host_problems(
        root, hv.problem_window(outs, now - 86400, now + 1), now - 86400, now + 1
    )
    assert w["failed_by_workflow"] == {
        "control-instance.yml": 1,
        "create-instance.yml": 1,
    }
    assert w["failed_by_signature"] == {"unshelve.no_host": 1, "unclassified": 1}
    assert w["no_capacity"] == [{"cause": "host_failed", "flavor": "g3.xl", "count": 1}]
    assert (w["portal_failures"], w["journal_errors"], w["vm_changes"]) == (
        3,
        {"mc-portal": 1},
        1,
    )


# The portal's schema (MorphoCloudPortal app/admin_dashboard.py DOCUMENT): the
# two must change together; this copy catches the harvester drifting from it.
_C = ("map", "int")
_TALLY = dict.fromkeys(("members_online", "members_desktop", "created", "shelved", "unshelved",
                        "deleted", "failed", "no_capacity"), "int") | {"hours_online": "num", "hours_desktop": "num"}  # fmt: skip
_PW = {"failed_by_workflow": _C, "failed_by_signature": _C, "refused": "int",
       "no_capacity": ("list", {"cause": "name", "flavor": "name", "count": "int"}),
       "portal_failures": "int", "journal_errors": _C, "vm_changes": "int", "incidents": "int"}  # fmt: skip
PORTAL_DOCUMENT = {
    "schema": "int", "at": "iso",
    "collection": ("part", {"cycle_at": "iso", "steps": ("list", {"name": "name", "ok": "bool"})}),
    "now": ("part", {"online": ("list", {"github_id": "int", "since": ("?", "iso"), "portal": "bool",
                                         "desktops": ("list", {"issue": "int", "kind": "kind", "flavor": "name"})}),
                     "unknown_desktops": "int", "instances": _C,
                     "hosts_down": ("list", {"host": "name", "status": "name"})}),
    "problems": ("part", {"windows": {"24h": _PW, "7d": _PW},
                          "incidents_latest": ("list", {"id": "incident", "at": "iso"})}),
    "tallies": ("part", {"start": "day", "windows": dict.fromkeys(("today", "7d", "30d", "start"), _TALLY),
                         "active_7d": ("list", {"github_id": "int", "created": "int", "unshelved": "int",
                                                "last": "iso"})}),
    "storage": ("part", {"day": "day", "used_bytes": "int", "size_bytes": "int", "quota_bytes": "int",
                         "shares": "int", "median_bytes": ("?", "int"), "p90_bytes": ("?", "int"),
                         "over_80": "int", "at_95": "int", "ending_14d": "int",
                         "daily": ("list", {"day": "day", "used_bytes": "int"})}),
    "series": ("part", {"hourly": ("list", {"at": "iso", "online": "int", "desktop": "int"}),
                        "daily": ("list", {"day": "day", "online": "int", "desktop": "int",
                                           "failed": "int", "no_capacity": "int",
                                           "storage_used_bytes": ("?", "int")})}),
}  # fmt: skip


def _schema(spec, v, path="doc"):  # noqa: PLR0912
    if isinstance(spec, dict):
        assert isinstance(v, dict), path
        assert set(v) == set(spec), (path, sorted(set(v) ^ set(spec)))
        for k, s in spec.items():
            _schema(s, v[k], f"{path}.{k}")
    elif spec[0] == "?":
        if v is not None:
            _schema(spec[1], v, path)
    elif spec[0] == "list":
        assert isinstance(v, list), path
        for i, x in enumerate(v):
            _schema(spec[1], x, f"{path}[{i}]")
    elif spec[0] == "map":
        assert isinstance(v, dict), path
        for k, x in v.items():
            assert hv.DASH_NAME_RE.fullmatch(k), (path, k)
            _schema(spec[1], x, path)
    elif spec[0] == "part":
        if v.get("as_of") is None:
            assert v == {"as_of": None, "ok": False}, path
        else:
            _schema({"as_of": "iso", "ok": "bool", **spec[1]}, v, path)
    elif spec == "int":
        assert type(v) is int, (path, v)
        assert v >= 0, (path, v)
    elif spec == "num":
        assert type(v) in (int, float), (path, v)
        assert v >= 0, (path, v)
    elif spec == "bool":
        assert isinstance(v, bool), path
    else:
        pat = {"iso": r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "day": r"\d{4}-\d\d-\d\d",
               "name": hv.DASH_NAME_RE.pattern, "incident": hv.DASH_INCIDENT_RE.pattern,
               "kind": "web|turbovnc|other"}[spec]  # fmt: skip
        assert isinstance(v, str), (path, v)
        assert re.fullmatch(pat, v), (path, v)


def _dash_h(tmp_path, cfg, monkeypatch, presence=None, servers=None):
    h = _jh(tmp_path, cfg, [])
    h.src = {
        "short": "instances",
        "activity": True,
        "dashboard": True,
        "dashboard_start": "2026-11-27",
    }
    h.prefix = "instance-"
    h.short = "instances"
    h.dry_run = False
    h._issues = {356: {"user": {"id": 7}}}
    h.gh = SimpleNamespace(get=lambda _u: None)
    sent = []
    presence_reply = presence or _pres(DT0, [(7, DT0 - 120, DT0 - 20)])

    def call(command, _target_file=None, timeout=60, stdin=None):  # noqa: ARG001 — portal_call's shape
        sent.append((command, stdin))
        if command == ["presence"]:
            return (
                (json.dumps(presence_reply), None)
                if presence_reply != "down"
                else (None, "TimeoutExpired")
            )
        return "dashboard OK", None

    monkeypatch.setattr(hv, "portal_call", call)
    h._servers = (
        servers
        if servers is not None
        else [
            {
                "Name": "instance-356",
                "Status": "ACTIVE",
                "ID": SID,
                "Properties": {"mcSetup": "complete"},
                "Flavor": "g3.large",
            }
        ]
    )
    monkeypatch.setattr(
        hv, "check_desktops", lambda _inst, _budget=60: {SID: ("open", "web")}
    )
    monkeypatch.setattr(hv, "DASH_COPY", tmp_path / "copy" / "dashboard.json")
    return h, sent


def test_activity_writes_change_lines_and_the_dashboard_fits_the_portal_schema(
    tmp_path, cfg, monkeypatch
):
    h, sent = _dash_h(tmp_path, cfg, monkeypatch)
    assert h.activity(DT0) == "1 on the portal, 1 desktops open, 0 unknown"
    lines = _store_lines(tmp_path, "activity/2026/11/28.jsonl")
    assert {(x.get("portal"), x.get("desktop")) for x in lines} == {
        ("on", None),
        (None, "open"),
    }
    assert "login" not in json.dumps(lines)
    assert "149.165" not in json.dumps(lines)
    h.activity(DT0 + 300)  # nothing changed: no line, no state write
    assert len(_store_lines(tmp_path, "activity/2026/11/28.jsonl")) == len(lines)
    assert h.dashboard(
        DT0 + 300, {"runs": True, "activity": True, "storage_usage": True}
    ).startswith("sent")
    doc = json.loads(sent[-1][1])
    _schema(PORTAL_DOCUMENT, doc)
    assert doc["now"]["online"] == [{"github_id": 7, "since": hv.to_iso(DT0 - 120), "portal": True,
                                     "desktops": [{"issue": 356, "kind": "web", "flavor": "g3.large"}]}]  # fmt: skip
    assert doc["schema"] == hv.DASH_SCHEMA
    assert doc["storage"] == {
        "as_of": None,
        "ok": False,
    }  # no snapshot yet: unknown, not zero
    assert (tmp_path / "copy" / "dashboard.json").exists()


def test_a_failed_activity_step_marks_now_not_current_never_zero(
    tmp_path, cfg, monkeypatch
):
    h, sent = _dash_h(tmp_path, cfg, monkeypatch)
    h.activity(DT0)
    h2, sent2 = _dash_h(tmp_path, cfg, monkeypatch, presence="down")
    h2.local = h.local
    with pytest.raises(RuntimeError, match="TimeoutExpired"):
        h2.activity(DT0 + 300)
    h2.dashboard(DT0 + 300, {"activity": False})
    doc = json.loads(sent2[-1][1])
    _schema(PORTAL_DOCUMENT, doc)
    assert doc["now"]["ok"] is False
    assert doc["now"]["as_of"] == hv.to_iso(DT0)


def test_no_server_list_keeps_the_desktops_and_says_why(tmp_path, cfg, monkeypatch):
    h, _ = _dash_h(tmp_path, cfg, monkeypatch)
    h.activity(DT0)
    h._servers = {"error": "Nova timed out"}
    with pytest.raises(RuntimeError, match="no server list"):
        h.activity(DT0 + 300)
    st = h.store.read_json("state/activity.json")
    assert st["desktops"]["356"]["result"] == "open"
    assert st["desktops"]["356"]["misses"] == 0


def test_a_portal_refusal_is_the_steps_error(tmp_path, cfg, monkeypatch):
    h, _ = _dash_h(tmp_path, cfg, monkeypatch)
    monkeypatch.setattr(
        hv,
        "portal_call",
        lambda *_a, **_k: (None, "ssh exit 1 (details in the harvester log)"),
    )
    with pytest.raises(RuntimeError, match="portal dashboard: ssh exit 1"):
        h.dashboard(DT0, {})


def test_activity_and_dashboard_are_off_unless_a_source_turns_them_on(
    tmp_path, cfg, monkeypatch
):
    h, sent = _dash_h(tmp_path, cfg, monkeypatch)
    h.src = {"short": "instances"}
    assert h.activity(DT0) is None
    assert h.dashboard(DT0, {}) is None
    assert sent == []
    src = cfg.raw["sources"]["MorphoCloud/Instances"]
    assert src["activity"] is True
    assert src["dashboard"] is True
    others = [s for r, s in cfg.raw["sources"].items() if r != "MorphoCloud/Instances"]
    assert not any(s.get("activity") or s.get("dashboard") for s in others)


def test_portal_call_sends_stdin_only_when_given(tmp_path, monkeypatch):
    f = tmp_path / "portal_target"
    f.write_text("mcrunner@10.9.8.7\n")
    seen = []

    def run(_cmd, **kw):
        seen.append(kw)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(hv.subprocess, "run", run)
    hv.portal_call(["dashboard"], f, stdin="{}")
    hv.portal_call(["presence"], f)
    assert (seen[0]["input"], seen[0]["stdin"]) == ("{}", None)
    assert seen[1]["input"] is None
    assert seen[1]["stdin"] is hv.subprocess.DEVNULL


def _act(created, command, author, actor, issue=356, result="success"):  # noqa: PLR0913
    return {"command": command, "result": result, "issue_author": author, "issue_number": issue,
            "source": {"created_at": created, "actor": actor}}  # fmt: skip


def test_active_members_are_the_ones_who_created_or_unshelved_themselves():
    lo = hv.parse_ts("2026-11-21T00:00:00Z")
    outs = [
        _act("2026-11-27T10:00:00Z", "/unshelve", "amm554", "amm554"),
        _act("2026-11-27T11:00:00Z", "/unshelve", "amm554", "amm554"),
        _act("2026-11-26T09:00:00Z", "/create", "amm554", "amm554"),
        _act(
            "2026-11-27T12:00:00Z",
            "/create",
            "bob",
            "morphocloud-workflow-app[bot]",
            issue=400,
        ),  # admin recreation
        _act(
            "2026-11-27T12:00:00Z",
            "/unshelve",
            "carol",
            "carol",
            issue=401,
            result="failure",
        ),
        _act("2026-11-27T12:00:00Z", "/shelve", "dave", "dave", issue=402),
        _act(
            "2026-11-10T12:00:00Z", "/create", "erin", "erin", issue=403
        ),  # older than 7 days
        _act(
            "2026-11-27T12:00:00Z", "/create", "frank", "frank", issue=404
        ),  # author id unknown
    ]
    owners = {356: 7, 400: 8, 401: 9, 402: 10, 403: 11}
    assert hv.active_members(outs, owners, lo) == [
        {"github_id": 7, "created": 1, "unshelved": 2, "last": "2026-11-27T11:00:00Z"}
    ]


def test_people_per_day_count_distinct_members_each_day():
    # 7: on the portal from 23:00 the day before until 10:10; 9: one minute.
    iv = {
        "portal": [[7, DT0 - 11 * 3600, DT0 + 600], [9, DT0, DT0 + 60]],
        "desktop": [[7, DT0, DT0 + 300]],
    }
    rows = hv.daily_series(Path("/nonexistent"), "instances", {}, DT0 + 3600, {}, iv)
    today = rows[-1]
    assert (today["day"], today["online"], today["desktop"]) == ("2026-11-28", 2, 1)
    yesterday = rows[-2]  # 7 was on before midnight too
    assert (yesterday["online"], yesterday["desktop"]) == (1, 0)


def test_issue_owners_are_read_once_retried_after_a_miss_and_pruned(
    tmp_path, cfg, monkeypatch
):
    h, _ = _dash_h(tmp_path, cfg, monkeypatch)
    asked = []
    answers = {356: 7, 400: None}
    h.issue_owner = lambda n: asked.append(n) or answers[n]
    outs = [_act("2026-11-27T10:00:00Z", "/create", "a", "a", issue=356),
            _act("2026-11-27T10:00:00Z", "/unshelve", "b", "b", issue=400)]  # fmt: skip
    assert h.issue_owners(outs, DT0) == {356: 7}
    assert h.issue_owners(outs, DT0 + 300) == {356: 7}  # cached; the miss waits
    assert asked == [356, 400]
    answers[400] = 9
    assert h.issue_owners(outs, DT0 + hv.OWNER_RETRY) == {356: 7, 400: 9}
    assert h.issue_owners(outs[:1], DT0 + hv.OWNER_RETRY) == {356: 7}
    assert set(h.local.data["issue_owners"]) == {"356"}  # 400 left the window: dropped


def test_the_actor_and_author_match_without_case():
    lo = hv.parse_ts("2026-11-21T00:00:00Z")
    outs = [_act("2026-11-27T10:00:00Z", "/unshelve", "HanaChung7", "hanachung7")]
    assert hv.active_members(outs, {356: 7}, lo)[0]["unshelved"] == 1
