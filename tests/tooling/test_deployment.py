"""The Compose project, the systemd units and the example environment file (issue 2.2).

These read the files under ``deploy/`` as text and data. Nothing is started. What they
hold in place is ADR-008: each job runs with limits, a read-only root, no capabilities,
no Docker socket and no host networking; the mounts are the ones the ADR names, in the
modes it names; and no host path, image tag or secret lives in the repository.
"""

from __future__ import annotations

import configparser
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
COMPOSE_TEXT = (DEPLOY / "compose.yaml").read_text(encoding="utf-8")
COMPOSE: dict[str, Any] = yaml.safe_load(COMPOSE_TEXT)
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
EXAMPLE = (DEPLOY / "ai-briefing.env.example").read_text(encoding="utf-8")
UNITS = sorted((DEPLOY / "systemd").iterdir())
JOBS = ("backup", "collect", "run")

# Where each mount comes from and how it is mounted: (variable, target, read-only).
MOUNTS = {
    "ai-briefing": {
        ("HOST_DATA_DIR", "/data", False),
        ("HOST_EXPORT_DIR", "/export", False),
        ("HOST_FEEDBACK_DIR", "/feedback", True),
    },
    "backup": {
        ("HOST_DATA_DIR", "/data", False),
        ("HOST_BACKUP_DIR", "/backup", False),
    },
}
# Every variable the Compose file takes from the environment file.
VARIABLES = {
    "AI_BRIEFING_IMAGE_TAG",
    "ANTHROPIC_API_KEY",
    "AI_BRIEFING_TIMEZONE",
    "HOST_DATA_DIR",
    "HOST_EXPORT_DIR",
    "HOST_FEEDBACK_DIR",
    "HOST_BACKUP_DIR",
}
# The only absolute paths a unit may name: the two programs it starts, the host-wide
# lock, and the two installed files. None of them is a data path or particular to a host.
UNIT_PATHS = {
    "/usr/bin/flock",
    "/usr/bin/docker",
    "/run/lock/ai-briefing.lock",
    "/etc/ai-briefing/compose.yaml",
    "/etc/ai-briefing/ai-briefing.env",
}


def unit(path: Path) -> configparser.RawConfigParser:
    """A unit file's sections. ``OnCalendar`` may repeat, so repeats are joined by lines."""

    class Repeats(dict[str, Any]):
        def __setitem__(self, key: str, value: Any) -> None:
            if key in self and isinstance(value, list) and isinstance(self[key], list):
                self[key].extend(value)
            else:
                super().__setitem__(key, value)

    parser = configparser.RawConfigParser(dict_type=Repeats, strict=False, interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def test_the_project_is_its_own_and_has_only_the_two_job_services() -> None:
    assert COMPOSE["name"] == "ai-briefing"
    assert set(SERVICES) == {"ai-briefing", "backup"}
    # Nothing shared with another stack: no external network, volume or included file.
    for key in ("networks", "volumes", "include", "secrets", "configs"):
        assert key not in COMPOSE


@pytest.mark.parametrize("name", sorted(MOUNTS))
def test_every_service_has_the_safeguards(name: str) -> None:
    service = SERVICES[name]
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "cap_add" not in service
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["user"] == "10001:10001"
    assert service["restart"] == "no"
    assert service.get("privileged", False) is False
    # Limits on memory, swap, CPU and processes.
    assert service["mem_limit"] == service["memswap_limit"] == "512m"
    assert 0 < service["cpus"] <= 1.0
    assert 0 < service["pids_limit"] <= 256
    # No host namespace of any kind, no device, and no port.
    assert service.get("network_mode") in (None, "none")
    for key in ("pid", "ipc", "userns_mode", "devices", "ports", "extra_hosts", "env_file"):
        assert key not in service


@pytest.mark.parametrize("name", sorted(MOUNTS))
def test_the_mounts_are_the_ones_adr_008_names_in_the_modes_it_names(name: str) -> None:
    found = set()
    for mount in SERVICES[name]["volumes"]:
        assert set(mount) <= {"type", "source", "target", "read_only"}
        assert mount["type"] == "bind"
        variable = re.fullmatch(r"\$\{(\w+):\?[^}]+\}", mount["source"])
        assert variable, mount["source"]  # a host path comes from the environment file
        found.add((variable.group(1), mount["target"], mount.get("read_only", False)))
    assert found == MOUNTS[name]
    # The only other writable place is a small in-memory /tmp.
    assert SERVICES[name]["tmpfs"] == ["/tmp:size=64m,mode=1777"]  # noqa: S108 - the container's, not ours


def test_there_is_no_docker_socket_and_no_host_networking_anywhere() -> None:
    assert "docker.sock" not in COMPOSE_TEXT
    assert "/var/run" not in COMPOSE_TEXT
    assert not re.search(r"network_mode:\s*[\"']?host", COMPOSE_TEXT)
    assert "privileged:" not in COMPOSE_TEXT


def test_the_image_is_a_pinned_tag_from_the_environment_file() -> None:
    for service in SERVICES.values():
        image = service["image"]
        assert re.fullmatch(
            r"ghcr\.io/sdeery14/ai-briefing:\$\{AI_BRIEFING_IMAGE_TAG:\?[^}]+\}", image
        )
    assert "latest" not in COMPOSE_TEXT.replace("Never `latest`", "")
    assert "build:" not in COMPOSE_TEXT


def test_the_jobs_get_the_key_and_the_backup_gets_neither_key_nor_network() -> None:
    environment = SERVICES["ai-briefing"]["environment"]
    assert set(environment) == {
        "ANTHROPIC_API_KEY",
        "AI_BRIEFING_TIMEZONE",
        "AI_BRIEFING_FEEDBACK_DIR",
    }
    assert re.fullmatch(r"\$\{ANTHROPIC_API_KEY:\?[^}]+\}", environment["ANTHROPIC_API_KEY"])
    assert environment["AI_BRIEFING_FEEDBACK_DIR"] == "/feedback"
    backup = SERVICES["backup"]
    assert "environment" not in backup
    assert backup["network_mode"] == "none"
    assert backup["command"] == ["backup", "--to", "/backup"]


def test_the_compose_file_holds_no_value_of_its_own_for_anything_from_the_host() -> None:
    used = set(re.findall(r"\$\{(\w+)", COMPOSE_TEXT))
    assert used == VARIABLES
    # Each is required (":?"), so a missing value stops the job instead of defaulting.
    assert len(re.findall(r"\$\{\w+:\?", COMPOSE_TEXT)) == len(re.findall(r"\$\{", COMPOSE_TEXT))


def test_the_example_environment_file_names_every_variable_and_holds_placeholders_only() -> None:
    values = {}
    for line in EXAMPLE.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            assert name not in values
            values[name] = value
    assert set(values) == VARIABLES
    for name, value in values.items():
        assert re.fullmatch(r"<[a-z/-]+>", value), name
    # A real key, a path or an address would not fit the pattern above; say so directly too.
    assert "sk-" not in EXAMPLE
    assert not re.search(r"=\s*/", EXAMPLE)


def test_there_is_a_service_and_a_timer_for_each_job_and_nothing_else() -> None:
    names = [path.name for path in UNITS]
    expected = [f"ai-briefing-{job}.{kind}" for job in JOBS for kind in ("service", "timer")]
    assert names == sorted(expected)


@pytest.mark.parametrize("job", JOBS)
def test_each_timer_is_persistent_local_and_starts_its_own_service(job: str) -> None:
    timer = unit(DEPLOY / "systemd" / f"ai-briefing-{job}.timer")
    assert timer["Timer"]["Persistent"] == "true"
    # No Unit= line: a timer starts the service of the same name, which exists.
    assert "Unit" not in timer["Timer"]
    assert (DEPLOY / "systemd" / f"ai-briefing-{job}.service").is_file()
    assert timer["Install"]["WantedBy"] == "timers.target"
    calendar = timer["Timer"]["OnCalendar"]
    # Local time: no zone and no UTC suffix on any schedule.
    assert not re.search(r"UTC|[A-Z][a-z]+/[A-Z]", calendar)
    assert "RandomizedDelaySec" not in timer["Timer"]


def test_the_schedule_is_the_one_adr_008_sets() -> None:
    def calendar(job: str) -> list[str]:
        timer = unit(DEPLOY / "systemd" / f"ai-briefing-{job}.timer")
        return str(timer["Timer"]["OnCalendar"]).splitlines()

    assert calendar("collect") == ["*-*-* 01/3:30:00"]  # every three hours
    assert calendar("run") == ["*-*-* 06:15:00", "*-*-* 06:30:00", "*-*-* 06:45:00"]
    assert calendar("backup") == ["*-*-* 03:15:00"]  # when nothing else is due


@pytest.mark.parametrize(
    ("job", "command"),
    [("collect", "ai-briefing collect"), ("run", "ai-briefing run"), ("backup", "backup")],
)
def test_each_service_runs_one_short_lived_container_under_the_host_lock(
    job: str, command: str
) -> None:
    service = unit(DEPLOY / "systemd" / f"ai-briefing-{job}.service")["Service"]
    assert service["Type"] == "oneshot"
    start = service["ExecStart"]
    compose = (
        "/usr/bin/docker compose --file /etc/ai-briefing/compose.yaml "
        f"--env-file /etc/ai-briefing/ai-briefing.env run --rm -T {command}"
    )
    assert start.endswith(compose)
    assert start.startswith("/usr/bin/flock --verbose ")
    assert " /run/lock/ai-briefing.lock /usr/bin/docker " in start
    assert "TimeoutStartSec" in service
    assert "Restart" not in service
    if job == "collect":
        # Another job running is a clean skip, and only that: flock's own exit status.
        # Nothing is lost: the next collection, or the morning run, fetches the same items.
        assert "--nonblock --conflict-exit-code 75" in start
        assert service["SuccessExitStatus"] == "75"
    else:
        # The morning run and the snapshot wait for a running job, and fail if the wait
        # runs out. Neither is ever skipped: after downtime the persistent timers fire
        # together, and a skipped morning run would not be tried again until tomorrow.
        wait = {"run": 600, "backup": 900}[job]
        assert f"--timeout {wait} --conflict-exit-code 75" in start
        assert "--nonblock" not in start
        assert "SuccessExitStatus" not in service
        # The wait fits inside the unit's own time limit with room for the job.
        assert service["TimeoutStartSec"] == {"run": "45min", "backup": "30min"}[job]


@pytest.mark.parametrize("path", UNITS, ids=lambda path: path.name)
def test_no_unit_embeds_a_host_path_or_a_secret(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    assert set(re.findall(r"(?<![\w.])/[\w./-]+", code)) <= UNIT_PATHS
    for never in ("API_KEY", "Environment=", "EnvironmentFile=", "PassEnvironment", "User="):
        assert never not in code
    # Nothing is started in a shell, so nothing in a unit is ever interpreted as one.
    assert "/bin/sh" not in code
    assert "bash" not in code
