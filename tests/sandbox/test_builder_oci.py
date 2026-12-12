"""Tests for the builder wiring of ``oci`` mounts.

An ``oci`` mount materializes its image (via ``sandbox.oci.materialize``) and
emits an overlay mount, so ``Mount.build()`` returns a block of bwrap arguments
(``--overlay-src`` plus ``--overlay`` or ``--tmp-overlay``). These tests verify
that the builder plumbing surfaces that block unchanged, without pulling a real
image: ``materialize`` is monkeypatched to return fixed ``lower``/``upper``/
``work``/``image_dir`` paths (the materialized OCI layout dir), exactly as the
``bwrap`` spike stubs it.
"""

import os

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
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)

    order = builder.build_mounts_order(_config(mount))

    assert order == [["--overlay-src", "/lower", "--overlay", "/upper", "/work", "/"]]


def test_build_mounts_order_oci_transient(monkeypatch):
    """A transient oci mount yields --overlay-src lower --tmp-overlay /."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    mount = Mount(image="ubuntu:24.04", type="oci", persist=False)

    order = builder.build_mounts_order(_config(mount))

    assert order == [["--overlay-src", "/lower", "--tmp-overlay", "/"]]


def test_build_mounts_order_oci_custom_target(monkeypatch):
    """A non-default oci target is honored in the emitted overlay block."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    mount = Mount(image="alpine:3.20", target="/root", type="oci", persist=True)

    order = builder.build_mounts_order(_config(mount))

    assert order == [["--overlay-src", "/lower", "--overlay", "/upper", "/work", "/root"]]


def test_builder_oci_materialize_called_with_mount_and_paths(monkeypatch):
    """BwrapBuilder.build() calls materialize(mount) and embeds its returned paths."""
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)
    seen = {}

    def _materialize(m, cache_dir=None, pull=None, reset=None, quiet=True):
        seen["mount"] = m
        seen["reset"] = reset
        seen["quiet"] = quiet
        return ("/img-lower", "/img-upper", "/img-work", "/img-layout")

    monkeypatch.setattr(oci, "materialize", _materialize)

    cmd = builder.BwrapBuilder(_config(mount)).build(["/init"])

    # materialize was invoked with the exact mount object (policy + fields).
    assert seen["mount"] is mount
    assert seen["mount"].image == "ubuntu:24.04"
    # reset defaults to the mount's own value (True here — wipe by default).
    assert seen["reset"] is True
    # quiet defaults False through the builder (silent pull) unless asked for.
    assert seen["quiet"] is False
    # The materialized lower/upper/work flow into the bwrap command.
    assert _contains(cmd, ["--overlay-src", "/img-lower", "--overlay", "/img-upper", "/img-work", "/"])
    assert "/init" in cmd


def test_builder_oci_materialize_forwards_reset(monkeypatch):
    """Mount.build() forwards the mount's reset value to materialize()."""
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True, reset=True)
    seen = {}

    def _materialize(m, cache_dir=None, pull=None, reset=None, quiet=True):
        seen["reset"] = reset
        seen["quiet"] = quiet
        return ("/img-lower", "/img-upper", "/img-work", "/img-layout")

    monkeypatch.setattr(oci, "materialize", _materialize)

    builder.BwrapBuilder(_config(mount)).build(["/init"], quiet=True)

    assert seen["reset"] is True
    # build(quiet=True) forwards quiet through Mount.build to materialize().
    assert seen["quiet"] is True


def test_resolv_conf_bound_when_oci_root(monkeypatch):
    """An oci mount at "/" binds the host /etc/resolv.conf so DNS works in-sandbox.

    Container images commonly omit /etc/resolv.conf; without the host's file the
    sandbox has no resolver and all network use fails. The host file is a
    regular file here, so it is bound as-is.
    """
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    monkeypatch.setattr(os.path, "islink", lambda path: False)
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)

    cmd = builder.BwrapBuilder(_config(mount)).build(["/init"])

    assert _contains(cmd, ["--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"])


def test_resolv_conf_bound_for_transient_oci_root(monkeypatch):
    """The resolv.conf bind is emitted for the transient (persist=False) root too."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    monkeypatch.setattr(os.path, "islink", lambda path: False)
    mount = Mount(image="ubuntu:24.04", type="oci", persist=False)

    cmd = builder.BwrapBuilder(_config(mount)).build(["/init"])

    assert _contains(cmd, ["--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"])


def test_resolv_conf_symlink_resolves_to_target(monkeypatch):
    """A symlinked host /etc/resolv.conf is bind-mounted by its real target.

    On systemd hosts /etc/resolv.conf points at
    /run/systemd/resolve/stub-resolv.conf; binding the link itself would leave a
    dangling symlink inside the image (that target is absent there), so the
    resolved file is bound instead.
    """
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    monkeypatch.setattr(os.path, "islink", lambda path: path == "/etc/resolv.conf")
    monkeypatch.setattr(os.path, "realpath", lambda path: "/run/systemd/resolve/stub-resolv.conf")
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)

    cmd = builder.BwrapBuilder(_config(mount)).build(["/init"])

    assert _contains(cmd, ["--ro-bind", "/run/systemd/resolve/stub-resolv.conf", "/etc/resolv.conf"])


def test_resolv_conf_not_bound_without_oci_root():
    """A plain host-filesystem root does not gain a resolv.conf bind."""
    config = SandboxConfig(name="host-root", mounts=[Mount(source="/", target="/", type="bind")])

    cmd = builder.BwrapBuilder(config).build(["/init"])

    assert "/etc/resolv.conf" not in cmd


def test_resolv_conf_not_overridden_by_explicit_mount(monkeypatch):
    """An explicit resolv.conf mount is honored, not duplicated by the default."""
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/lower", "/upper", "/work", "/image-dir"))
    mount = Mount(image="ubuntu:24.04", type="oci", persist=True)
    config = SandboxConfig(
        name="resolv",
        mounts=[
            mount,
            Mount(source="/etc/resolv.conf", target="/etc/resolv.conf", type="ro-bind"),
        ],
    )

    cmd = builder.BwrapBuilder(config).build(["/init"])

    # Exactly one resolv.conf bind (the explicit one), never the auto-injected one.
    assert cmd.count("/etc/resolv.conf") == 2
