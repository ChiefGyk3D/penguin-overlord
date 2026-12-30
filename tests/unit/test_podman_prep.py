# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Static and unit checks for rootless Podman + systemd Quadlet readiness."""

import configparser
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "Dockerfile"
DOCKER_COMPOSE = REPO_ROOT / "docker-compose.yml"
ENTRYPOINT = REPO_ROOT / "scripts" / "docker-entrypoint.sh"
PODMAN_DIR = REPO_ROOT / "deploy" / "podman"
MAIN_QUADLET = PODMAN_DIR / "penguin-overlord.container"
NEWS_QUADLET = PODMAN_DIR / "penguin-news@.container"
NEWS_TIMER = PODMAN_DIR / "penguin-news@.timer"
PODMAN_DOC = REPO_ROOT / "docs" / "deployment" / "PODMAN.md"
QUADLET_CANDIDATES = (
    Path("/usr/libexec/podman/quadlet"),
    Path("/usr/lib/systemd/system-generators/podman-system-generator"),
)

# Matches RFC 1918 private IPv4 addresses (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16).
_RFC1918_RE = re.compile(
    r"(?<![0-9.])("
    r"10\.(?:[0-9]{1,3}\.){2}[0-9]{1,3}"
    r"|172\.(?:1[6-9]|2[0-9]|3[0-1])\.[0-9]{1,3}\.[0-9]{1,3}"
    r"|192\.168\.[0-9]{1,3}\.[0-9]{1,3}"
    r")(?![0-9.])"
)


def _parse_unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # preserve case of systemd/Quadlet keys
    parser.read(path, encoding="utf-8")
    return parser


def test_dockerfile_uses_fqdn_digest_pinned_base_images():
    from_lines = [
        line.strip() for line in DOCKERFILE.read_text(encoding="utf-8").splitlines() if re.match(r"^\s*FROM\s+", line)
    ]
    assert len(from_lines) == 2, f"Expected multi-stage build with 2 FROM lines, got {len(from_lines)}"
    pattern = re.compile(r"^FROM\s+docker\.io/library/python:3\.14-slim@sha256:[0-9a-f]{64}(\s+AS\s+\S+)?$")
    for line in from_lines:
        assert pattern.match(line), f"FROM line is not FQDN + sha256 digest pinned: {line}"


def test_dockerfile_pins_penguin_uid_and_gid_999():
    content = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"groupadd\b[^\n]*-g\s+999\b[^\n]*\bpenguin\b", content), (
        "Dockerfile must pin GID 999 when creating the penguin group"
    )
    assert re.search(r"useradd\b[^\n]*-u\s+999\b[^\n]*\bpenguin\b", content), (
        "Dockerfile must pin UID 999 when creating the penguin user"
    )


def test_docker_compose_omits_deprecated_version_key():
    lines = DOCKER_COMPOSE.read_text(encoding="utf-8").splitlines()
    top_level_version = [line for line in lines if re.match(r"^version\s*:", line)]
    assert not top_level_version, f"Deprecated top-level version key found: {top_level_version}"
    assert any(re.match(r'^      driver:\s*"?json-file"?', line) for line in lines), (
        "docker-compose.yml should retain json-file logging for Docker Compose users"
    )


def test_main_quadlet_has_required_sections_and_directives():
    assert MAIN_QUADLET.is_file(), f"Missing {MAIN_QUADLET}"
    unit = _parse_unit(MAIN_QUADLET)

    for section in ("Unit", "Container", "Service", "Install"):
        assert unit.has_section(section), f"Missing [{section}] section in {MAIN_QUADLET.name}"

    container = unit["Container"]
    assert container.get("ContainerName") == "penguin-overlord"
    assert container.get("Image") == "ghcr.io/chiefgyk3d/penguin-overlord:latest"
    assert container.get("UserNS") == "keep-id:uid=999,gid=999"
    assert container.get("LogDriver") == "journald"
    assert container.get("HealthCmd") == "python scripts/healthcheck.py"
    assert container.get("HealthInterval") == "30s"
    assert container.get("HealthTimeout") == "10s"
    assert container.get("HealthStartPeriod") == "30s"
    assert container.get("HealthRetries") == "3"
    assert container.get("HealthOnFailure") == "none"

    volume = container.get("Volume", "")
    assert ":/app/data:" in volume and "z" in volume.split(":")[-1].split(","), (
        f"Expected shared :z volume mount for /app/data, got: {volume!r}"
    )
    assert container.get("EnvironmentFile"), "EnvironmentFile must be set in main Quadlet"

    service = unit["Service"]
    assert service.get("Restart") == "on-failure"
    assert service.get("RestartSec") == "30"
    assert service.get("MemoryMax") == "512M"
    assert service.get("CPUQuota") == "100%"


def test_news_template_quadlet_and_timer_consistency():
    assert NEWS_QUADLET.is_file(), f"Missing {NEWS_QUADLET}"
    assert NEWS_TIMER.is_file(), f"Missing {NEWS_TIMER}"

    container_unit = _parse_unit(NEWS_QUADLET)
    for section in ("Unit", "Container", "Service"):
        assert container_unit.has_section(section), f"Missing [{section}] in {NEWS_QUADLET.name}"
    assert not container_unit.has_section("Install"), (
        "Timer-triggered template .container units should not self-enable via [Install]"
    )

    container = container_unit["Container"]
    assert container.get("ContainerName") == "penguin-news-%i"
    assert container.get("Image") == "ghcr.io/chiefgyk3d/penguin-overlord:latest"
    assert container.get("EnvironmentFile"), "EnvironmentFile must be set in news Quadlet"
    assert container.get("UserNS") == "keep-id:uid=999,gid=999"
    assert container.get("LogDriver") == "journald"
    assert container.get("HealthCmd") == "none"
    volume = container.get("Volume", "")
    assert ":/app/data:" in volume and "z" in volume.split(":")[-1].split(","), (
        f"News template must share /app/data with :z label, got: {volume!r}"
    )
    exec_cmd = container.get("Exec", "")
    assert "news_runner.py" in exec_cmd and "--category %i" in exec_cmd, (
        f"Expected news_runner.py --category %i in Exec=, got: {exec_cmd!r}"
    )

    service = container_unit["Service"]
    assert service.get("Type") == "oneshot"
    assert service.get("RemainAfterExit") is None, "Timer-activated oneshot containers must not set RemainAfterExit=yes"

    timer_unit = _parse_unit(NEWS_TIMER)
    for section in ("Unit", "Timer", "Install"):
        assert timer_unit.has_section(section), f"Missing [{section}] in {NEWS_TIMER.name}"
    assert timer_unit["Unit"].get("Requires") is None, (
        "Timer unit must not set Requires= on its service (triggers immediate runs on enable/start)"
    )
    assert timer_unit["Timer"].get("Unit") == "penguin-news@%i.service"
    assert timer_unit["Timer"].get("RandomizedDelaySec"), "Timer must set RandomizedDelaySec to stagger category runs"
    assert timer_unit["Timer"].get("FixedRandomDelay") == "true"
    assert timer_unit["Timer"].get("Persistent") == "true"


@pytest.mark.parametrize("path", [MAIN_QUADLET, PODMAN_DOC])
def test_macvlan_network_examples_do_not_set_network_level_dns(path: Path):
    text = path.read_text(encoding="utf-8")
    # Netavark rejects --dns on macvlan networks; DNS= belongs in [Container].
    # Match both active [Network] blocks (in docs) and commented # [Network]
    # template snippets (in deploy/podman/penguin-overlord.container).
    network_blocks = re.findall(
        r"^[ \t]*#?[ \t]*\[Network\][ \t]*\n(.*?)(?:\n[ \t]*#?[ \t]*\n|\n```|\n[ \t]*#?[ \t]*\[|\Z)",
        text,
        flags=re.DOTALL | re.MULTILINE,
    )
    macvlan_blocks = [block for block in network_blocks if "Driver=macvlan" in block]
    assert macvlan_blocks, f"Expected [Network] macvlan example in {path.relative_to(REPO_ROOT)}"
    for block in macvlan_blocks:
        assert not re.search(r"^\s*#?\s*DNS=", block, flags=re.MULTILINE), (
            f"macvlan [Network] block in {path.relative_to(REPO_ROOT)} must not set DNS="
        )


@pytest.mark.parametrize(
    "path",
    [
        MAIN_QUADLET,
        NEWS_QUADLET,
        NEWS_TIMER,
        PODMAN_DIR / "README.md",
        PODMAN_DOC,
    ],
)
def test_podman_templates_and_docs_contain_no_private_ips_or_em_dashes(path: Path):
    text = path.read_text(encoding="utf-8")
    matches = _RFC1918_RE.findall(text)
    assert not matches, f"RFC 1918 private IP(s) found in {path.relative_to(REPO_ROOT)}: {matches}"
    assert "\u2014" not in text, f"Em dash found in {path.relative_to(REPO_ROOT)}"


@pytest.mark.parametrize("path", [DOCKERFILE, DOCKER_COMPOSE, ENTRYPOINT])
def test_container_files_contain_no_em_dashes(path: Path):
    assert "\u2014" not in path.read_text(encoding="utf-8"), f"Em dash found in {path.relative_to(REPO_ROOT)}"


def test_entrypoint_mentions_docker_and_podman_and_passes_syntax_checks():
    text = ENTRYPOINT.read_text(encoding="utf-8")
    assert "podman unshare" in text
    assert "UserNS=keep-id:uid=" in text
    assert ":z" in text
    assert "docker " in text
    assert "docker compose restart" in text
    assert "docker-compose restart" in text

    bash_check = subprocess.run(
        ["bash", "-n", str(ENTRYPOINT)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert bash_check.returncode == 0, f"bash -n failed: {bash_check.stderr}"

    shellcheck_bin = shutil.which("shellcheck")
    if shellcheck_bin:
        sc = subprocess.run(
            [shellcheck_bin, str(ENTRYPOINT)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert sc.returncode == 0, f"shellcheck failed:\n{sc.stdout}\n{sc.stderr}"


def test_quadlet_generator_dryrun_when_installed():
    quadlet_bin = next((p for p in QUADLET_CANDIDATES if p.is_file()), None)
    if quadlet_bin is None:
        pytest.skip("podman quadlet generator not installed on this host")

    ver_proc = subprocess.run(
        [str(quadlet_bin), "-version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    ver_match = re.search(r"(\d+)\.(\d+)", ver_proc.stdout + ver_proc.stderr)
    if not ver_match or (int(ver_match.group(1)), int(ver_match.group(2))) < (5, 0):
        pytest.skip(f"quadlet >= 5.0 required for template/oneshot units (found: {ver_proc.stdout.strip()!r})")

    env = os.environ.copy()
    env["QUADLET_UNIT_DIRS"] = str(PODMAN_DIR)
    proc = subprocess.run(
        [str(quadlet_bin), "-dryrun", "-user", "-no-kmsg-log"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"quadlet -dryrun failed:\n{proc.stdout}\n{proc.stderr}"
    assert "---penguin-overlord.service---" in proc.stdout
    assert "---penguin-news@.service---" in proc.stdout
    assert "--userns keep-id:uid=999,gid=999" in proc.stdout
    assert "--log-driver journald" in proc.stdout
