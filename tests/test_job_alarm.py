"""The alarm mail for failed host jobs: job-alarm@.service and its callers."""

import re
import shlex
from pathlib import Path

import pytest

from osa_tools.playbooks import REPOSITORY_ROOT
from tests.ansible_helpers import render_template

UNITS = REPOSITORY_ROOT / "systemd-timers"
ALARM = UNITS / "job-alarm@.service"
AUTO_UPDATE_DROP_IN = UNITS / "podman-auto-update.service.d" / "job-alarm.conf"
FILTER_TEMPLATE = REPOSITORY_ROOT / "templates" / "augustiner-stats-filter.container.j2"
ON_FAILURE = "job-alarm@%n.service"


def values(text: str, key: str) -> list[str]:
    prefix = f"{key}="
    return [
        line.removeprefix(prefix)
        for line in text.splitlines()
        if line.startswith(prefix)
    ]


def section(text: str, name: str) -> str:
    """The lines of one [Section] of a unit file."""
    match = re.search(rf"^\[{name}\]\n(.*?)(?=^\[|\Z)", text, re.DOTALL | re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def oneshot_jobs() -> list[Path]:
    """Every short-lived job this repository puts on a host."""
    candidates = [
        *REPOSITORY_ROOT.glob("quadlets/*/*.container"),
        *REPOSITORY_ROOT.glob("templates/*.container.j2"),
        *UNITS.glob("*.service"),
    ]
    return sorted(
        path
        for path in candidates
        if "Type=oneshot" in path.read_text(encoding="utf-8").splitlines()
        and path != ALARM
    )


def test_the_jobs_are_found() -> None:
    names = {path.name for path in oneshot_jobs()}
    assert names == {
        "augustiner-pull.container",
        "augustiner-stats-filter.container.j2",
        "augustiner-stats-geodata.container",
        "augustiner-stats-report.container",
        "caddy-memory-check.service",
        "podman-prune.service",
    }


@pytest.mark.parametrize("job", oneshot_jobs(), ids=lambda path: path.name)
def test_every_job_mails_an_alarm_when_it_fails(job: Path) -> None:
    text = job.read_text(encoding="utf-8")
    assert values(section(text, "Unit"), "OnFailure") == [ON_FAILURE]


def test_the_rendered_filter_unit_keeps_the_alarm(tmp_path: Path) -> None:
    text = render_template(
        tmp_path, FILTER_TEMPLATE, augustiner_domain="augustinerkirche.at"
    )
    assert values(section(text, "Unit"), "OnFailure") == [ON_FAILURE]


def test_the_nightly_image_update_mails_an_alarm_too() -> None:
    # podman-auto-update.service ships with Podman; a drop-in adds the alarm.
    text = AUTO_UPDATE_DROP_IN.read_text(encoding="utf-8")
    assert values(section(text, "Unit"), "OnFailure") == [ON_FAILURE]


def test_the_alarm_mails_at_most_once_per_job_every_six_hours() -> None:
    unit = section(ALARM.read_text(encoding="utf-8"), "Unit")
    assert values(unit, "StartLimitIntervalSec") == ["6h"]
    assert values(unit, "StartLimitBurst") == ["1"]
    # An alarm that fails must not raise another alarm.
    assert values(unit, "OnFailure") == []


def test_the_alarm_hands_the_journal_to_the_backend_mailer() -> None:
    text = ALARM.read_text(encoding="utf-8")
    assert values(section(text, "Service"), "Type") == ["oneshot"]
    assert "[Install]" not in text.splitlines()
    (exec_start,) = values(text, "ExecStart")
    shell, flag, script, name, instance = shlex.split(exec_start)
    assert (shell, flag, name, instance) == ("/bin/sh", "-c", "job-alarm", "%i")
    # The unit name is a positional argument ($$1 reaches the shell as $1),
    # never part of the script, so no unit name can change what runs.
    assert "%" not in script
    journal, mail = script.split(" | ")
    assert journal == (
        'journalctl --user --unit="$$1" --lines=40 --no-pager --output=short-iso'
    )
    assert mail == (
        "/usr/bin/podman exec -i osa-backend-worker "
        'python scripts/send_job_alert.py --job "$$1"'
    )
