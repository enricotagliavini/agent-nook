"""Integration tests for the ``agent-nook image`` subcommand (installed binary).

These run the real agent-nook binary (installed once via pipx, shared across
xdist workers) against the isolated ``XDG_CACHE_HOME`` (see
``tests/conftest.py``), so they never touch the real ``~/.cache`` and never
share a cache across workers.

The ``list`` / ``rm`` tests need neither skopeo nor bwrap; the ``pull`` test is
guarded by ``shutil.which("skopeo")`` + network reachability, like
``test_oci_e2e.py``.
"""

import os
import shutil
import socket
from pathlib import Path

import pytest


ALPINE_REF = "docker://alpine:3.19"
ALPINE_DIR = "alpine_3_19"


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


def _list_contains(test_sandbox_run: callable, name: str) -> bool:
    """Whether ``name`` appears in ``agent-nook image list`` output."""
    result = test_sandbox_run("image", "list")
    return name in (result.stdout + result.stderr)


@pytest.mark.integration
def test_image_list_empty_cache(test_sandbox_run) -> None:
    """`image list` on an empty cache reports no images (no skopeo/bwrap needed).

    This is the first image test collected in its worker (before any pull), so
    the isolated cache is genuinely empty here.
    """
    result = test_sandbox_run("image", "list")
    assert result.returncode == 0, f"command failed: {result.stderr!r}"
    assert "No images cached." in (result.stdout + result.stderr)


@pytest.mark.integration
def test_image_rm_absent_errors(test_sandbox_run) -> None:
    """`image rm` on a non-existent image exits non-zero."""
    result = test_sandbox_run("image", "rm", "definitely-not-a-real-image-xyz")
    assert result.returncode != 0, f"expected failure, got success: {result.stdout}{result.stderr}"
    assert "No image named" in (result.stdout + result.stderr)


@pytest.mark.integration
def test_image_pull_list_rm_roundtrip(test_sandbox_run) -> None:
    """pull an image, see it in `list`, then remove it and confirm it's gone."""
    if not shutil.which("skopeo") or not _network_available():
        pytest.skip("skopeo and network are required to pull an OCI image")

    # Pull (default policy: newer).
    result = test_sandbox_run("image", "pull", ALPINE_REF)
    assert result.returncode == 0, f"pull failed: {result.stderr!r}"
    assert ALPINE_DIR in (result.stdout + result.stderr)

    # The cache dir exists and `list` shows it.
    assert (_cache_root() / "lower").exists(), f"image was not materialized: {_cache_root()}"
    assert _list_contains(test_sandbox_run, ALPINE_DIR)

    # Remove by name; `list` no longer shows it.
    result = test_sandbox_run("image", "rm", ALPINE_DIR)
    assert result.returncode == 0, f"rm failed: {result.stderr!r}"
    assert not _cache_root().exists(), f"image folder not removed: {_cache_root()}"
    assert not _list_contains(test_sandbox_run, ALPINE_DIR)


@pytest.mark.integration
def test_image_rm_by_stored_reference(test_sandbox_run) -> None:
    """`image rm` removes an image identified by its stored reference."""
    if not shutil.which("skopeo") or not _network_available():
        pytest.skip("skopeo and network are required to pull an OCI image")

    result = test_sandbox_run("image", "pull", ALPINE_REF)
    assert result.returncode == 0, f"pull failed: {result.stderr!r}"

    # Remove by the stored reference (not the folder name): this exercises the
    # reference-resolution tier of remove_image.
    result = test_sandbox_run("image", "rm", ALPINE_REF)
    assert result.returncode == 0, f"rm by reference failed: {result.stderr!r}"
    assert not _cache_root().exists(), f"image folder not removed: {_cache_root()}"
