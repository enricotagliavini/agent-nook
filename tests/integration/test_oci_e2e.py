"""End-to-end integration tests for the OCI-image-as-root feature.

These run the real ``agent-nook run`` binary (installed once via pipx, shared
across xdist workers) against bubblewrap, with skopeo pulling a real image.
They exercise the full path: ``--oci-image`` materialization (skopeo pull +
tarfile merge into the cache), the read-only lower layer plus a writable
overlay on top, the pull policies, staging cleanup, and the oci-mount-over-
``ro-bind / /`` root resolution.

The cache is isolated per session via ``XDG_CACHE_HOME`` (see
``tests/conftest.py``), so tests never touch the real ``~/.cache`` and never
share a cache across workers.

These tests are guarded: they skip unless ``bwrap`` and ``skopeo`` are on PATH
(and, for the pull, unless the network is reachable). The digest-change
re-pull path is intentionally not covered here (it is network/time sensitive);
the scenarios below are the robust ones.
"""

import os
import shutil
import socket
from pathlib import Path

import pytest

ALPINE_REF = "docker://alpine:3.19"
ALPINE_DIR = "alpine_3_19"
_MARKER = "agent-nook-e2e-marker"


def _network_available(timeout: float = 4.0) -> bool:
    """Best-effort reachability check for pulling images from Docker Hub."""
    try:
        with socket.create_connection(("registry-1.docker.io", 443), timeout=timeout):
            return True
    except OSError:
        return False


def _cache_root() -> Path:
    """The cached alpine image dir for the isolated session cache."""
    return Path(os.environ["XDG_CACHE_HOME"]) / "agent-nook" / "oci" / ALPINE_DIR


def _run_ok(test_sandbox_run: callable, *extra: str, script: str) -> str:
    """Run ``script`` inside the sandbox, asserting success and returning stdout.

    Args:
        test_sandbox_run: The shared installed-binary runner.
        *extra: Extra ``agent-nook run`` arguments (e.g. ``"--oci-image", ref``).
        script: Shell source executed inside the sandbox (alpine ships busybox
            ``sh``, not python3). The command is invoked as the absolute path
            ``/bin/sh``: bubblewrap resolves the run command to an absolute path
            via the host PATH (e.g. ``/usr/bin/sh``) and then execs that path
            inside the sandbox root, which a minimal image like alpine does not
            contain — a bare ``sh`` therefore fails with "No such file or
            directory".

    Returns:
        The sandboxed command's stdout.

    Raises:
        AssertionError: If the sandboxed command does not exit 0.
    """
    result = test_sandbox_run("run", *extra, "/bin/sh", "-c", script)
    assert result.returncode == 0, f"Command failed: {result.returncode}\n  stdout: {result.stdout!r}\n  stderr: {result.stderr!r}"
    return result.stdout


@pytest.fixture(scope="session")
def _pooled_alpine(test_runner) -> str:
    """Pull and materialize alpine:3.19 once into the isolated cache (session).

    Skips when bwrap/skopeo are unavailable or the network is down, so the
    alpine-dependent tests are no-ops in those environments instead of
    failures. Returns the OCI reference (cached for the rest of the session).
    """
    if not (shutil.which("bwrap") and shutil.which("skopeo")):
        pytest.skip("bwrap and skopeo are required to pull and run an OCI image")
    if not _network_available():
        pytest.skip("network is unavailable; cannot pull the OCI image")

    result = test_runner("run", "--oci-image", ALPINE_REF, "--pull", "newer", "/bin/sh", "-c", "exit 0")
    assert result.returncode == 0, f"Initial alpine pull/materialization failed: {result.returncode}\n  stderr: {result.stderr!r}"
    return ALPINE_REF


@pytest.mark.integration
def test_alpine_is_root(test_sandbox_run, _pooled_alpine) -> None:
    """The materialized alpine image is the sandbox root (/etc/os-release shows alpine).

    The default config (copied into the isolated XDG config dir by the test
    fixture) mounts ``ro-bind / /``; ``--oci-image`` must win that root so the
    image — not the host root — is what runs here.
    """
    out = _run_ok(test_sandbox_run, "--oci-image", _pooled_alpine, "--pull", "never", script="/bin/cat /etc/os-release")
    assert "alpine" in out.lower(), f"Expected alpine as the root, got: {out!r}"


@pytest.mark.integration
def test_writable_overlay_persists(test_sandbox_run, _pooled_alpine) -> None:
    """Writes under / land in the writable overlay (upper/), persist across runs, and never touch the image (lower/)."""
    cache_root = _cache_root()
    upper_marker = cache_root / "upper" / _MARKER
    lower_marker = cache_root / "lower" / _MARKER

    # First run: write the marker inside the sandbox (writable overlay).
    _run_ok(test_sandbox_run, "--oci-image", _pooled_alpine, "--pull", "never", script=f"echo hi > /{_MARKER}")
    assert upper_marker.exists(), f"Marker was not written to the writable overlay upper/: {cache_root}"

    # Second run (no write): the marker must still be present (persistent overlay).
    out = _run_ok(test_sandbox_run, "--oci-image", _pooled_alpine, "--pull", "never", script=f"/bin/cat /{_MARKER}")
    assert "hi" in out, f"Marker did not persist across runs, got: {out!r}"

    # The cached image (lower/) is never modified: the marker is absent from it.
    assert not lower_marker.exists(), "Marker leaked into the cached image lower/ — the image was modified"


@pytest.mark.integration
def test_staging_swept_after_exit(test_sandbox_run, _pooled_alpine) -> None:
    """Transient OCI staging under the cache is swept once the sandbox exits."""
    cache_root = _cache_root()
    _run_ok(test_sandbox_run, "--oci-image", _pooled_alpine, "--pull", "never", script="exit 0")
    leftovers = list(cache_root.glob(".staging*"))
    assert leftovers == [], f"OCI staging was not swept after exit: {leftovers}"


@pytest.mark.integration
def test_pull_never_errors_when_uncached(test_sandbox_run) -> None:
    """--pull never on an image that is not cached fails without contacting the network."""
    # A unique, definitely-uncached reference so no prior test in the session
    # could have materialized it.
    uncached = "docker://alpine:3.19-e2e-never-uncached"
    result = test_sandbox_run("run", "--oci-image", uncached, "--pull", "never", "/bin/sh", "-c", "exit 0")

    assert result.returncode != 0, f"Expected failure for uncached image with pull=never, got success: {result.stdout}{result.stderr}"
    combined = result.stdout + result.stderr
    assert "not cached" in combined, f"Expected a 'not cached' error, got: {combined!r}"


@pytest.mark.integration
def test_oci_mount_wins_over_config_ro_bind_root(tmp_path, test_sandbox_run, _pooled_alpine) -> None:
    """A CLI --oci-image root wins over a config-file ``ro-bind / /`` (the config / is discarded, not emitted to bwrap).

    The image (alpine) becomes the root even though the config read-only binds
    the whole host root: if the config ``ro-bind / /`` were kept it would be
    applied after the overlay and shadow the image (the host root would win),
    so /etc/os-release would show the host OS instead of alpine.
    """
    config = tmp_path / "sandbox.yaml"
    config.write_text(
        "name: test\n"
        "mounts:\n"
        "  # Conflicts with the oci mount for the root; must be discarded.\n"
        "  - source: /\n"
        "    target: /\n"
        "    type: ro-bind\n"
        "  - target: /proc\n"
        "    type: proc\n"
        "  - target: /dev\n"
        "    type: dev\n"
        "  - target: /home\n"
        "    type: tmpfs\n"
        "  - target: /tmp\n"
        "    type: tmpfs\n"
        "  - target: /var/tmp\n"
        "    type: tmpfs\n"
        "  - target: /run\n"
        "    type: tmpfs\n",
        encoding="utf-8",
    )
    out = _run_ok(
        test_sandbox_run,
        "--config",
        str(config),
        "--oci-image",
        _pooled_alpine,
        "--pull",
        "never",
        script="/bin/cat /etc/os-release",
    )
    assert "alpine" in out.lower(), f"oci mount did not win the root; got: {out!r}"
