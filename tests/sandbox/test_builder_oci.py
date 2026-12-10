"""Tests for the builder wiring of ``oci`` mounts.

An ``oci`` mount materializes its image (via ``sandbox.oci.materialize``) and
emits an overlay mount, so ``Mount.build()`` returns a block of bwrap arguments
(``--overlay-src`` plus ``--overlay`` or ``--tmp-overlay``). These tests verify
that the builder plumbing surfaces that block unchanged, without pulling a real
image: ``materialize`` is monkeypatched to return fixed ``lower``/``upper``/
``work`` paths, exactly as the ``bwrap`` spike stubs it.
"""

import os
import sys


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_nook.config.config import Mount
from agent_nook.config.config import SandboxConfig
from agent_nook.sandbox import builder
from agent_nook.sandbox import oci


def _config(mount: Mount) -> SandboxConfig:
    """Return a minimal SandboxConfig carrying a single mount."""
    return SandboxConfig(name="test-oci", mounts=[mount])


def _contains(cmd: list[str], block: list[str]) -> bool:
    """Whether ``block`` appears as a contiguous slice of ``cmd``."""
    width = len(block)
    return any(cmd[i : i + width] == block for i in range(len(cmd) - width + 1))


def test_build_mounts_order_oci_persistent(monkeypatch):
    """A persistent oci mount yields --overlay-src lower --overlay upper work /."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work"))
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)

    order = builder.build_mounts_order(_config(mount))

    assert order == [["--overlay-src", "/lower", "--overlay", "/upper", "/work", "/"]]


def test_build_mounts_order_oci_transient(monkeypatch):
    """A transient oci mount yields --overlay-src lower --tmp-overlay /."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work"))
    mount = Mount(image="ubuntu:24.04", type="oci", persist=False)

    order = builder.build_mounts_order(_config(mount))

    assert order == [["--overlay-src", "/lower", "--tmp-overlay", "/"]]


def test_build_mounts_order_oci_custom_target(monkeypatch):
    """A non-default oci target is honored in the emitted overlay block."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work"))
    mount = Mount(image="alpine:3.20", target="/root", type="oci", persist=True)

    order = builder.build_mounts_order(_config(mount))

    assert order == [["--overlay-src", "/lower", "--overlay", "/upper", "/work", "/root"]]


def test_builder_oci_materialize_called_with_mount_and_paths(monkeypatch):
    """BwrapBuilder.build() calls materialize(mount) and embeds its returned paths."""
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)
    seen = {}

    def _materialize(m, cache_dir=None, pull=None, reset=None):
        seen["mount"] = m
        seen["reset"] = reset
        return ("/img-lower", "/img-upper", "/img-work")

    monkeypatch.setattr(oci, "materialize", _materialize)

    cmd = builder.BwrapBuilder(_config(mount)).build(["/init"])

    # materialize was invoked with the exact mount object (policy + fields).
    assert seen["mount"] is mount
    assert seen["mount"].image == "ubuntu:24.04"
    # reset defaults to the mount's own value (True here — wipe by default).
    assert seen["reset"] is True
    # The materialized lower/upper/work flow into the bwrap command.
    assert _contains(cmd, ["--overlay-src", "/img-lower", "--overlay", "/img-upper", "/img-work", "/"])
    assert "/init" in cmd


def test_builder_oci_materialize_forwards_reset(monkeypatch):
    """Mount.build() forwards the mount's reset value to materialize()."""
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True, reset=True)
    seen = {}

    def _materialize(m, cache_dir=None, pull=None, reset=None):
        seen["reset"] = reset
        return ("/img-lower", "/img-upper", "/img-work")

    monkeypatch.setattr(oci, "materialize", _materialize)

    builder.BwrapBuilder(_config(mount)).build(["/init"])

    assert seen["reset"] is True
