import os
import shutil
import subprocess
from pathlib import Path


def test_failed_update_restores_running_image_without_a_schema_change(tmp_path):
    source = Path(__file__).resolve().parents[1] / "deploy/test/update.sh"
    assert source.is_file()
    script = shutil.copy(source, tmp_path / "update.sh")
    (tmp_path / ".env").touch()
    state = tmp_path / "state"
    state.mkdir()
    (state / "current-image").write_text("autoposter:previous\n")

    docker = tmp_path / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
printf '%s | %s\n' "${AUTOPOSTER_IMAGE:-}" "$*" >> operations
if [[ "$*" == *"up -d --no-deps --pull never --wait"* &&
      "$AUTOPOSTER_IMAGE" == autoposter:candidate ]]; then
    exit 1
fi
"""
    )
    docker.chmod(0o755)
    environment = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["bash", script, "--local", "autoposter:candidate"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 1
    assert (state / "current-image").read_text() == "autoposter:previous\n"
    assert (state / "blocked-image").read_text() == "autoposter:candidate\n"
    operations = (tmp_path / "operations").read_text().splitlines()
    assert any(line.startswith("autoposter:previous | ") and "up -d" in line for line in operations)
    assert all("upgrade head" not in line for line in operations)
