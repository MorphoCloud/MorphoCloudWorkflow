"""The parts of bake-monthly.py that decide (STORAGE_REDESIGN_PLAN.md,
"Monthly bake", decision 22)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "bake_monthly", SCRIPTS / "bake-monthly.py"
)
bm = importlib.util.module_from_spec(spec)
sys.modules["bake_monthly"] = bm
spec.loader.exec_module(bm)

DAY = 86400


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("2027-01-02", True),  # a Saturday, day 2: the first scheduled run
        ("2026-12-05", True),  # a Saturday, day 5 (skipped by the 14-day rule)
        ("2027-05-01", True),  # a Saturday, day 1
        ("2027-02-06", True),  # a Saturday, day 6
        ("2026-12-01", False),  # the first Tuesday, the old rule
        ("2027-01-09", False),  # the second Saturday
        ("2027-01-03", False),  # a Sunday
    ],
)
def test_first_saturday(day, expected):
    assert bm.first_saturday(dt.date.fromisoformat(day)) is expected


def test_first_saturdays_are_28_to_35_days_apart():
    days = [dt.date(2026, 1, 1) + dt.timedelta(days=i) for i in range(800)]
    saturdays = [d for d in days if bm.first_saturday(d)]
    gaps = {(b - a).days for a, b in zip(saturdays, saturdays[1:], strict=False)}
    assert max(gaps) <= 35  # noqa: PLR2004
    assert min(gaps) >= 28  # noqa: PLR2004


def _at(day: str) -> float:
    return dt.datetime.fromisoformat(day + "T08:00:00+00:00").timestamp()


def test_december_is_skipped_and_january_runs_after_the_2026_12_01_bake():
    last = _at("2026-12-01") + 3 * 3600  # the run ended 2026-12-01 ~11:00Z
    assert bm.recently_baked(last, _at("2026-12-05"))
    assert not bm.recently_baked(last, _at("2027-01-02"))
    assert not bm.recently_baked(None, _at("2027-01-02"))


def test_a_run_that_succeeded_late_does_not_skip_the_next_month():
    # A run starts on a first Saturday and succeeds after RUN_LIMIT (7 days);
    # the next first Saturday comes 28 days after the first.
    start = _at("2027-01-02")
    late = start + bm.RUN_LIMIT
    assert not bm.recently_baked(late, _at("2027-01-30"))  # 28 days, worst case


def test_a_last_success_in_the_future_does_not_block_bakes():
    assert not bm.recently_baked(_at("2027-03-01"), _at("2027-01-02"))


def test_a_first_saturday_after_a_recent_success_does_not_bake(tmp_path, monkeypatch):
    monkeypatch.setattr(bm, "HOME", tmp_path)
    monkeypatch.setattr(bm, "LOCK", tmp_path / "lock")
    monkeypatch.setattr(bm, "LAST_SUCCESS", tmp_path / "last-success")
    (tmp_path / "last-success").write_text(str(_at("2026-12-01")))
    monkeypatch.setattr(bm, "first_saturday", lambda _d: True)
    monkeypatch.setattr(bm.time, "time", lambda: _at("2026-12-05"))
    monkeypatch.setattr(bm, "email", lambda *_a: pytest.fail("no email expected"))
    monkeypatch.setattr(bm, "Run", lambda *_a: pytest.fail("no run expected"))
    assert bm.main([]) == 0
    assert not (tmp_path / "lock").exists()


def test_overdue():
    now = 1_800_000_000
    assert bm.overdue(None, now)
    assert not bm.overdue(now - 42 * DAY, now)  # 35-day gap + a 7-day wait for hosts
    assert bm.overdue(now - 44 * DAY, now)


def test_image_name_and_flavors_in_turn():
    assert (
        bm.image_name("vgpu", dt.date(2026, 12, 1)) == "morphocloud-share-vgpu-20261201"
    )
    assert [bm.flavor_for("vgpu", i) for i in range(3)] == [
        "g3.medium",
        "g3.large",
        "g3.medium",
    ]
    assert [bm.flavor_for("regular", i) for i in range(3)] == [
        "g3.xl",
        "g4.xl",
        "g3.xl",
    ]


def test_lock_states(tmp_path):
    lock = tmp_path / "lock"
    assert bm.lock_state(lock) == ("free", {})
    lock.write_text(json.dumps({"pid": 4242, "started": "2026-12-01T08:00:00Z"}))
    assert bm.lock_state(lock, alive=lambda _p: True)[0] == "alive"
    state, info = bm.lock_state(lock, alive=lambda _p: False)
    assert state == "dead"
    assert info["started"] == "2026-12-01T08:00:00Z"
    lock.write_text("garbage")
    assert bm.lock_state(lock)[0] == "dead"


def _names(kind, *days):
    return [f"morphocloud-share-{kind}-{d}" for d in days]


def test_prune_keeps_the_image_in_use_the_one_before_and_newer_ones():
    images = _names("vgpu", "20260926", "20261116", "20261123", "20261201") + _names(
        "regular", "20260926", "20261123", "20261201"
    )
    in_use = {
        "vgpu": "morphocloud-share-vgpu-20261123",
        "regular": "morphocloud-share-regular-20261201",
    }
    assert bm.prune_choice(images, in_use, set()) == [
        "morphocloud-share-vgpu-20260926",  # older than the one before the one in use
        "morphocloud-share-regular-20260926",
    ]


def test_prune_never_deletes_an_image_a_server_still_uses():
    images = _names("vgpu", "20260926", "20261116", "20261123")
    in_use = {"vgpu": "morphocloud-share-vgpu-20261123", "regular": None}
    used = {"morphocloud-share-vgpu-20260926"}  # a shelved instance boots from it
    assert bm.prune_choice(images, in_use, used) == []


def test_prune_keeps_everything_when_the_variable_is_unknown():
    images = _names("vgpu", "20260926", "20261116", "20261123")
    assert bm.prune_choice(images, {"vgpu": None, "regular": None}, set()) == []
    assert bm.prune_choice(images, {"vgpu": "Featured-Ubuntu24"}, set()) == []


def test_prune_ignores_images_that_are_not_ours():
    images = [
        *_names("vgpu", "20261116", "20261123", "20261201"),
        "morphocloud-slicer-5.12.3-gpu",
    ]
    in_use = {"vgpu": "morphocloud-share-vgpu-20261201", "regular": None}
    assert bm.prune_choice(images, in_use, set()) == ["morphocloud-share-vgpu-20261116"]


def test_leaked_build_and_check_instances_older_than_two_days():
    now = dt.datetime(2026, 12, 1, 8, tzinfo=dt.UTC).timestamp()
    servers = [
        {"name": "mc-bake-20261126-080000", "created": "2026-11-26T08:00:05Z"},
        {"name": "mc-bakecheck-20261130-090000", "created": "2026-11-30T09:00:05Z"},
        {"name": "instance-284", "created": "2026-11-01T00:00:00Z"},
        {"name": "mc-bake-notes", "created": "2026-11-01T00:00:00Z"},
    ]
    assert bm.leaked(servers, now) == ["mc-bake-20261126-080000"]


def test_promote_command_names_both_variables():
    cmd = bm.promote_command(
        {
            "vgpu": "morphocloud-share-vgpu-20261201",
            "regular": "morphocloud-share-regular-20261201",
        }
    )
    assert (
        "gh variable set MORPHOCLOUD_IMAGE_VGPU -R MorphoCloud/Instances -b morphocloud-share-vgpu-20261201"
        in cmd
    )
    assert "MORPHOCLOUD_IMAGE_REGULAR" in cmd


NEW = {
    "vgpu": "morphocloud-share-vgpu-20261201",
    "regular": "morphocloud-share-regular-20261201",
}
OLD = {
    "vgpu": "morphocloud-share-vgpu-20261124",
    "regular": "morphocloud-share-regular-20261124",
}


def test_ready_email_gives_deploy_and_undo_commands():
    body = bm.ready_body(NEW, OLD, "/x/summary.txt on runner")
    deploy, undo = body.split("To undo, run:")
    assert "waiting for you to look at them and deploy" in deploy
    assert "Deployment is manual. Nothing changes until you run" in deploy
    assert bm.promote_command(NEW) in deploy
    assert bm.promote_command(OLD) in undo
    assert body.endswith("Details: /x/summary.txt on runner")


@pytest.mark.parametrize("in_use", [None, NEW, {"vgpu": OLD["vgpu"], "regular": ""}])
def test_ready_email_links_the_variables_page_when_the_old_values_are_unknown(in_use):
    body = bm.ready_body(NEW, in_use, "d")
    assert "To undo, run:" not in body
    assert "https://github.com/MorphoCloud/Instances/settings/variables/actions" in body
    assert bm.promote_command(NEW) in body


def _run(tmp_path, monkeypatch):
    run = bm.Run(dt.date(2026, 12, 1), tmp_path)
    monkeypatch.setattr(run, "inventory", lambda: "6 golden images")
    run.note("pruning skipped: the image variables could not be read")
    return run


def test_a_run_that_worked_emails_the_short_body_and_keeps_the_full_report(
    tmp_path, monkeypatch
):
    run = _run(tmp_path, monkeypatch)
    run.state = dict.fromkeys(bm.KINDS, "done")
    subject, body, report = bm.summary(run, True, None)
    assert subject.startswith("golden images ready")
    assert "pruning" not in body
    assert "What happened" not in body
    assert "pruning skipped" in report
    assert str(tmp_path / "summary.txt") in body


def test_a_run_that_failed_emails_the_full_report(tmp_path, monkeypatch):
    run = _run(tmp_path, monkeypatch)
    run.state = {"vgpu": "done", "regular": "failed"}
    subject, body, report = bm.summary(run, False, None)
    assert subject.startswith("golden-image bake did not finish")
    assert body == report
    assert "What happened" in body


def test_a_child_that_times_out_gets_sigterm_so_its_own_cleanup_runs(tmp_path):
    """check-image.sh deletes its instance in an EXIT trap; a SIGKILL would
    skip it. The whole process group gets SIGTERM first."""
    marker = tmp_path / "cleaned"
    script = f"trap 'echo done > {marker}; exit 0' TERM; sleep 30 & wait"
    r = bm.run_child(["bash", "-c", script], timeout=1)
    assert marker.read_text().strip() == "done"
    assert "ended after 1 s" in r.stderr


def test_an_unreadable_last_success_still_sends_the_overdue_email(
    tmp_path, monkeypatch
):
    sent = []
    monkeypatch.setattr(bm, "HOME", tmp_path)
    monkeypatch.setattr(bm, "LAST_SUCCESS", tmp_path / "last-success")
    monkeypatch.setattr(bm, "MAIL_FAILURES", tmp_path / "mail-failures.log")
    monkeypatch.setattr(
        bm, "email", lambda subject, _body: sent.append(subject) or True
    )
    (tmp_path / "last-success").write_text("2026-11-24")  # a date, not epoch seconds
    assert bm.main(["--overdue"]) == 0
    assert sent == ["golden-image bake overdue"]
    sent.clear()
    (tmp_path / "last-success").write_text(str(__import__("time").time()))
    assert bm.main(["--overdue"]) == 0
    assert sent == []


def test_a_bake_that_found_no_host_is_not_a_failure():
    """Jetstream2's GPU shortage must not fail a month's bake: only real
    failures use up MAX_TRIES (maintainer, 2026-11-24)."""
    fault = (
        '"fault": {"message": "Exceeded maximum number of retries. Exhausted all '
        'hosts available for retrying build failures for instance d44e"}'
    )
    assert bm.no_host(fault)
    assert bm.no_host("No valid host was found. There are not enough hosts available.")
    assert not bm.no_host("BAKE FAILED: setup reported an error")
    assert not bm.no_host("")
    assert bm.RUN_LIMIT == 7 * 86400


def test_no_overdue_email_while_a_run_is_still_going(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(bm, "HOME", tmp_path)
    monkeypatch.setattr(bm, "LAST_SUCCESS", tmp_path / "last-success")
    monkeypatch.setattr(bm, "MAIL_FAILURES", tmp_path / "mail-failures.log")
    monkeypatch.setattr(bm, "LOCK", tmp_path / "lock")
    monkeypatch.setattr(
        bm, "email", lambda subject, _body: sent.append(subject) or True
    )
    (tmp_path / "lock").write_text(json.dumps({"pid": 1, "started": "x"}))
    monkeypatch.setattr(bm, "pid_alive", lambda _p: True)
    assert bm.main(["--overdue"]) == 0  # never succeeded, but a run holds the lock
    assert sent == []


def test_the_email_names_the_branch(tmp_path, monkeypatch):
    """gh workflow run without --ref asks for the default branch, which the
    dispatch token cannot read: the install test's email failed that way."""
    calls = []
    token = tmp_path / "dispatch.pat"
    token.write_text("x")
    monkeypatch.setattr(bm, "TOKEN_FILE", token)
    monkeypatch.setattr(
        bm.subprocess,
        "run",
        lambda args, **_k: calls.append(args)
        or bm.subprocess.CompletedProcess(args, 0, "", ""),
    )
    assert bm.email("subject", "body")
    assert calls[0][:6] == [
        "gh",
        "workflow",
        "run",
        "admin-alert.yml",
        "-R",
        "MorphoCloud/Instances",
    ]
    assert calls[0][6:8] == ["--ref", "main"]
