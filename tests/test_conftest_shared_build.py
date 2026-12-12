"""Regression tests for the shared build-dir resolution in tests/conftest.py.

A direct ``pytest`` run (no ``AGENT_NOOK_SHARED_BUILD``) must mint a unique
throwaway tree and publish it via ``AGENT_NOOK_TESTS_SHARED`` so the
pytest-xdist workers -- separate processes that re-import conftest -- inherit
it and resolve the same tree. A shell-provided ``AGENT_NOOK_SHARED_BUILD``
(used by ``run_tests.sh``) must be honored untouched.

Each case runs in a subprocess with a clean environment so conftest's
module-level minting and its ``atexit`` cleanup side effects never touch the
test process's environment or leave a dir behind.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CONFTEST = Path(__file__).resolve().parent / "conftest.py"

_PROBE = "\n".join(
    [
        "import os, sys",
        "from pathlib import Path",
        "import importlib.util",
        "spec = importlib.util.spec_from_file_location('conftest_probe', sys.argv[1])",
        "m = importlib.util.module_from_spec(spec)",
        "spec.loader.exec_module(m)",
        "print('SHARED_DIR=' + str(m._SHARED_DIR))",
        "print('TESTS_SHARED=' + (os.environ.get('AGENT_NOOK_TESTS_SHARED') or ''))",
        "print('DIR_EXISTS=' + str(Path(m._SHARED_DIR).is_dir()))",
    ]
)


def _resolve_in(env: dict) -> dict:
    """Run the conftest probe in a subprocess with ``env``; return its printed results."""
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(CONFTEST)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    results: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("=")
        results[key] = value
    return results


def _clean_env() -> dict:
    """The parent environment with the two shared-build vars stripped out."""
    return {k: v for k, v in os.environ.items() if k not in ("AGENT_NOOK_SHARED_BUILD", "AGENT_NOOK_TESTS_SHARED")}


def test_direct_run_mints_unique_tree_and_publishes_env() -> None:
    """With no env var, conftest mints a fresh tree under the OS temp dir and
    exports it via AGENT_NOOK_TESTS_SHARED so xdist workers inherit it."""
    first = _resolve_in(_clean_env())
    assert first["DIR_EXISTS"] == "True"
    shared = Path(first["SHARED_DIR"])
    tests_shared = first["TESTS_SHARED"]

    assert shared.parent == Path(tempfile.gettempdir())
    assert shared.name.startswith("agent-nook-tests-")
    assert tests_shared == str(shared), "AGENT_NOOK_TESTS_SHARED must point at the minted tree"

    # Unique per resolution, so a stale tree from a prior run is never reused.
    second = _resolve_in(_clean_env())
    assert Path(second["SHARED_DIR"]) != shared


def test_shell_provided_build_dir_is_honored_untouched() -> None:
    """When AGENT_NOOK_SHARED_BUILD is set (run_tests.sh), conftest uses it and
    mints nothing -- the shell trap owns that tree's cleanup."""
    owned = Path(tempfile.mkdtemp(prefix="agent-nook-tests-shell-"))
    env = {**_clean_env(), "AGENT_NOOK_SHARED_BUILD": str(owned)}

    result = _resolve_in(env)

    assert Path(result["SHARED_DIR"]) == owned
    assert result["TESTS_SHARED"] == "", "no AGENT_NOOK_TESTS_SHARED should be published for a shell-provided tree"
    assert result["DIR_EXISTS"] == "True"
    # conftest must not remove a shell-owned tree; clean it up here for the caller.
    shutil.rmtree(owned, ignore_errors=True)
