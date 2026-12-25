"""Caddy's memory: the container limit, the heap target and the stall check.

The check script runs with the shell of the test host against a fake cgroup
directory holding the same files the kernel provides.
"""

import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

from osa_tools.playbooks import PLAYBOOK_DIR, REPOSITORY_ROOT

CADDY_QUADLET = REPOSITORY_ROOT / "quadlets" / "caddy" / "caddy.container"
UNITS = REPOSITORY_ROOT / "systemd-timers"
CHECK_SCRIPT = UNITS / "caddy-memory-check.sh"
CHECK_SERVICE = UNITS / "caddy-memory-check.service"
CHECK_TIMER = UNITS / "caddy-memory-check.timer"
MIB = 1024 * 1024


def _unit_values(path: Path, key: str) -> list[str]:
    prefix = f"{key}="
    return [
        line.removeprefix(prefix)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    ]


def _mebibytes(size: str) -> int:
    """'256m' (Podman) or '160MiB' (Go) in MiB."""
    match = re.fullmatch(r"(\d+)(m|MiB)", size)
    assert match is not None, size
    return int(match.group(1))


# --- container limit and heap target -----------------------------------------


def test_caddy_has_room_for_the_page_cache_of_the_site() -> None:
    # The page cache of the served files counts against Caddy's limit; at 96m
    # it thrashed and stalled every domain behind it.
    (podman_args,) = _unit_values(CADDY_QUADLET, "PodmanArgs")
    assert podman_args == "--memory=256m"


def test_the_heap_target_leaves_room_for_code_and_files() -> None:
    (podman_args,) = _unit_values(CADDY_QUADLET, "PodmanArgs")
    limit = _mebibytes(podman_args.removeprefix("--memory="))
    environment = dict(
        line.split("=", 1) for line in _unit_values(CADDY_QUADLET, "Environment")
    )
    heap_target = _mebibytes(environment["GOMEMLIMIT"])
    assert heap_target == 160
    assert limit - heap_target >= 96


# --- stall check script ------------------------------------------------------


def _cgroup(
    tmp_path: Path, *, full: str, some: str = "0.00", pressure: bool = True
) -> Path:
    """A cgroup directory with the files the check reads."""
    cgroup = tmp_path / "caddy.service"
    cgroup.mkdir()
    (cgroup / "memory.current").write_text("201326592\n", encoding="utf-8")
    (cgroup / "memory.max").write_text(f"{256 * MIB}\n", encoding="utf-8")
    if pressure:
        (cgroup / "memory.pressure").write_text(
            f"some avg10=0.00 avg60=0.00 avg300={some} total=12345\n"
            f"full avg10=0.00 avg60=0.00 avg300={full} total=6789\n",
            encoding="utf-8",
        )
    return cgroup


def _check(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(CHECK_SCRIPT), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_healthy_caddy_passes_silently(tmp_path: Path) -> None:
    result = _check(str(_cgroup(tmp_path, full="0.00")), "1")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_a_stall_just_below_the_threshold_passes(tmp_path: Path) -> None:
    result = _check(str(_cgroup(tmp_path, full="0.99")), "1")
    assert (result.returncode, result.stderr) == (0, "")


def test_a_stall_at_the_threshold_fails(tmp_path: Path) -> None:
    result = _check(str(_cgroup(tmp_path, full="1.00")), "1")
    assert result.returncode == 1


def test_the_failure_names_the_stall_and_the_memory(tmp_path: Path) -> None:
    # The values measured during the outage of 2026-12-25.
    result = _check(str(_cgroup(tmp_path, full="7.08")), "1")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        "caddy-memory-check: Caddy stalled for want of memory 7.08% of the last"
        " five minutes (alarm from 1%), using 201326592 of 268435456 bytes;"
        " raise PodmanArgs=--memory in quadlets/caddy/caddy.container\n"
    )


def test_only_the_time_in_which_caddy_could_not_run_at_all_counts(
    tmp_path: Path,
) -> None:
    # "some" also counts a single waiting task while others still serve.
    result = _check(str(_cgroup(tmp_path, full="0.20", some="9.50")), "1")
    assert result.returncode == 0


def test_a_stopped_caddy_is_no_alarm(tmp_path: Path) -> None:
    cgroup = _cgroup(tmp_path, full="0.00", pressure=False)
    result = _check(str(cgroup), "1")
    assert result.returncode == 0
    assert result.stdout == (
        f"caddy-memory-check: {cgroup}/memory.pressure is missing,"
        " Caddy is not running\n"
    )


def test_an_unreadable_pressure_file_fails(tmp_path: Path) -> None:
    cgroup = _cgroup(tmp_path, full="0.00")
    (cgroup / "memory.pressure").write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=1\n", encoding="utf-8"
    )
    result = _check(str(cgroup), "1")
    assert result.returncode == 1
    assert result.stderr == (
        f"caddy-memory-check: no full avg300 value in {cgroup}/memory.pressure\n"
    )


@pytest.mark.parametrize("arguments", [(), ("/sys/fs/cgroup",)])
def test_missing_arguments_are_refused(arguments: tuple[str, ...]) -> None:
    result = _check(*arguments)
    assert result.returncode != 0
    assert "usage: caddy-memory-check.sh CGROUP_DIR THRESHOLD_PERCENT" in result.stderr


# --- units and deploy --------------------------------------------------------


def test_the_service_checks_the_cgroup_of_caddy_against_one_percent() -> None:
    assert _unit_values(CHECK_SERVICE, "Type") == ["oneshot"]
    (exec_start,) = _unit_values(CHECK_SERVICE, "ExecStart")
    assert shlex.split(exec_start) == [
        "/bin/sh",
        "%h/.config/systemd/user/caddy-memory-check.sh",
        "/sys/fs/cgroup/user.slice/user-%U.slice/user@%U.service/app.slice/caddy.service",
        "1",
    ]


def test_deploy_puts_the_script_where_the_service_runs_it() -> None:
    plays = yaml.safe_load((PLAYBOOK_DIR / "deploy.yml").read_text(encoding="utf-8"))
    variables = plays[0]["vars"]
    assert variables["local_timers_path"] == "../systemd-timers"
    assert (
        variables["remote_systemd_user_dir"]
        == "{{ ansible_user_dir }}/.config/systemd/user"
    )


def test_the_check_runs_every_five_minutes_on_every_stage() -> None:
    assert _unit_values(CHECK_TIMER, "OnCalendar") == ["*:0/5"]
    assert _unit_values(CHECK_TIMER, "WantedBy") == ["timers.target"]
    plays = yaml.safe_load((PLAYBOOK_DIR / "deploy.yml").read_text(encoding="utf-8"))
    assert "caddy-memory-check.timer" in plays[0]["vars"]["managed_units_safe"]
