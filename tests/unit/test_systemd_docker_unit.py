# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Regression tests for the Docker systemd unit and macvlan example."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-systemd.sh"
MACVLAN_EXAMPLE = REPO_ROOT / "docker-compose.macvlan.example.yml"


def _extract_docker_service_block(script_text: str) -> str:
    match = re.search(
        r"Description=Penguin Overlord Discord Bot \(Docker\).*?^EOF$",
        script_text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match is not None, "Docker penguin-overlord.service heredoc not found"
    return match.group(0)


def test_docker_systemd_unit_restarts_on_failure():
    block = _extract_docker_service_block(INSTALL_SCRIPT.read_text(encoding="utf-8"))
    assert "Type=oneshot" in block
    assert "Restart=on-failure" in block
    assert re.search(r"^RestartSec=\d+", block, flags=re.MULTILINE)
    assert "ExecStopPost=/usr/bin/docker rm -f penguin-overlord" in block


def test_macvlan_example_sets_ip_range():
    text = MACVLAN_EXAMPLE.read_text(encoding="utf-8")
    assert "--ip-range=" in text
