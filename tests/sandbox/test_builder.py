"""Tests for the bwrap sandbox builder."""

import os
import sys


sys.path.insert(0, "src")

from agent_nook.config.config import CapabilitySet
from agent_nook.config.config import Mount
from agent_nook.config.config import NamespaceSet
from agent_nook.config.config import SandboxConfig
from agent_nook.sandbox.builder import _DEFAULT_SANDBOX_PATH
from agent_nook.sandbox.builder import BwrapBuilder
from agent_nook.socket_factory import SocketMount


def test_builder_basic():
    """Test builder with basic config."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(source="/host", target="/sandbox"), Mount(type="tmpfs", target="/tmp")],
        capabilities=CapabilitySet(dropped=["ALL"]),
        unshare=NamespaceSet(pid=True, uts=True),
        die_with_parent=True,
        new_session=True,
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert cmd[0] == "bwrap"
    assert "--die-with-parent" in cmd
    assert "--new-session" in cmd
    assert "--bind" in cmd
    assert "--tmpfs" in cmd
    assert "--cap-drop" in cmd
    assert "ALL" in cmd
    assert "--unshare-pid" in cmd
    assert "--unshare-uts" in cmd
    # bwrap --die-with-parent creates a zombie, so we need /tmp as root
    assert "/tmp" in cmd


def test_builder_new_session_disabled():
    """--new-session is omitted when new_session=False."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(source="/host", target="/sandbox"), Mount(type="tmpfs", target="/tmp")],
        capabilities=CapabilitySet(dropped=["ALL"]),
        unshare=NamespaceSet(pid=True, uts=True),
        die_with_parent=True,
        new_session=False,
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--new-session" not in cmd


def test_builder_new_session_enabled():
    """--new-session is present when new_session=True (default)."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(source="/host", target="/sandbox"), Mount(type="tmpfs", target="/tmp")],
        capabilities=CapabilitySet(dropped=["ALL"]),
        unshare=NamespaceSet(pid=True, uts=True),
        die_with_parent=True,
        new_session=True,
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--new-session" in cmd


def test_builder_hostname():
    """Test builder with custom hostname."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(source="/host", target="/sandbox")],
        capabilities=CapabilitySet(),
        unshare=NamespaceSet(pid=True, uts=True),
        hostname="myhost",
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--hostname" in cmd
    assert "myhost" in cmd


def test_builder_uid_gid():
    """Test builder emits --uid / --gid when the config sets them."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(target="/run", type="tmpfs")],
        unshare=NamespaceSet(user=True),
        uid=1000,
        gid=1000,
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert ["--uid", "1000"] in [cmd[i : i + 2] for i in range(len(cmd) - 1)]
    assert ["--gid", "1000"] in [cmd[i : i + 2] for i in range(len(cmd) - 1)]


def test_builder_without_uid_gid():
    """Without uid/gid set, the builder emits no --uid / --gid."""
    config = SandboxConfig(name="test", mounts=[Mount(target="/run", type="tmpfs")])
    cmd = BwrapBuilder(config).build(["echo", "hello"])
    assert "--uid" not in cmd
    assert "--gid" not in cmd


def test_builder_with_proc_mount():
    """Test builder with proc mount."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="proc")],
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--proc" in cmd
    assert "/proc" in cmd


def test_builder_with_dev_mount():
    """Test builder with dev mount."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="dev")],
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--dev" in cmd
    assert "/dev" in cmd


def test_builder_with_dir_mount():
    """Test builder with dir mount."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--dir" in cmd
    assert "/workspace" in cmd


def test_builder_with_env_vars():
    """Test builder with environment variables."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        env_vars={"HOME": "/home/user", "PATH": "/usr/bin"},
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--setenv" in cmd
    assert "HOME" in cmd
    assert "/home/user" in cmd
    assert "PATH" in cmd
    assert "/usr/bin" in cmd


def test_builder_with_unset_env_vars():
    """Test builder with unset environment variables (whitespace-separated string)."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="PATH HOME",
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unsetenv" in cmd
    assert "PATH" in cmd
    assert "HOME" in cmd


def test_builder_with_all_unset_vars():
    """Test builder with all environment variables unset (ALL keyword)."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="ALL",
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--clearenv" in cmd


def test_builder_with_specific_capabilities_kept():
    """Test builder with specific capabilities kept."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(source="/host", target="/sandbox")],
        capabilities=CapabilitySet(kept=["CHOWN", "SETUID"]),
        unshare=NamespaceSet(),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--cap-add" in cmd
    assert "CHOWN" in cmd
    assert "SETUID" in cmd


def test_builder_with_specific_capabilities_dropped():
    """Test builder with specific capabilities dropped."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(source="/host", target="/sandbox")],
        capabilities=CapabilitySet(dropped=["NET_ADMIN", "NET_RAW"]),
        unshare=NamespaceSet(),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--cap-drop" in cmd
    assert "NET_ADMIN" in cmd
    assert "NET_RAW" in cmd


def test_builder_with_all_capabilities_dropped():
    """Test builder with all capabilities dropped."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="proc")],
        capabilities=CapabilitySet(dropped=["ALL"]),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--cap-drop" in cmd
    assert "ALL" in cmd


def test_builder_with_network_ns():
    """Test builder with network namespace."""
    config = SandboxConfig(
        name="test",
        chdir="/tmp",
        mounts=[Mount(type="proc")],
        unshare=NamespaceSet(network=True),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unshare-net" in cmd


def test_builder_mount_order_parent_before_child_same_type():
    """Test that parent mount points are placed before children (same type).

    bwrap requires parent directories to be mounted before their children.
    If we have /agentnook and /agentnook/child, the mount for /agentnook
    must appear before the mount for /agentnook/child.
    """
    config = SandboxConfig(
        name="test-parent-before-child-same",
        chdir="/tmp",
        mounts=[
            Mount(type="dir", target="/agentnook/child"),  # child mount
            Mount(type="dir", target="/agentnook"),  # parent mount
        ],
        capabilities=CapabilitySet(),
        unshare=NamespaceSet(),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    # Find all --dir arguments and their following argument
    dir_indices = []
    for i, arg in enumerate(cmd):
        if arg == "--dir":
            dir_indices.append(i)

    assert len(dir_indices) == 2, f"Expected 2 --dir args, got {len(dir_indices)}"

    # The parent /agentnook must appear before the child /agentnook/child
    assert "/agentnook" in cmd[dir_indices[0] + 1]
    assert "/agentnook/child" in cmd[dir_indices[1] + 1]
    assert dir_indices[0] < dir_indices[1], "Parent /agentnook must come before child /agentnook/child"


def test_builder_mount_order_parent_before_child_different_types():
    """Test cross-type mount ordering: parent before child regardless of type.

    This is the key fix: --tmpfs /agentnook_app/data/app and --ro-bind /agentnook_app/data
    must produce --ro-bind /agentnook_app/data --tmpfs /agentnook_app/data/app.
    """
    config = SandboxConfig(
        name="test-parent-before-child-diff-types",
        chdir="/tmp",
        mounts=[
            Mount(type="tmpfs", target="/agentnook_app/data/app"),  # child mount
            Mount(type="ro-bind", source="/host/agentnook_app/data", target="/agentnook_app/data"),  # parent
        ],
        capabilities=CapabilitySet(),
        unshare=NamespaceSet(),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    # Find indices of specific mount types
    ro_bind_idx = cmd.index("--ro-bind")
    tmpfs_idx = cmd.index("--tmpfs")

    # Parent /agentnook_app/data must come before child /agentnook_app/data/app
    assert ro_bind_idx < tmpfs_idx, f"Parent --ro-bind at {ro_bind_idx} must come before --tmpfs at {tmpfs_idx}"


def test_builder_mount_order_cross_type_conflict():
    """Test that conflicting mount types are handled correctly.

    When two mounts target the same path with different types, both are included.
    bwrap will apply them in order, which may have unexpected results, but
    the important thing is that the builder produces valid output without crashing.
    """
    config = SandboxConfig(
        name="test-conflict",
        chdir="/tmp",
        mounts=[
            Mount(type="tmpfs", target="/conflict"),
            Mount(type="ro-bind", source="/host/conflict", target="/conflict"),
        ],
        capabilities=CapabilitySet(),
        unshare=NamespaceSet(),
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    # Both mounts should be present (order is determined by topological sort)
    assert "--tmpfs" in cmd
    assert "--ro-bind" in cmd


def test_builder_unset_vars_newline_separated():
    """Test builder with newline-separated unset_vars.

    Validates multi-line YAML format works end-to-end with bwrap.
    """
    config = SandboxConfig(
        name="test-newline",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="PATH\nHOME\nTERM",
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unsetenv" in cmd
    # Verify all three variables appear as separate --unsetenv args
    unset_indices = [i for i, arg in enumerate(cmd) if arg == "--unsetenv"]
    assert len(unset_indices) == 3, f"Expected 3 --unsetenv args, got {len(unset_indices)}"
    assert "PATH" in cmd[unset_indices[0] + 1]
    assert "HOME" in cmd[unset_indices[1] + 1]
    assert "TERM" in cmd[unset_indices[2] + 1]


def test_builder_unset_vars_space_separated():
    """Test builder with space-separated unset_vars on one line."""
    config = SandboxConfig(
        name="test-space",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="PATH HOME TERM",
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unsetenv" in cmd
    unset_indices = [i for i, arg in enumerate(cmd) if arg == "--unsetenv"]
    assert len(unset_indices) == 3


def test_builder_unset_vars_mixed_whitespace():
    """Test builder with mixed whitespace (tabs, spaces, newlines)."""
    config = SandboxConfig(
        name="test-mixed",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="PATH\tHOME\nTERM",  # Tab + newline
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unsetenv" in cmd
    unset_indices = [i for i, arg in enumerate(cmd) if arg == "--unsetenv"]
    assert len(unset_indices) == 3


def test_builder_unset_vars_multiple_spaces():
    """Test builder with multiple consecutive spaces."""
    config = SandboxConfig(
        name="test-multi-space",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="PATH  HOME  TERM",  # Double spaces
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unsetenv" in cmd
    unset_indices = [i for i, arg in enumerate(cmd) if arg == "--unsetenv"]
    assert len(unset_indices) == 3


def test_builder_unset_vars_ALL_with_whitespace():
    """Test builder with ALL keyword and surrounding whitespace."""
    config = SandboxConfig(
        name="test-all-whitespace",
        chdir="/tmp",
        mounts=[Mount(type="dir", target="/workspace")],
        unset_vars="  ALL  ",  # Leading/trailing spaces
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--clearenv" in cmd
    # ALL maps to --clearenv, never to repeated --unsetenv entries.
    assert "--unsetenv" not in cmd


def test_builder_unset_vars_ENV_VAR_EXPANSION(monkeypatch):
    """Test builder with env var expansion in unset_vars."""
    from agent_nook.config.loader import ConfigLoader

    monkeypatch.setenv("TEST_VAR", "testvalue")
    monkeypatch.setenv("HOME", "/custom/home")

    # Use ConfigLoader to expand env vars before passing to builder
    config = ConfigLoader().load_from_dict(
        {
            "name": "test-expand",
            "chdir": "/tmp",
            "mounts": [{"source": "/source", "target": "/workspace", "type": "dir"}],
            "unset_vars": "${TEST_VAR} ${HOME}",
        }
    )
    builder = BwrapBuilder(config)
    cmd = builder.build(["echo", "hello"])

    assert "--unsetenv" in cmd
    unset_indices = [i for i, arg in enumerate(cmd) if arg == "--unsetenv"]
    assert len(unset_indices) == 2
    assert "testvalue" in cmd[unset_indices[0] + 1]
    assert "/custom/home" in cmd[unset_indices[1] + 1]


def test_builder_overlay_mount_order_parent_before_child():
    """Overlay mount targets participate in topological ordering (parent before child)."""
    config = SandboxConfig(
        name="test",
        mounts=[
            Mount(target="/home/ovl/child", type="tmp-overlay", overlay_src=["/a"]),
            Mount(source="/rw", workdir="/wd", target="/home", type="overlay", overlay_src=["/a", "/b"]),
        ],
    )
    cmd = BwrapBuilder(config).build(["echo", "hi"])
    overlay_idx = cmd.index("--overlay")
    tmp_idx = cmd.index("--tmp-overlay")
    assert overlay_idx < tmp_idx, "Parent overlay target must be mounted before child target"
    # Each overlay's --overlay-src flags appear immediately before its mount flag
    assert cmd[overlay_idx - 4 : overlay_idx] == ["--overlay-src", "/a", "--overlay-src", "/b"]
    assert cmd[tmp_idx - 2 : tmp_idx] == ["--overlay-src", "/a"]


def test_builder_overlay_contiguous_block():
    """All arguments of an overlay mount are emitted as one contiguous block."""
    config = SandboxConfig(
        name="test",
        mounts=[
            Mount(target="/a/ovl", type="overlay", source="/rw", workdir="/wd", overlay_src=["/l1", "/l2"]),
            Mount(target="/a", type="tmp-overlay", overlay_src=["/l3"]),
        ],
    )
    cmd = BwrapBuilder(config).build([])
    # The full overlay block (4 src/args + 4 mount args) is contiguous
    assert ["--overlay-src", "/l1", "--overlay-src", "/l2", "--overlay", "/rw", "/wd", "/a/ovl"] in [
        cmd[i : i + 8] for i in range(len(cmd) - 8 + 1)
    ]


def test_builder_stdio_stub_bind():
    """Passing ``stdio_stub_path`` bind-mounts the stub into ``/run``."""
    config = SandboxConfig(name="test", mounts=[Mount(target="/run", type="tmpfs")])
    cmd = BwrapBuilder(config).build(["echo"], stdio_stub_path="/host/agent_nook/stdio_stub.py")
    assert ["--bind", "/host/agent_nook/stdio_stub.py", "/run/stdio_stub.py"] in [cmd[i : i + 3] for i in range(len(cmd) - 2)]


def test_builder_no_stdio_stub_by_default():
    """Without ``stdio_stub_path`` nothing is bound into ``/run/stdio_stub.py``."""
    config = SandboxConfig(name="test", mounts=[Mount(target="/run", type="tmpfs")])
    cmd = BwrapBuilder(config).build(["echo"])
    assert "/run/stdio_stub.py" not in cmd


def test_builder_socket_and_stub_wiring():
    """Socket mounts come before the stub bind, each wired into ``/run``."""
    config = SandboxConfig(name="test", mounts=[Mount(target="/run", type="tmpfs")])
    mount = SocketMount(host_path="/tmp/agent-nook/s-0.sock", run_path="/run/s-0.sock", env_var="STDIO_SOCKET_PATH")
    cmd = BwrapBuilder(config).build(["python3", "/run/stdio_stub.py"], socket_mounts=[mount], stdio_stub_path="/host/stdio_stub.py")
    socket_wiring = ["--setenv", "STDIO_SOCKET_PATH", "/run/s-0.sock", "--bind", "/tmp/agent-nook/s-0.sock", "/run/s-0.sock"]
    stub_wiring = ["--bind", "/host/stdio_stub.py", "/run/stdio_stub.py"]
    socket_idx = next(i for i in range(len(cmd) - len(socket_wiring) + 1) if cmd[i : i + len(socket_wiring)] == socket_wiring)
    stub_idx = next(i for i in range(len(cmd) - len(stub_wiring) + 1) if cmd[i : i + len(stub_wiring)] == stub_wiring)
    assert socket_idx < stub_idx, "socket mounts must be wired before the stub bind-mount"
    assert cmd[stub_idx + len(stub_wiring) :] == ["python3", "/run/stdio_stub.py"]


def _path_setenv_value(cmd: list[str]) -> str | None:
    """Return the value of the first ``--setenv PATH`` in the command, or None."""
    if "--setenv" not in cmd:
        return None
    idx = cmd.index("--setenv")
    return cmd[idx + 2] if cmd[idx + 1] == "PATH" else None


def test_builder_default_path_value_is_system_path():
    """The injected default PATH is the standard system PATH (systemd/container style)."""
    assert _DEFAULT_SANDBOX_PATH == "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def test_builder_leaves_inherited_path_untouched(monkeypatch):
    """A PATH already present in the environment is not overridden."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    config = SandboxConfig(name="t", mounts=[Mount(type="dir", target="/w")])
    cmd = BwrapBuilder(config).build(["echo", "hi"])
    assert _path_setenv_value(cmd) is None


def test_builder_injects_default_path_when_no_path_in_env(monkeypatch):
    """With no inherited PATH and no config PATH, a minimal default is injected."""
    monkeypatch.delenv("PATH", raising=False)
    config = SandboxConfig(name="t", mounts=[Mount(type="dir", target="/w")])
    cmd = BwrapBuilder(config).build(["echo", "hi"])
    assert _path_setenv_value(cmd) == _DEFAULT_SANDBOX_PATH


def test_builder_injects_default_path_when_all_cleared(monkeypatch):
    """--unset-env ALL without a PATH in env_vars still yields a usable default PATH."""
    monkeypatch.delenv("PATH", raising=False)
    config = SandboxConfig(name="t", mounts=[Mount(type="dir", target="/w")], unset_vars="ALL")
    cmd = BwrapBuilder(config).build(["echo", "hi"])
    assert _path_setenv_value(cmd) == _DEFAULT_SANDBOX_PATH


def test_builder_injects_default_path_when_path_explicitly_unset(monkeypatch):
    """--unsetenv PATH without a config PATH yields a minimal default PATH."""
    monkeypatch.delenv("PATH", raising=False)
    config = SandboxConfig(name="t", mounts=[Mount(type="dir", target="/w")], unset_vars="PATH")
    cmd = BwrapBuilder(config).build(["echo", "hi"])
    assert _path_setenv_value(cmd) == _DEFAULT_SANDBOX_PATH


def test_builder_env_vars_path_wins_over_clear(monkeypatch):
    """A PATH provided via env_vars is used even when ALL is cleared."""
    monkeypatch.delenv("PATH", raising=False)
    config = SandboxConfig(
        name="t",
        mounts=[Mount(type="dir", target="/w")],
        unset_vars="ALL",
        env_vars={"PATH": "/from-config"},
    )
    cmd = BwrapBuilder(config).build(["echo", "hi"])
    assert _path_setenv_value(cmd) == "/from-config"


def _make_oci_mount_with_layout(monkeypatch, tmp_path, layout: dict[str, str]) -> Mount:
    """An ``oci`` mount whose materialized image has the given bin-dir layout.

    ``materialize`` is stubbed to publish ``tmp_path/lower`` with the requested
    layout, so no network or real image is involved; ``resolve_root_path`` then
    computes the image PATH from that layout exactly as in production.
    """
    import agent_nook.sandbox.oci as oci_mod

    lower = tmp_path / "lower"
    for rel, kind in layout.items():
        if kind == "dir":
            (lower / rel).mkdir(parents=True, exist_ok=True)
        elif kind == "link":
            (lower / "usr/bin").mkdir(parents=True, exist_ok=True)
            os.symlink("/usr/bin", str(lower / rel))
    monkeypatch.setattr(
        oci_mod,
        "materialize",
        lambda mount, reset=None, quiet=True: (str(lower), str(lower / "u"), str(lower / "w")),
    )
    return Mount(type="oci", image="docker://alpine:3.19")


def test_builder_oci_root_sets_image_path(monkeypatch, tmp_path):
    """An OCI root sets a minimal PATH matching the image layout (no host inherit)."""
    monkeypatch.delenv("PATH", raising=False)
    mount = _make_oci_mount_with_layout(monkeypatch, tmp_path, {"bin": "dir", "usr/bin": "dir"})
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(["sh", "-c", "echo hi"])
    assert _path_setenv_value(cmd) == "/usr/bin:/bin"


def test_builder_oci_root_dedups_usrmerge(monkeypatch, tmp_path):
    """A usrmerge image (``/bin`` -> ``/usr/bin``) yields a deduped PATH."""
    monkeypatch.delenv("PATH", raising=False)
    mount = _make_oci_mount_with_layout(monkeypatch, tmp_path, {"usr/bin": "dir", "bin": "link"})
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(["sh", "-c", "echo hi"])
    assert _path_setenv_value(cmd) == "/usr/bin"


def test_builder_oci_root_respects_env_vars_path(monkeypatch, tmp_path):
    """An explicit env_vars PATH wins over the image default, even for OCI roots."""
    monkeypatch.delenv("PATH", raising=False)
    mount = _make_oci_mount_with_layout(monkeypatch, tmp_path, {"bin": "dir", "usr/bin": "dir"})
    config = SandboxConfig(name="t", mounts=[mount], env_vars={"PATH": "/from-config"})
    cmd = BwrapBuilder(config).build(["sh", "-c", "echo hi"])
    assert _path_setenv_value(cmd) == "/from-config"


def test_builder_oci_root_path_survives_clearenv(monkeypatch, tmp_path):
    """The image PATH is emitted after --clearenv, so it survives an env clear."""
    monkeypatch.delenv("PATH", raising=False)
    mount = _make_oci_mount_with_layout(monkeypatch, tmp_path, {"bin": "dir", "usr/bin": "dir"})
    config = SandboxConfig(name="t", mounts=[mount], unset_vars="ALL")
    cmd = BwrapBuilder(config).build(["sh", "-c", "echo hi"])
    assert "--clearenv" in cmd
    assert _path_setenv_value(cmd) == "/usr/bin:/bin"
    # The image PATH must be set *after* --clearenv on the command line.
    after = cmd.index("--clearenv")
    assert any(cmd[i + 1] == "PATH" for i in range(after, len(cmd) - 1))
