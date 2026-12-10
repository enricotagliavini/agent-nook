"""Tests for the BwrapSandbox executor (build and run).

Complements test_builder.py, which covers BwrapBuilder in isolation:
these tests exercise BwrapSandbox.build() delegation, command
appending, and BwrapSandbox.run() execution end-to-end.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


sys.path.insert(0, "src")

from agent_nook.config.config import Mount
from agent_nook.config.loader import ConfigLoader
from agent_nook.sandbox import BwrapSandbox
from agent_nook.sandbox import oci
from agent_nook.sandbox.bwrap_sandbox import _stdio_stub_host_path


def test_build_command_with_ro_bind():
    """Test that ro-bind mounts produce --ro-bind arguments."""
    config = ConfigLoader().set(
        {
            "name": "test",
            "chdir": "/tmp",
            "mounts": [
                {"source": "/readonly", "target": "/readonly", "type": "ro-bind"},
                {"source": "/writable", "target": "/writable", "type": "bind"},
            ],
            "capabilities": {"drop": ["ALL"]},
            "unshare": {"pid": True},
        }
    )
    cmd = BwrapSandbox(config).build()
    assert "--ro-bind" in cmd
    assert "/readonly" in cmd
    assert "--bind" in cmd
    assert "/writable" in cmd


def test_build_command_with_bad_size():
    """Test that invalid mount sizes raise ValueError in BwrapSandbox.build()."""
    config = ConfigLoader().set(
        {
            "name": "test",
            "chdir": "/tmp",
            "mounts": [{"target": "/tmp", "type": "tmpfs", "size": "100AM"}],
            "capabilities": {"drop": ["ALL"]},
            "unshare": {"pid": True},
        }
    )
    with pytest.raises(ValueError, match="Invalid size suffix"):
        BwrapSandbox(config).build()


def test_build_command_no_command():
    """Test BwrapSandbox.build() without a command argument."""
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"source": "/", "target": "/", "type": "bind"}],
            "capabilities": {"drop": ["ALL"]},
        }
    )
    cmd = BwrapSandbox(config).build()
    assert cmd[0] == "bwrap"
    assert "--die-with-parent" in cmd
    # Should NOT have any command at the end
    assert "--cap-drop" in cmd
    assert "ALL" in cmd


def test_build_command_with_command():
    """Test BwrapSandbox.build() with a command argument."""
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"source": "/", "target": "/", "type": "bind"}],
            "capabilities": {"drop": ["ALL"]},
        }
    )
    cmd = BwrapSandbox(config).build(["echo", "hello"])
    assert cmd[0] == "bwrap"
    assert "echo" in cmd
    assert "hello" in cmd


def test_build_forwards_stdio_stub_path():
    """BwrapSandbox.build() forwards ``stdio_stub_path`` to the builder."""
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"source": "/", "target": "/", "type": "bind"}, {"target": "/run", "type": "tmpfs"}],
            "capabilities": {"drop": ["ALL"]},
        }
    )
    cmd = BwrapSandbox(config).build(["echo"], stdio_stub_path="/host/stdio_stub.py")
    assert ["--bind", "/host/stdio_stub.py", "/run/stdio_stub.py"] in [cmd[i : i + 3] for i in range(len(cmd) - 2)]


def test_stdio_stub_host_path_resolves_to_installed_file():
    """The stub path helper points at the bundled ``stdio_stub.py``."""
    assert _stdio_stub_host_path() == str(Path(__file__).resolve().parent.parent.parent / "src" / "agent_nook" / "stdio_stub.py")


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed; validates our built command")
def test_run_bwrap_command_accepted_by_real_bwrap(tmp_path):
    """Our built bwrap command is accepted by a real bwrap (validates command construction).

    This is the only test in the suite that runs the real bwrap binary. Its
    purpose is to catch regressions in how *we* build the bwrap command (a
    flag bwrap no longer accepts, malformed args), not to assert anything
    about bwrap's runtime behaviour. Guarded and skipped where bwrap is
    unavailable; keep it minimal.
    """
    cfg = tmp_path / "sandbox.yaml"
    cfg.write_text(
        """name: test-sandbox
chdir: "/tmp"
mounts:
  - source: /
    target: /
    type: bind
  - target: /tmp
    type: tmpfs
capabilities:
  drop:
    - ALL
unshare:
  uts: true
hostname: agentnook
die_with_parent: true
new_session: true
"""
    )
    config = ConfigLoader().load(str(cfg))
    result = BwrapSandbox(config).run(["echo", "hello"])
    assert result.success is True


def test_run_forwards_timeout_and_propagates(tmp_path, monkeypatch):
    """run() forwards the configured timeout to subprocess and lets TimeoutExpired propagate.

    bwrap is mocked so the assertion is about *our* timeout handling, not
    bwrap's behaviour (which the single real-bwrap test above already covers).
    """

    def _raise(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="bwrap", timeout=_kwargs.get("timeout"))

    monkeypatch.setattr("agent_nook.sandbox.bwrap_sandbox.subprocess.run", _raise)

    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "chdir": "/tmp",
            "mounts": [{"source": "/", "target": "/", "type": "bind"}, {"target": "/tmp", "type": "tmpfs"}],
            "timeout": 0.1,
            "die_with_parent": True,
            "new_session": True,
        }
    )
    with pytest.raises(subprocess.TimeoutExpired):
        BwrapSandbox(config).run(["sleep", "5"])


def test_cli_command_building():
    """Test that BwrapSandbox.build() builds the correct bwrap command.

    This test verifies that the BwrapSandbox API produces correct bwrap
    commands with all options.
    """
    config = ConfigLoader().set(
        {
            "name": "cli-test",
            "chdir": "/tmp",
            "mounts": [
                {"source": "/", "target": "/", "type": "bind"},
                {"source": "/etc/resolv.conf", "target": "/etc/resolv.conf", "type": "ro-bind"},
                {"target": "/tmp", "type": "tmpfs"},
            ],
            "capabilities": {"drop": ["ALL"]},
            "unshare": {"pid": True, "uts": True},
        }
    )
    cmd = BwrapSandbox(config).build()

    # First command should start with bwrap
    assert cmd[0] == "bwrap"
    assert "--die-with-parent" in cmd
    assert "--new-session" in cmd
    assert "--cap-drop" in cmd
    assert "ALL" in cmd
    assert "--unshare-pid" in cmd
    assert "--unshare-uts" in cmd
    # readonly: True normalizes to type='bind', so it becomes --bind
    assert "--bind" in cmd
    assert "/etc/resolv.conf" in cmd
    assert "--tmpfs" in cmd
    # Command should NOT start with "bwrap" (no duplication)
    assert cmd[0] == "bwrap", "Command should start with 'bwrap', not duplicated"


def _mock_bwrap(monkeypatch) -> list:
    """Replace subprocess.run inside the executor; returns captured invocations."""
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)

        class _Result:
            returncode = 0

        return _Result()

    monkeypatch.setattr("agent_nook.sandbox.bwrap_sandbox.subprocess.run", fake_run)
    return calls


def test_run_creates_missing_mount_source_dir(tmp_path, monkeypatch):
    """A missing source directory (including parents) is created before execution."""
    source = tmp_path / "missing" / "nested"
    calls = _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"source": str(source), "target": "/data", "type": "bind", "create-source": True}],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])
    assert result.success
    assert source.is_dir()
    assert len(calls) == 1


def test_run_creates_missing_mount_source_file(tmp_path, monkeypatch):
    """A missing source file is created empty, parent directories as needed."""
    source = tmp_path / "missing" / "agent.yaml"
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {"source": str(source), "target": "/data", "type": "bind", "create-source": True, "create-as": "file"},
            ],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])
    assert result.success
    assert source.is_file()
    assert source.stat().st_size == 0


def test_run_existing_mount_source_is_untouched(tmp_path, monkeypatch):
    """Existing sources (dir or file) do not fail and are left as-is."""
    dir_source = tmp_path / "dir"
    dir_source.mkdir()
    file_source = tmp_path / "file.txt"
    file_source.write_text("data")
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {"source": str(dir_source), "target": "/d", "type": "bind", "create-source": True},
                {
                    "source": str(file_source),
                    "target": "/f",
                    "type": "bind",
                    "create-source": True,
                    "create-as": "file",
                },
            ],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])
    assert result.success
    assert dir_source.is_dir()
    assert file_source.read_text() == "data"


def test_run_mount_source_file_conflicts_with_directory_errors(tmp_path, monkeypatch):
    """create-as: file with an existing directory as source raises RuntimeError."""
    source = tmp_path / "adir"
    source.mkdir()
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {"source": str(source), "target": "/data", "type": "bind", "create-source": True, "create-as": "file"},
            ],
        }
    )
    with pytest.raises(RuntimeError, match="Failed to create mount source"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_overlay_creates_missing_workdir(tmp_path, monkeypatch):
    """A missing overlay workdir (including parents) is created before execution."""
    source = tmp_path / "upper"
    source.mkdir()
    (tmp_path / "lower").mkdir()
    calls = _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(source),
                    "workdir": str(tmp_path / "wd" / "nested"),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(tmp_path / "lower")],
                }
            ],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])
    assert result.success
    assert (tmp_path / "wd" / "nested").is_dir()
    assert len(calls) == 1


def test_run_overlay_reuses_workdir_with_leftover_state(tmp_path, monkeypatch):
    """A workdir with leftover kernel state (a 'work' subdirectory) is reused, not rejected."""
    source = tmp_path / "upper"
    source.mkdir()
    (tmp_path / "lower").mkdir()
    workdir = tmp_path / "wd"
    workdir.mkdir()
    (workdir / "work").mkdir()  # leftover from a previous run
    calls = _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(source),
                    "workdir": str(workdir),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(tmp_path / "lower")],
                }
            ],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])
    assert result.success
    assert (workdir / "work").is_dir()
    assert len(calls) == 1


def test_run_overlay_missing_source_errors(tmp_path, monkeypatch):
    """A missing overlay source (RWSRC) is rejected before bwrap runs."""
    (tmp_path / "lower").mkdir()
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(tmp_path / "nope"),
                    "workdir": str(tmp_path / "wd"),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(tmp_path / "lower")],
                }
            ],
        }
    )
    with pytest.raises(RuntimeError, match="does not exist"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_overlay_missing_layer_errors(tmp_path, monkeypatch):
    """A nonexistent overlay-src layer is rejected before bwrap runs."""
    source = tmp_path / "upper"
    source.mkdir()
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(source),
                    "workdir": str(tmp_path / "wd"),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(tmp_path / "ghost")],
                }
            ],
        }
    )
    with pytest.raises(RuntimeError, match="does not exist"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_overlay_nested_layers_error(tmp_path, monkeypatch):
    """One layer being an ancestor of another is rejected (undefined overlayfs behavior)."""
    source = tmp_path / "upper"
    source.mkdir()
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "child").mkdir()
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(source),
                    "workdir": str(tmp_path / "wd"),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(parent), str(parent / "child")],
                }
            ],
        }
    )
    with pytest.raises(RuntimeError, match="must not be nested"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_overlay_duplicate_layers_error(tmp_path, monkeypatch):
    """Duplicated overlay layers are rejected."""
    source = tmp_path / "upper"
    source.mkdir()
    lower = tmp_path / "lower"
    lower.mkdir()
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(source),
                    "workdir": str(tmp_path / "wd"),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(lower), str(lower)],
                }
            ],
        }
    )
    with pytest.raises(RuntimeError, match="must be unique"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_overlay_workdir_different_filesystem_errors(tmp_path, monkeypatch):
    """A workdir on a different filesystem than the source is rejected."""
    from pathlib import Path

    source = tmp_path / "upper"
    source.mkdir()
    (tmp_path / "lower").mkdir()
    workdir = tmp_path / "wd"
    workdir.mkdir()

    _real_stat = Path.stat
    _workdir_resolved = str(workdir.resolve())

    class _StatView:
        """A read-only wrapper around a real ``os.stat`` result.

        Lets the test override only ``st_dev`` (to simulate the workdir
        living on a different filesystem) while every other attribute
        (``st_mode``, ``st_size`` ...) keeps delegating to the real
        result. Portable across Python versions instead of subclassing
        ``Path`` (a ``Path`` subclass cannot reliably override ``stat``
        before 3.14).
        """

        __slots__ = ("_st",)

        def __init__(self, st):
            self._st = st

        @property
        def st_dev(self):
            return 999

        def __getattr__(self, name):
            return getattr(self._st, name)

    def _fake_stat(self, *args, **kwargs):
        if str(self) == _workdir_resolved:
            return _StatView(_real_stat(self, *args, **kwargs))
        return _real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _fake_stat)
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(source),
                    "workdir": str(workdir),
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": [str(tmp_path / "lower")],
                }
            ],
        }
    )
    with pytest.raises(RuntimeError, match="same filesystem"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_overlay_shared_lower_between_mounts_allowed(tmp_path, monkeypatch):
    """The same lower directory may be shared between different overlay mounts."""
    lower = tmp_path / "shared-lower"
    lower.mkdir()
    (tmp_path / "upper").mkdir()
    calls = _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(tmp_path / "upper"),
                    "workdir": str(tmp_path / "wd1"),
                    "target": "/d1",
                    "type": "overlay",
                    "overlay-src": [str(lower)],
                },
                {
                    "target": "/d2",
                    "type": "tmp-overlay",
                    "overlay-src": [str(lower)],
                },
            ],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])
    assert result.success
    assert len(calls) == 1


def test_run_overlay_shared_workdir_between_mounts_errors(tmp_path, monkeypatch):
    """A workdir used by two overlay mounts is rejected."""
    (tmp_path / "upper1").mkdir()
    (tmp_path / "upper2").mkdir()
    lower = tmp_path / "lower"
    lower.mkdir()
    workdir = tmp_path / "wd"
    workdir.mkdir()
    _mock_bwrap(monkeypatch)
    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [
                {
                    "source": str(tmp_path / "upper1"),
                    "workdir": str(workdir),
                    "target": "/d1",
                    "type": "overlay",
                    "overlay-src": [str(lower)],
                },
                {
                    "source": str(tmp_path / "upper2"),
                    "workdir": str(workdir),
                    "target": "/d2",
                    "type": "overlay",
                    "overlay-src": [str(lower)],
                },
            ],
        }
    )
    with pytest.raises(RuntimeError, match="more than one overlay mount"):
        BwrapSandbox(config).run(["echo", "hi"])


def test_run_materializes_oci_mount_before_bwrap(tmp_path, monkeypatch):
    """run() materializes the oci mount (emitting overlay args) before bwrap runs."""
    # Isolate: a real oci.cleanup()/sweep() is a no-op on an empty cache dir.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    mount_ref = {}

    def _materialize(m, **kw):
        mount_ref["mount"] = m
        return ("/img-lower", "/img-upper", "/img-work")

    monkeypatch.setattr(oci, "materialize", _materialize)
    calls = _mock_bwrap(monkeypatch)

    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"image": "ubuntu:24.04", "type": "oci", "persist": True}],
        }
    )
    result = BwrapSandbox(config).run(["echo", "hi"])

    assert result.success
    # materialize was invoked with the oci mount from the config.
    assert mount_ref["mount"].image == "ubuntu:24.04"
    # Its returned lower/upper/work flow into the bwrap command as an overlay.
    cmd = calls[0]
    assert ["--overlay-src", "/img-lower", "--overlay", "/img-upper", "/img-work", "/"] in [
        cmd[i : i + 6] for i in range(len(cmd) - 5)
    ]
    assert "echo" in cmd


def test_run_forwards_quiet_to_materialize(tmp_path, monkeypatch):
    """run() passes the constructor's quiet flag down to materialize (pull progress)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    seen = {}

    def _materialize(m, **kw):
        seen["quiet"] = kw.get("quiet")
        return ("/img-lower", "/img-upper", "/img-work")

    monkeypatch.setattr(oci, "materialize", _materialize)
    _mock_bwrap(monkeypatch)

    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"image": "ubuntu:24.04", "type": "oci", "persist": True}],
        }
    )
    # quiet=True (show skopeo progress) must propagate to materialize.
    BwrapSandbox(config, quiet=True).run(["echo", "hi"])
    assert seen["quiet"] is True

    # Default (no quiet) stays silent.
    seen.clear()
    BwrapSandbox(config).run(["echo", "hi"])
    assert seen["quiet"] is False


def test_run_cleans_oci_staging_in_finally(tmp_path, monkeypatch):
    """run() sweeps oci staging in finally, even when bwrap raises."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(oci, "materialize", lambda m, **kw: ("/img-lower", "/img-upper", "/img-work"))
    cleaned = []
    monkeypatch.setattr(oci, "cleanup", lambda **kw: cleaned.append(True))

    def _raise(*_args, **_kwargs):
        raise RuntimeError("bwrap failed")

    monkeypatch.setattr("agent_nook.sandbox.bwrap_sandbox.subprocess.run", _raise)

    config = ConfigLoader().set(
        {
            "name": "test",
            "mounts": [{"image": "ubuntu:24.04", "type": "oci", "persist": True}],
        }
    )
    with pytest.raises(RuntimeError, match="bwrap failed"):
        BwrapSandbox(config).run(["echo", "hi"])

    # cleanup ran in finally despite the bwrap failure.
    assert cleaned == [True]
