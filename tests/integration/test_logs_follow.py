"""Smoke coverage for the `agent-nook logs` command.

Under pass-through logging the audited log file captures every record, including
the CLI's own startup bootstrap. Rather than pin the exact tail (framework noise
lands in the same file and is not part of what this command should guarantee),
we assert the command exits cleanly and surfaces recent seeded lines.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def logs_env(tmp_path: Path) -> tuple[Path, dict]:
    """Temporary XDG dirs with a seeded log file and a matching env snapshot."""
    config_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    config_dir.mkdir()
    state_dir.mkdir()

    old_config = os.environ.get("XDG_CONFIG_HOME")
    old_state = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_CONFIG_HOME"] = str(config_dir)
    os.environ["XDG_STATE_HOME"] = str(state_dir)

    # Seed at exactly the path the subprocess CLI resolves from this same
    # XDG_STATE_HOME. get_state_dir() reads the env at call time, so it agrees
    # with the subprocess; get_log_directory()/get_log_file_path() instead use
    # this process's cached setup-time value and would seed the wrong file.
    from agent_nook.utils.logger import get_state_dir

    log_file = Path(get_state_dir()) / "agent-nook.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "2026-01-01 00:00:00 - agent_nook - INFO - line one\n"
        "2026-01-01 00:00:01 - agent_nook - INFO - line two\n"
    )

    yield log_file, {**os.environ}

    for var, old in (("XDG_CONFIG_HOME", old_config), ("XDG_STATE_HOME", old_state)):
        if old is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = old


def _run_logs(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "agent_nook", "logs", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


@pytest.mark.integration
def test_logs_shows_recent_lines(logs_env) -> None:
    """`logs` exits cleanly and surfaces recent lines written to the audited log."""
    _, env = logs_env
    result = _run_logs(env, "-n", "50")
    assert result.returncode == 0
    # A wide tail always includes the seeded marker regardless of any bootstrap
    # noise appended before our lines — we assert presence, not an exact tail.
    assert "line two" in result.stdout
